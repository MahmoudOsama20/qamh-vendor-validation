"""The only file that calls Gemini.

Each registration needs two requests: "lookup", where Gemini must call lookup_vendor, and
"extract", where it returns the supplier's details as JSON. A third request is kept for a
retry, or for "extract_again" when a copied value isn't in the registration.

This file also paces the requests, keeps accepted answers in the cache and writes one log
line per model call.
"""

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx2  # comes with google-genai, which raises its errors
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types

from lookup_tool import DECLARATION, lookup_vendor
from schema import FIELDS, Extraction
from validators import empty_to_none, failed_text_check

ROOT = Path(__file__).resolve().parent.parent

FEEDBACK = (
    "These fields are not in the registration text: {fields}. Return the full JSON again. "
    "Copy each value exactly as written in the registration. "
    "Use null if the registration doesn't give it."
)

KEY_MISSING = "GEMINI_API_KEY is empty. Copy .env.example to .env and put your key in it."
KEY_DAMAGED = (
    "GEMINI_API_KEY has a character that no key can have, such as a curly quote or an "
    "invisible mark. Copy the key into .env again."
)
KEY_REJECTED = (
    "Gemini rejected the API key (HTTP {code}). Check GEMINI_API_KEY in .env. "
    "A new key can need about a minute before it works."
)
DAILY_LIMIT = (
    "The daily request limit is reached. It resets at midnight Pacific time, "
    "10:00 in Cairo in winter. Run again after that."
)


# ---------------------------------------------------------------- what this file passes around


@dataclass
class Job:
    """One registration, and what this run has already done for it."""

    registration_id: str
    text: str
    requests: int = 0  # sent to Gemini, failed ones included
    failed_answers: list[dict] = field(default_factory=list)  # a value wasn't in the text


@dataclass(frozen=True)
class Usage:
    """The tokens of one request. Thinking has the output price, but is counted apart."""

    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0


@dataclass(frozen=True)
class Reply:
    """One answer of the model, together with its usage."""

    content: types.Content  # goes back to the model unchanged, with its thought signature
    usage: Usage = Usage()
    failed_fields: tuple[str, ...] = ()  # copied values that aren't in the registration

    @property
    def status(self) -> str:
        return "text_check_failed:" + ",".join(self.failed_fields) if self.failed_fields else "ok"


@dataclass(frozen=True)
class Failure:
    """A request without a usable answer."""

    status: str  # for the log
    error: str  # for the file in errors/
    message: str
    wait: float | None = None  # seconds before the next try. None: trying again can't help


class StopRun(Exception):
    """No request can work, for example because the key is wrong. The whole run stops."""


class RegistrationFailed(Exception):
    """This registration goes to errors/, and the run goes on with the next one."""

    def __init__(self, job: Job, error: str, message: str):
        super().__init__(message)
        self.job, self.error, self.message = job, error, message


class Unusable(ValueError):
    """HTTP 200, but the answer was blocked, cut off or isn't what we asked for."""


# ---------------------------------------------------------------- the client


class GeminiClient:
    def __init__(
        self,
        settings: dict,
        prompt_version: str,
        cache: Path,
        log: Path,
        transport=None,
        clock=time.perf_counter,
        sleep=time.sleep,
    ):
        self.settings, self.prompt_version = settings, prompt_version
        self.prompt = (ROOT / "prompts" / f"{prompt_version}.txt").read_text(encoding="utf-8")
        self.cache, self.log = cache, log
        # The tests put a fake server and a fake clock here.
        self.transport, self.clock, self.sleep = transport, clock, sleep

        self.gemini: genai.Client | None = None
        self.next_start = 0.0  # no request may start before this time
        self.daily_limit_reached = False
        self.unexplained_429s = 0  # in a row, without the name of the limit

    def extract(self, registration_id: str, text: str) -> tuple[Extraction, list[dict]]:
        """The supplier's details, and the vendors that the model's own lookup found."""
        job = Job(registration_id, text)
        question = user_turn(types.Part(text=f"<registration>\n{text}\n</registration>"))

        lookup = self.ask(job, "lookup", [question])
        results, vendors = run_tool_calls(lookup.content)

        extract = self.ask(job, "extract", [question, lookup.content, user_turn(*results)])
        return read_extraction(extract.content), vendors

    def ask(self, job: Job, step: str, contents: list[types.Content]) -> Reply:
        """One accepted answer with its usage, from the cache or else from Gemini."""
        key = self._key(step, contents)
        reply = self._read_cache(job, step, key)
        if reply:
            return reply

        reply = self._send(job, step, contents)
        if reply.failed_fields and job.requests < self.settings["max_requests_per_registration"]:
            feedback = FEEDBACK.format(fields=", ".join(reply.failed_fields))
            again = [*contents, reply.content, user_turn(types.Part(text=feedback))]
            reply = self._send(job, "extract_again", again)
        if reply.failed_fields:
            fields = ", ".join(reply.failed_fields)
            message = f"These fields are not in the registration text: {fields}"
            raise RegistrationFailed(job, "TEXT_CHECK_FAILED", message)

        # Also for an answer to "extract_again". A rerun starts with the same request 2, so
        # that is where it has to find the answer.
        self._write_cache(job, step, key, reply.content)
        return reply

    def check_key(self) -> None:
        """Make sure that the key works. This request generates nothing and costs nothing."""
        try:
            self._connect().models.get(model=self.settings["model"])
        except (errors.APIError, httpx2.RequestError, ValueError) as error:
            raise StopRun(self._explain(error, attempt=1).message) from None

    # ------------------------------------------------------------ sending

    def _send(self, job: Job, step: str, contents: list[types.Content]) -> Reply:
        """Send a request, and try again while that can help and a request is left."""
        if self.daily_limit_reached:
            raise RegistrationFailed(job, "DAILY_LIMIT", DAILY_LIMIT)
        failure = None
        for attempt in range(1, self.settings["max_attempts"] + 1):
            if job.requests == self.settings["max_requests_per_registration"]:
                break
            outcome = self._send_once(job, step, contents, attempt)
            if isinstance(outcome, Reply):
                return outcome
            failure = outcome
            if failure.wait is None:
                break
        if failure is None:
            message = f"No request is left for the step {step}. The next run goes on from here."
            raise RegistrationFailed(job, "REQUEST_CAP", message)
        raise RegistrationFailed(job, failure.error, failure.message)

    def _send_once(
        self, job: Job, step: str, contents: list[types.Content], attempt: int
    ) -> Reply | Failure:
        """Exactly one HTTP request and one log line."""
        gemini, config = self._connect(), self._config(step)
        self._wait_for_turn()
        job.requests += 1
        started = self.clock()
        self.next_start = started + 60 / self.settings["requests_per_minute"]

        usage = Usage()
        try:
            response = gemini.models.generate_content(
                model=self.settings["model"], contents=contents, config=config
            )
            usage = read_usage(response)  # before the checks: an unusable answer is billed too
            content = read_content(response)
            outcome = Reply(content, usage, check_answer(step, content, job.text))
        except (errors.APIError, httpx2.RequestError, ValueError) as error:
            outcome = self._explain(error, attempt)

        latency_ms = round((self.clock() - started) * 1000)
        self._write_log(job, step, outcome.status, attempt, usage, latency_ms)
        if outcome.status == "key_rejected":
            raise StopRun(outcome.message)
        if outcome.status != "http_429":
            self.unexplained_429s = 0
        if isinstance(outcome, Failure) and outcome.wait:
            self.next_start = max(self.next_start, self.clock() + outcome.wait)
        if isinstance(outcome, Reply) and outcome.failed_fields:
            answer = json.loads(text_of(outcome.content))
            job.failed_answers.append(
                {"failed_fields": list(outcome.failed_fields), "answer": answer}
            )
        return outcome

    def _wait_for_turn(self) -> None:
        """Pace, backoff and rate limits all move next_start, so there is one place to wait."""
        seconds = self.next_start - self.clock()
        if seconds > 10:
            print(f"Waiting {seconds:.0f} seconds for the rate limit", flush=True)
        if seconds > 0:
            self.sleep(seconds)

    def _connect(self) -> genai.Client:
        """The SDK's client. A run that finds everything in the cache never needs the key."""
        if self.gemini is None:
            load_dotenv(ROOT / ".env")
            key = os.environ.get("GEMINI_API_KEY", "").strip()
            if not key:
                raise StopRun(KEY_MISSING)
            if not key.isascii():
                raise StopRun(KEY_DAMAGED)
            self.gemini = genai.Client(
                api_key=key,
                enterprise=False,  # never Vertex AI, even if the environment asks for it
                http_options=types.HttpOptions(
                    api_version=self.settings["api_version"],
                    timeout=self.settings["timeout_ms"],
                    retry_options=types.HttpRetryOptions(attempts=1),  # we retry and count
                    client_args={"transport": self.transport} if self.transport else None,
                ),
            )
        return self.gemini

    def _config(self, step: str) -> types.GenerateContentConfig:
        """Every automatic feature is off, so one call in our code is one HTTP request."""
        if step == "lookup":
            mode = types.FunctionCallingConfig(
                mode="ANY", allowed_function_names=[DECLARATION.name]
            )
            answer = {}
        else:
            mode = types.FunctionCallingConfig(mode="NONE")
            answer = {"response_mime_type": "application/json", "response_schema": Extraction}
        return types.GenerateContentConfig(
            system_instruction=self.prompt,
            thinking_config=types.ThinkingConfig(thinking_level=self.settings["thinking_level"]),
            tools=[types.Tool(function_declarations=[DECLARATION])],
            tool_config=types.ToolConfig(function_calling_config=mode),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            automatic_continuation=False,
            **answer,
        )

    # ------------------------------------------------------------ errors

    def _explain(self, error: Exception, attempt: int) -> Failure:
        """What an error means: try again later, give up, or stop the run."""
        steps = self.settings["backoff_seconds"]
        backoff = steps[min(attempt, len(steps)) - 1]

        if isinstance(error, errors.APIError):
            if key_rejected(error):
                return Failure("key_rejected", "API_ERROR", KEY_REJECTED.format(code=error.code))
            if error.code == 429:
                return self._explain_429(error, backoff)
            wait = backoff if error.code >= 500 else None  # a 4xx fails again in the same way
            return Failure(f"http_{error.code}", "API_ERROR", describe(error), wait)
        if isinstance(error, httpx2.TimeoutException):
            return Failure("timeout", "API_ERROR", "Gemini didn't answer in time", backoff)
        if isinstance(error, httpx2.RequestError):
            message = f"No connection to Gemini ({type(error).__name__})"
            return Failure("connection_error", "API_ERROR", message, backoff)
        reason = str(error) if isinstance(error, Unusable) else "INVALID_JSON"
        return Failure(f"unusable:{reason}", "UNUSABLE_ANSWER", f"Bad answer: {reason}", backoff)

    def _explain_429(self, error: errors.APIError, backoff: float) -> Failure:
        """Waiting helps against the limit per minute, but not against the daily one."""
        quota_ids, delay = read_limits(error)
        self.unexplained_429s = 0 if quota_ids else self.unexplained_429s + 1
        self.daily_limit_reached = (
            any("PerDay" in quota_id for quota_id in quota_ids)
            or (delay or 0) > self.settings["daily_limit_delay_seconds"]
            or self.unexplained_429s == 2
        )
        if self.daily_limit_reached:
            return Failure("daily_limit", "DAILY_LIMIT", DAILY_LIMIT)
        wait = self.settings["rate_limit_wait_seconds"] if delay is None else max(backoff, delay)
        return Failure("http_429", "API_ERROR", describe(error), wait)

    # ------------------------------------------------------------ cache and log

    def _key(self, step: str, contents: list[types.Content]) -> str:
        """SHA-256 of everything we send. If any of it changes, the old answer doesn't count."""
        config = self._config(step)
        sent = {
            "model": self.settings["model"],
            "config": config.model_dump(
                mode="json", exclude_none=True, exclude={"response_schema"}
            ),
            "schema": Extraction.model_json_schema() if config.response_schema else None,
            "contents": [turn.model_dump(mode="json", exclude_none=True) for turn in contents],
        }
        return hashlib.sha256(json.dumps(sent, sort_keys=True).encode()).hexdigest()

    def _cache_file(self, job: Job, step: str, key: str) -> Path:
        return self.cache / f"{job.registration_id}_{step}_{key[:12]}.json"

    def _read_cache(self, job: Job, step: str, key: str) -> Reply | None:
        """A saved answer, if it still passes our checks. A broken file counts as missing."""
        try:
            entry = json.loads(self._cache_file(job, step, key).read_text(encoding="utf-8"))
            content = types.Content.model_validate(entry["content"])
            if entry["key"] != key or check_answer(step, content, job.text):
                return None
        except (OSError, ValueError, KeyError, TypeError):
            return None
        self._write_log(job, step, "ok")
        return Reply(content)

    def _write_cache(self, job: Job, step: str, key: str, content: types.Content) -> None:
        entry = {
            "key": key,
            "registration_id": job.registration_id,
            "step": step,
            "model": self.settings["model"],
            "prompt_version": self.prompt_version,
            "saved_at": now(),
            "content": content.model_dump(mode="json", exclude_none=True),
            "failed_answers": job.failed_answers,
        }
        self.cache.mkdir(parents=True, exist_ok=True)
        text = json.dumps(entry, ensure_ascii=False, indent=2) + "\n"
        self._cache_file(job, step, key).write_text(text, encoding="utf-8", newline="\n")

    def _write_log(
        self,
        job: Job,
        step: str,
        status: str,
        attempt: int = 0,
        usage: Usage = Usage(),
        latency_ms: int = 0,
    ) -> None:
        """One line per model call. An answer from the cache is attempt 0 and costs nothing."""
        output_tokens = usage.output_tokens + usage.thinking_tokens
        cost_usd = (
            usage.input_tokens * self.settings["input_usd_per_million_tokens"]
            + output_tokens * self.settings["output_usd_per_million_tokens"]
        ) / 1_000_000
        line = {
            "time": now(),
            "registration_id": job.registration_id,
            "step": step,
            "model": self.settings["model"],
            "input_tokens": usage.input_tokens,
            "output_tokens": output_tokens,
            "latency_ms": latency_ms,
            "attempt": attempt,
            "status": status,
            "cache_hit": attempt == 0,
            # One token costs 0.0000003 USD, so 10 decimals only remove float noise.
            "cost_usd": round(cost_usd, 10),
            "cost_egp": round(cost_usd * self.settings["usd_to_egp"], 10),
        }
        self.log.parent.mkdir(parents=True, exist_ok=True)
        with self.log.open("a", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(line) + "\n")


# ---------------------------------------------------------------- reading an answer


def user_turn(*parts: types.Part) -> types.Content:
    return types.Content(role="user", parts=list(parts))


def read_usage(response: types.GenerateContentResponse) -> Usage:
    """A count that Gemini leaves out is 0."""
    counts = response.usage_metadata or types.GenerateContentResponseUsageMetadata()
    return Usage(
        input_tokens=counts.prompt_token_count or 0,
        output_tokens=counts.candidates_token_count or 0,
        thinking_tokens=counts.thoughts_token_count or 0,
    )


def read_content(response: types.GenerateContentResponse) -> types.Content:
    """The model's answer, if it finished normally."""
    if not response.candidates:
        blocked = response.prompt_feedback and response.prompt_feedback.block_reason
        raise Unusable(blocked.value if blocked else "NO_ANSWER")
    candidate = response.candidates[0]
    if candidate.finish_reason != types.FinishReason.STOP:
        raise Unusable(candidate.finish_reason.value if candidate.finish_reason else "NOT_FINISHED")
    return candidate.content or types.Content(role="model", parts=[])


def text_of(content: types.Content) -> str:
    return "".join(part.text for part in content.parts or [] if part.text and not part.thought)


def tool_calls(content: types.Content) -> list[types.FunctionCall]:
    calls = [part.function_call for part in content.parts or [] if part.function_call]
    return [call for call in calls if call.name == DECLARATION.name]


def read_extraction(content: types.Content) -> Extraction:
    """The model's JSON in our schema. Empty values such as "" or "n/a" become None."""
    answer = Extraction.model_validate_json(text_of(content))
    return answer.model_copy(update={f: empty_to_none(getattr(answer, f)) for f in FIELDS})


def check_answer(step: str, content: types.Content, text: str) -> tuple[str, ...]:
    """The fields that fail the text check. Raises ValueError if we can't use the answer."""
    if step == "lookup":
        if not tool_calls(content):
            raise Unusable("NO_TOOL_CALL")
        return ()
    return tuple(failed_text_check(read_extraction(content).model_dump(), text))


def run_tool_calls(content: types.Content) -> tuple[list[types.Part], list[dict]]:
    """Run each lookup that the model asked for. Every call gets its own response."""
    parts, vendors = [], []
    for call in tool_calls(content):
        values = [(call.args or {}).get(name) for name in ("tax_id", "iban", "name")]
        matches = lookup_vendor(*(None if value is None else str(value) for value in values))
        response = types.FunctionResponse(id=call.id, name=call.name, response={"output": matches})
        parts.append(types.Part(function_response=response))
        vendors += matches
    return parts, vendors


# ---------------------------------------------------------------- reading an error


def error_details(error: errors.APIError) -> list[dict]:
    """The list where Google puts the reason, the name of the limit and the delay."""
    try:
        return [item for item in error.details["error"]["details"] if isinstance(item, dict)]
    except (KeyError, TypeError):
        return []


def key_rejected(error: errors.APIError) -> bool:
    """A wrong key is a 400 with this reason. A blocked or deleted one is a 401 or 403."""
    reasons = [item.get("reason") for item in error_details(error)]
    return error.code in (401, 403) or (error.code == 400 and "API_KEY_INVALID" in reasons)


def read_limits(error: errors.APIError) -> tuple[list[str], float | None]:
    """The names of the limits we hit, and the delay that Google asks for, such as "21s"."""
    quota_ids, delay = [], None
    for item in error_details(error):
        quota_ids += [v["quotaId"] for v in item.get("violations") or [] if v.get("quotaId")]
        seconds = re.match(r"\d+(\.\d+)?", str(item.get("retryDelay")))
        if seconds:
            delay = float(seconds[0])
    return quota_ids, delay


def describe(error: errors.APIError) -> str:
    """Google's message can quote the key, and error files go into a public repository."""
    message = f"HTTP {error.code} {error.status}: {error.message}"
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    return (message.replace(key, "[key]") if key else message)[:300]


def now() -> str:
    """Local time with its offset, such as 2026-12-24T15:04:05+02:00."""
    return datetime.now().astimezone().isoformat(timespec="seconds")
