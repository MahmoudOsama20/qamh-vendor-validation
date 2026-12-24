"""Checks of the Gemini client: retries, limits, cache and log. No network, no real waiting.

The real SDK talks to a fake server here, so its real error classes are tested as well.
Run with: python tests/test_retries.py
"""

import contextlib
import csv
import io
import json
import os
import sys
import tempfile
from pathlib import Path

import httpx2

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import main as service
from llm_client import GeminiClient, Job, RegistrationFailed, StopRun, Usage, user_turn
from schema import FIELDS

os.environ["GEMINI_API_KEY"] = "test-key"  # already set, so .env can't bring in the real one

SETTINGS = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

TEXT = """Company: Example Foods S.A.E.
Tax ID: 123-456-789, CR 12345 / Cairo
Contact: Sara Example, 0100 123 4567, sara@example.com
IBAN: EG81 0011 5306 2601 8159 0830 1661 3
"""
DETAILS = {
    **dict.fromkeys(FIELDS),
    "legal_name": "Example Foods S.A.E.",
    "tax_id": "123-456-789",
    "cr_number": "12345",
    "contact_name": "Sara Example",
    "contact_mobile": "0100 123 4567",
    "contact_email": "sara@example.com",
    "iban": "EG81 0011 5306 2601 8159 0830 1661 3",
    "cr_office": "Cairo",
    "category": "raw_materials",
    "city": "Cairo",
    "governorate": "Cairo",
    "bank_name": "Delta Commercial Bank",
    "conflicts": [],
    "suspicious_instructions": [],
}
TOOL_CALL = {
    "functionCall": {
        "id": "call-1",
        "name": "lookup_vendor",
        "args": {"tax_id": "123-456-789", "iban": None, "name": "Example Foods S.A.E."},
    },
    "thoughtSignature": "AP8QYWJj",
}
PER_MINUTE = "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"
PER_DAY = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"


# ---------------------------------------------------------------- the fake server and clock


class FakeServer:
    """Gives the next prepared answer to each request, and remembers what was sent."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, request):
        self.requests.append(json.loads(request.content or b"null"))
        answer = self.answers.pop(0)  # an IndexError here means: one request too many
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeClock:
    """Time only moves when somebody waits."""

    def __init__(self):
        self.now, self.waits = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


def answer(part, finish="STOP"):
    content = {"role": "model", "parts": [part]}
    usage = {"promptTokenCount": 600, "candidatesTokenCount": 100, "thoughtsTokenCount": 30}
    candidates = [{"content": content, "finishReason": finish}]
    return httpx2.Response(200, json={"candidates": candidates, "usageMetadata": usage})


def lookup():
    return answer(TOOL_CALL)


def details(**changes):
    return answer({"text": json.dumps({**DETAILS, **changes})})


def error(code, reason=None, quota_id=None, delay=None):
    items = [{"reason": reason}] if reason else []
    items += [{"violations": [{"quotaId": quota_id}]}] if quota_id else []
    items += [{"retryDelay": delay}] if delay else []
    body = {"code": code, "status": "SOME_STATUS", "message": "About key test-key"}
    return httpx2.Response(code, json={"error": {**body, "details": items}})


def start(folder, *answers, requests_per_minute=float("inf")):
    """A new run with the same cache and log. Without a pace, only the other waits are left."""
    server, clock = FakeServer(*answers), FakeClock()
    client = GeminiClient(
        {**SETTINGS, "requests_per_minute": requests_per_minute},
        "extract_v1",
        folder / "cache",
        folder / "llm_calls.jsonl",
        transport=httpx2.MockTransport(server),
        clock=clock,
        sleep=clock.sleep,
    )
    return client, server, clock


def failure_of(client, registration_id="REG-000"):
    try:
        client.extract(registration_id, TEXT)
    except RegistrationFailed as failure:
        return failure
    raise AssertionError("this registration should have failed")


def log(folder):
    lines = (folder / "llm_calls.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def cached(folder):
    return sorted(path.name.split("_")[1] for path in (folder / "cache").glob("*.json"))


# ---------------------------------------------------------------- retries


def test_third_attempt_succeeds_after_waits_of_2_and_4_seconds(tmp_path):
    client, server, clock = start(tmp_path, error(503), httpx2.ReadTimeout("slow"), lookup())
    failure = failure_of(client)
    assert clock.waits == [2, 4]
    assert [(line["step"], line["attempt"], line["status"]) for line in log(tmp_path)] == [
        ("lookup", 1, "http_503"),
        ("lookup", 2, "timeout"),
        ("lookup", 3, "ok"),
    ]
    # It worked, but it was also the last request that this registration may use in one run.
    assert (failure.error, failure.job.requests) == ("REQUEST_CAP", 3)

    # The next run finds the lookup in the cache and sends only request 2.
    client, server, clock = start(tmp_path, details())
    extraction, _ = client.extract("REG-000", TEXT)
    assert extraction.tax_id == "123-456-789"
    assert len(server.requests) == 1


def test_a_400_is_never_sent_again(tmp_path):
    client, server, clock = start(tmp_path, error(400), lookup())
    failure = failure_of(client)
    assert failure.error == "API_ERROR"
    assert (len(server.requests), clock.waits) == (1, [])


def test_never_more_than_three_requests(tmp_path):
    no_connection = httpx2.ConnectError("no")
    client, server, clock = start(tmp_path, lookup(), error(500), no_connection, details())
    failure = failure_of(client)
    assert (failure.error, failure.job.requests, len(server.requests)) == ("API_ERROR", 3, 3)
    assert [line["status"] for line in log(tmp_path)] == ["ok", "http_500", "connection_error"]


def test_a_bad_answer_is_tried_again_and_never_cached(tmp_path):
    cut_off = answer({"text": '{"legal_name": "Exam'}, finish="MAX_TOKENS")
    client, server, clock = start(tmp_path, cut_off, lookup(), answer({"text": "Sorry"}))
    failure = failure_of(client)
    assert failure.error == "UNUSABLE_ANSWER"
    statuses = ["unusable:MAX_TOKENS", "ok", "unusable:INVALID_JSON"]
    assert [line["status"] for line in log(tmp_path)] == statuses
    assert [line["output_tokens"] for line in log(tmp_path)] == [130, 130, 130]  # all are billed
    assert cached(tmp_path) == ["lookup"]


def test_a_blocked_registration_goes_to_errors(tmp_path):
    blocked = [
        httpx2.Response(200, json={"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}})
        for _ in range(3)
    ]
    client, server, clock = start(tmp_path, *blocked)
    assert failure_of(client).message == "Bad answer: PROHIBITED_CONTENT"


# ---------------------------------------------------------------- pace and rate limits


def test_requests_start_5_seconds_apart(tmp_path):
    answers = [lookup(), details(), lookup(), details()]
    client, server, clock = start(tmp_path, *answers, requests_per_minute=12)
    client.extract("REG-001", TEXT)
    client.extract("REG-002", TEXT)
    assert clock.waits == [5, 5, 5]


def test_limit_per_minute_waits_as_long_as_google_asks(tmp_path):
    waits = {"21s": 21, "20.5s": 20.5, "1s": 2, None: 60}  # 2 is the first backoff step
    for number, (delay, wait) in enumerate(waits.items()):
        limit = error(429, quota_id=PER_MINUTE, delay=delay)
        client, server, clock = start(tmp_path, limit, lookup(), details())
        client.extract(f"REG-{number}", TEXT)
        assert clock.waits == [wait], delay


def test_the_wait_also_holds_for_the_next_registration(tmp_path):
    limits = [error(429, quota_id=PER_MINUTE, delay="21s") for _ in range(3)]
    client, server, clock = start(tmp_path, *limits, lookup(), details())
    assert failure_of(client, "REG-001").error == "API_ERROR"
    client.extract("REG-002", TEXT)
    assert clock.waits == [21, 21, 21]


def test_daily_limit_stops_all_requests_but_not_the_cache(tmp_path):
    client, server, clock = start(tmp_path, lookup(), details())
    client.extract("REG-001", TEXT)

    # Google also sends a short delay with a daily limit. Waiting for it would not help.
    client, server, clock = start(tmp_path, error(429, quota_id=PER_DAY, delay="21s"))
    assert failure_of(client, "REG-002").error == "DAILY_LIMIT"
    assert failure_of(client, "REG-003").job.requests == 0
    client.extract("REG-001", TEXT)
    assert (len(server.requests), clock.waits) == (1, [])


def test_a_very_long_delay_is_the_daily_limit(tmp_path):
    client, server, clock = start(tmp_path, error(429, quota_id=PER_MINUTE, delay="3600s"))
    assert failure_of(client).error == "DAILY_LIMIT"


def test_second_429_in_a_row_without_a_name_is_the_daily_limit(tmp_path):
    client, server, clock = start(tmp_path, error(429), error(429))
    assert failure_of(client).error == "DAILY_LIMIT"
    assert clock.waits == [60]

    client, server, clock = start(tmp_path, error(429), error(503), error(429))  # not in a row
    assert failure_of(client).error == "API_ERROR"


# ---------------------------------------------------------------- key


def test_a_rejected_key_stops_the_run_after_one_request(tmp_path):
    for refusal in (error(400, reason="API_KEY_INVALID"), error(401), error(403)):
        client, server, clock = start(tmp_path, refusal)
        try:
            client.extract("REG-000", TEXT)
            raise AssertionError("the run should have stopped")
        except StopRun as stop:
            assert "rejected the API key" in str(stop)
        assert len(server.requests) == 1
        assert log(tmp_path)[-1]["status"] == "key_rejected"


def test_a_missing_or_damaged_key_sends_nothing(tmp_path):
    # \u200f is an invisible mark that comes along when you copy beside Arabic text.
    problems = {"": "is empty", "test\u200f-key": "no key can have", "“test-key”": "no key can have"}
    for key, message in problems.items():
        client, server, clock = start(tmp_path)
        os.environ["GEMINI_API_KEY"] = key
        try:
            client.extract("REG-000", TEXT)
            raise AssertionError("the run should have stopped")
        except StopRun as stop:
            assert message in str(stop)
        finally:
            os.environ["GEMINI_API_KEY"] = "test-key"
        assert server.requests == []


def test_the_key_is_never_in_an_error_message(tmp_path):
    client, server, clock = start(tmp_path, error(400))
    assert failure_of(client).message == "HTTP 400 SOME_STATUS: About key [key]"


# ---------------------------------------------------------------- cache


def test_a_cached_answer_sends_nothing_and_goes_back_unchanged(tmp_path):
    client, server, clock = start(tmp_path, lookup(), error(400))
    failure_of(client)
    first_try = server.requests[1]

    client, server, clock = start(tmp_path, details())
    client.extract("REG-000", TEXT)
    assert server.requests == [first_try]
    assert server.requests[0]["contents"][1] == {"role": "model", "parts": [TOOL_CALL]}

    client, server, clock = start(tmp_path)
    extraction, _ = client.extract("REG-000", TEXT)
    assert extraction.legal_name == "Example Foods S.A.E."
    assert server.requests == []
    hits = [(line["attempt"], line["cache_hit"], line["cost_usd"]) for line in log(tmp_path)[-2:]]
    assert hits == [(0, True, 0), (0, True, 0)]


def test_a_changed_registration_or_a_broken_file_is_not_a_hit(tmp_path):
    client, server, clock = start(tmp_path, lookup(), details())
    client.extract("REG-000", TEXT)

    client, server, clock = start(tmp_path, lookup(), details())
    client.extract("REG-000", TEXT + "PS: we deliver on Sundays.")
    assert len(server.requests) == 2

    for path in (tmp_path / "cache").glob("*.json"):
        path.write_text('{"key": ', encoding="utf-8")
    client, server, clock = start(tmp_path, lookup(), details())
    client.extract("REG-000", TEXT)
    assert len(server.requests) == 2


# ---------------------------------------------------------------- text check


def test_a_value_that_is_not_in_the_text_is_asked_again(tmp_path):
    answers = [lookup(), details(tax_id="123-456-780"), details()]
    client, server, clock = start(tmp_path, *answers)
    extraction, _ = client.extract("REG-000", TEXT)
    assert extraction.tax_id == "123-456-789"
    assert [(line["step"], line["status"]) for line in log(tmp_path)] == [
        ("lookup", "ok"),
        ("extract", "text_check_failed:tax_id"),
        ("extract_again", "ok"),
    ]
    feedback = server.requests[2]["contents"][-1]["parts"][0]["text"]
    assert feedback.startswith("These fields are not in the registration text: tax_id.")

    # The good answer is saved under request 2, with the bad one beside it.
    entry = json.loads(next((tmp_path / "cache").glob("*_extract_*")).read_text(encoding="utf-8"))
    assert entry["failed_answers"][0]["failed_fields"] == ["tax_id"]
    assert entry["failed_answers"][0]["answer"]["tax_id"] == "123-456-780"
    client, server, clock = start(tmp_path)
    client.extract("REG-000", TEXT)
    assert server.requests == []


def test_two_wrong_answers_go_to_errors_with_the_field(tmp_path):
    wrong = [details(tax_id="123-456-780"), details(tax_id="123-456-78")]
    client, server, clock = start(tmp_path, lookup(), *wrong)
    failure = failure_of(client)
    assert failure.error == "TEXT_CHECK_FAILED"
    assert [bad["failed_fields"] for bad in failure.job.failed_answers] == [["tax_id"], ["tax_id"]]
    assert cached(tmp_path) == ["lookup"]


# ---------------------------------------------------------------- usage and log


def test_three_token_counts_and_the_log_adds_thinking_to_output(tmp_path):
    client, server, clock = start(tmp_path, lookup())
    reply = client.ask(Job("REG-000", TEXT), "lookup", [user_turn()])
    assert reply.usage == Usage(input_tokens=600, output_tokens=100, thinking_tokens=30)

    line = log(tmp_path)[0]
    assert list(line) == [
        "time", "registration_id", "step", "model", "input_tokens", "output_tokens",
        "latency_ms", "attempt", "status", "cache_hit", "cost_usd", "cost_egp",
    ]
    assert (line["input_tokens"], line["output_tokens"]) == (600, 130)
    # 600 * 0.30 / 1,000,000 + 130 * 2.50 / 1,000,000, and 50 EGP for 1 USD
    assert (line["cost_usd"], line["cost_egp"]) == (0.000505, 0.02525)


# ---------------------------------------------------------------- a whole run of main.py


def run(folder, *answers, options=()):
    """main.py with its own registrations, results and log inside a temporary folder."""
    service.REGISTRATIONS, service.OUT = folder / "registrations", folder / "out"
    service.LOG = folder / "logs" / "llm_calls.jsonl"
    server, clock = FakeServer(*answers), FakeClock()
    with contextlib.redirect_stdout(io.StringIO()) as printed:
        code = service.main(
            ["--prompt", "extract_v1", *options],
            transport=httpx2.MockTransport(server),
            clock=clock,
            sleep=clock.sleep,
        )
    return code, printed.getvalue(), server


def register(folder, *registration_ids):
    (folder / "registrations").mkdir(exist_ok=True)
    for registration_id in registration_ids:
        path = folder / "registrations" / f"{registration_id}.txt"
        path.write_text(f"{TEXT}Our reference: {registration_id}", encoding="utf-8")


def results(folder):
    folders = ("approved", "rejected", "errors")
    return [f"{name}/{path.stem}" for name in folders for path in (folder / "out" / name).glob("*")]


def snapshot(folder):
    return {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def test_a_failed_registration_goes_to_errors_and_the_next_run_finishes_it(tmp_path):
    register(tmp_path, "REG-001", "REG-002")
    answers = [error(503), error(503), lookup(), lookup(), details(tax_id=None)]
    code, printed, server = run(tmp_path, *answers)
    assert code == 1 and "INCOMPLETE: REG-001" in printed
    assert results(tmp_path) == ["rejected/REG-002", "errors/REG-001"]  # the run went on
    record = json.loads((tmp_path / "out/errors/REG-001.json").read_text(encoding="utf-8"))
    assert (record["error"], record["requests"]) == ("REQUEST_CAP", 3)

    code, printed, server = run(tmp_path, details())
    assert code == 0 and len(server.requests) == 1
    assert results(tmp_path) == ["approved/REG-001", "rejected/REG-002"]


def test_duplicate_in_the_batch_is_found_again_from_the_cache(tmp_path):
    register(tmp_path, "REG-001", "REG-002")
    run(tmp_path, lookup(), details(), lookup(), details())
    code, printed, server = run(tmp_path)
    assert (code, server.requests) == (0, [])
    record = json.loads((tmp_path / "out/rejected/REG-002.json").read_text(encoding="utf-8"))
    assert record["reasons"] == ["DUPLICATE_IN_BATCH"]
    assert record["matches"] == [{"rule": "R10", "registration_id": "REG-001"}]


def test_other_line_endings_are_the_same_registration(tmp_path):
    register(tmp_path, "REG-001")
    run(tmp_path, lookup(), details())
    path = tmp_path / "registrations" / "REG-001.txt"
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    code, printed, server = run(tmp_path)
    assert (code, server.requests) == (0, [])
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
    code, printed, server = run(tmp_path)
    assert (code, server.requests) == (0, [])


def test_a_rejected_key_changes_no_result(tmp_path):
    register(tmp_path, "REG-001")
    run(tmp_path, lookup(), details())
    before = snapshot(tmp_path / "out")

    register(tmp_path, "REG-002")
    code, printed, server = run(tmp_path, error(401))
    assert code == 1 and "Stopped: Gemini rejected the API key" in printed
    assert len(server.requests) == 1 and snapshot(tmp_path / "out") == before


def test_fresh_with_a_bad_key_deletes_and_renames_nothing(tmp_path):
    register(tmp_path, "REG-001")
    run(tmp_path, lookup(), details())
    before = snapshot(tmp_path)
    for problem in (error(400, reason="API_KEY_INVALID"), error(503), httpx2.ConnectError("no")):
        code, printed, server = run(tmp_path, problem, options=["--fresh"])
        assert code == 1 and "Stopped: " in printed
        assert snapshot(tmp_path) == before


def test_fresh_asks_everything_again_and_keeps_the_old_log(tmp_path):
    register(tmp_path, "REG-001")
    run(tmp_path, lookup(), details())
    old_log = service.LOG.read_bytes()
    key_works = httpx2.Response(200, json={"name": "models/some-model"})
    code, printed, server = run(tmp_path, key_works, lookup(), details(), options=["--fresh"])
    assert code == 0 and len(server.requests) == 3
    assert len(service.read_log(service.LOG)) == 2  # checking the key generates nothing
    assert [path.read_bytes() for path in service.LOG.parent.glob("llm_calls_*")] == [old_log]


def test_summary_and_printed_totals_match_the_log(tmp_path):
    register(tmp_path, "REG-001", "REG-002")
    run(tmp_path, error(500), lookup(), details(), lookup(), details())
    code, printed, server = run(tmp_path)
    total = service.add_up(service.read_log(service.LOG))
    assert (total["requests"], total["input_tokens"], total["output_tokens"]) == (5, 2400, 520)
    assert "This run: 0 requests, 0 input tokens, 0 output tokens, 0.000000 USD" in printed
    assert "Since the last --fresh: 5 requests, 2400 input tokens, 520 output tokens, " in printed
    assert "0.002020 USD, 0.1010 EGP" in printed
    assert "Estimate for 40 registrations a month: 0.0404 USD, 2.02 EGP" in printed

    with (tmp_path / "out/run_summary.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert ",".join(rows[0]) == (
        "registration_id,source_file,decision,reasons,warnings,matches,"
        "requests,input_tokens,output_tokens,est_cost_usd,est_cost_egp"
    )
    assert [row["requests"] for row in rows] == ["3", "2"]
    assert (rows[1]["reasons"], rows[1]["matches"]) == ("DUPLICATE_IN_BATCH", "R10:REG-001")


if __name__ == "__main__":
    tests = [(name, test) for name, test in list(globals().items()) if name.startswith("test_")]
    for name, test in tests:
        with tempfile.TemporaryDirectory() as folder:  # pytest calls this fixture tmp_path
            test(Path(folder))
        print("ok ", name)
    print(f"{len(tests)} tests passed")
