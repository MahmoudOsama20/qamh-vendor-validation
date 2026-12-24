"""Checks the supplier registrations and writes one result file for each.

python src/main.py           all registrations; saved answers cost nothing and need no key
python src/main.py --fresh   throw the saved answers away and ask Gemini again
python src/main.py --help    all options
"""

import argparse
import csv
import json
import sys
from datetime import datetime
from pathlib import Path

from decide import decide, write_record
from llm_client import GeminiClient, RegistrationFailed, StopRun, now

ROOT = Path(__file__).resolve().parent.parent
REGISTRATIONS = ROOT / "data" / "registrations"
OUT = ROOT / "out"
LOG = ROOT / "logs" / "llm_calls.jsonl"


def main(arguments: list[str] | None = None, **fakes) -> int:
    """Returns the exit code. Tests pass a fake server and a fake clock as fakes."""
    settings = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    options, files = read_options(arguments, settings)
    out = options.output or OUT
    log = options.output / LOG.name if options.output else LOG
    client = GeminiClient(settings, options.prompt, out / "cache", log, **fakes)

    try:
        if options.fresh:
            client.check_key()  # first of all: a mistyped key must not cost us the results
            start_fresh(out / "cache", log)
        lines_before = len(read_log(log))
        approved: dict[str, str] = {}
        records = [process(path, client, approved) for path in files]
    except StopRun as stop:
        print(f"Stopped: {stop}\nNo result file was changed.")
        return 1

    # Every registration is decided before the first result changes.
    write_results(records, out)
    lines = read_log(log)
    rows = [summary_row(record, lines) for record in records]
    write_summary(rows, out / "run_summary.csv")
    print_totals(rows, lines[lines_before:], lines, settings)

    failed = [row["registration_id"] for row in rows if row["decision"] == "error"]
    if failed:
        print(f"INCOMPLETE: {', '.join(failed)} in errors/. Run again without --fresh.")
        print("Until then, other decisions can be wrong too, because R10 compares registrations.")
    return 1 if failed else 0


def read_options(arguments: list[str] | None, settings: dict) -> tuple[argparse.Namespace, list]:
    parser = argparse.ArgumentParser(description="Check the registrations in data/registrations/.")
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="check the API key, empty the cache, start a new log, then ask Gemini for everything",
    )
    parser.add_argument(
        "--only",
        nargs="+",
        metavar="ID",
        help="run only these registrations, for example --only REG-000",
    )
    parser.add_argument(
        "--prompt",
        metavar="NAME",
        default=settings["prompt_version"],
        help="use prompts/NAME.txt instead of the prompt in config.json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        metavar="FOLDER",
        help="write results, cache and log into this folder instead of out/ and logs/",
    )
    options = parser.parse_args(arguments)

    if options.fresh and (options.only or options.output):
        parser.error("--fresh always means a complete run into out/, so use it alone")
    if not (ROOT / "prompts" / f"{options.prompt}.txt").is_file():
        parser.error(f"there is no prompts/{options.prompt}.txt")
    files = sorted(
        (path for path in REGISTRATIONS.iterdir() if path.suffix.lower() in (".txt", ".json")),
        key=lambda path: path.name,
    )
    if not files:
        parser.error("there are no .txt or .json files in data/registrations/")
    if options.only:
        unknown = set(options.only) - {path.stem for path in files}
        if unknown:
            parser.error(f"no such registration: {', '.join(sorted(unknown))}")
        files = [path for path in files if path.stem in options.only]
        print("Not all registrations: duplicates of the others (R10) can't be found.")
    return options, files


def start_fresh(cache: Path, log: Path) -> None:
    """The old log is renamed, not deleted. The committed one is also in git."""
    if log.exists():
        log.rename(log.with_name(f"{log.stem}_{datetime.now():%Y%m%d-%H%M%S}.jsonl"))
    for path in cache.glob("*.json"):
        path.unlink()
    print("Empty cache, new log. To undo this: git restore out/cache logs")


def process(path: Path, client: GeminiClient, approved: dict[str, str]) -> dict:
    """One registration: extract, decide and print one line without any supplier data."""
    text = path.read_text(encoding="utf-8")  # CRLF becomes LF, or a git checkout breaks the cache
    record = {"registration_id": path.stem, "source_file": path.name}
    try:
        answer, tool_vendors = client.extract(path.stem, text)
    except RegistrationFailed as failure:
        bad = failure.job.failed_answers
        record |= {
            "error": failure.error,
            "failed_fields": bad[-1]["failed_fields"] if bad else [],
            "message": failure.message,
            "requests": failure.job.requests,
            "failed_answers": bad,
        }
        print(path.stem, "error   ", failure.error, *record["failed_fields"], flush=True)
    else:
        record = decide(path.stem, path.name, text, answer, approved)
        if record["decision"] == "approved":
            approved[record["supplier"]["tax_id"]] = path.stem
        print(path.stem, record["decision"], *record["reasons"], *record["warnings"], flush=True)
        ours = {match["vendor_id"] for match in record["matches"] if "vendor_id" in match}
        if ours != {vendor["vendor_id"] for vendor in tool_vendors}:
            print(path.stem, "note: the model's lookup found other vendors than ours did")
    return record | {
        "prompt_version": client.prompt_version,
        "model": client.settings["model"],
        "processed_at": now(),
    }


# ---------------------------------------------------------------- results and totals


def write_results(records: list[dict], out: Path) -> None:
    """Each registration is in exactly one of the three folders."""
    for record in records:
        folder = record.get("decision", "errors")
        write_record(record, out / folder)
        for other in {"approved", "rejected", "errors"} - {folder}:
            (out / other / f"{record['registration_id']}.json").unlink(missing_ok=True)


def read_log(log: Path) -> list[dict]:
    """All model calls since the last --fresh."""
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def add_up(lines: list[dict]) -> dict:
    """The log is the only source of all totals, so they can't differ from it."""
    return {
        "requests": sum(not line["cache_hit"] for line in lines),
        "input_tokens": sum(line["input_tokens"] for line in lines),
        "output_tokens": sum(line["output_tokens"] for line in lines),
        "est_cost_usd": round(sum(line["cost_usd"] for line in lines), 10),
        "est_cost_egp": round(sum(line["cost_egp"] for line in lines), 10),
    }


def summary_row(record: dict, lines: list[dict]) -> dict:
    registration_id = record["registration_id"]
    return {
        "registration_id": registration_id,
        "source_file": record["source_file"],
        "decision": record.get("decision", "error"),
        "reasons": "|".join(record.get("reasons", [])),
        "warnings": "|".join(record.get("warnings", [])),
        # A match becomes R9a:V-10001:active or R10:REG-000.
        "matches": "|".join(":".join(match.values()) for match in record.get("matches", [])),
        **add_up([line for line in lines if line["registration_id"] == registration_id]),
    }


def write_summary(rows: list[dict], path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def print_totals(rows: list[dict], this_run: list[dict], lines: list[dict], settings: dict) -> None:
    decisions = [row["decision"] for row in rows]
    print(
        f"\n{len(rows)} registrations: {decisions.count('approved')} approved, "
        f"{decisions.count('rejected')} rejected, {decisions.count('error')} errors"
    )
    for label, total in (("This run", add_up(this_run)), ("Since the last --fresh", add_up(lines))):
        print(
            f"{label}: {total['requests']} requests, {total['input_tokens']} input tokens, "
            f"{total['output_tokens']} output tokens, "
            f"{total['est_cost_usd']:.6f} USD, {total['est_cost_egp']:.4f} EGP"
        )
    per_month = settings["registrations_per_month"] / len(rows)
    usd, egp = (sum(row[cost] for row in rows) for cost in ("est_cost_usd", "est_cost_egp"))
    print(
        f"Estimate for {settings['registrations_per_month']} registrations a month: "
        f"{usd * per_month:.4f} USD, {egp * per_month:.2f} EGP"
    )


if __name__ == "__main__":
    sys.exit(main())
