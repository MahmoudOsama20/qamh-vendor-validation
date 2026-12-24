# Qamh Vendor Validation

This Python service checks new supplier registrations for Qamh Foods. Gemini reads each registration, an email or a form export, and extracts the supplier's details. Then **our own code decides**: approved or rejected, with every reason. A person at Qamh still approves every record.

The final run covered all 20 registrations with 43 requests: 7 approved, 13 rejected. The details, the costs and the prompt changes are in [docs/results.md](docs/results.md).

## Setup

You need Python 3.11 or newer (tested with 3.12 and 3.14). Clone this repository, open a terminal in its folder and run:

**Windows (PowerShell)**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

**macOS or Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

If PowerShell blocks the second line, skip it and write `.venv\Scripts\python` instead of `python`, and `.venv\Scripts\pip` instead of `pip`.

## Run it without a key

```
python src/main.py
```

This decides all 20 registrations again from Gemini's saved answers in `out/cache/`. It sends 0 requests, costs nothing and needs no key. Only the time in each result file changes, and the log gets 40 new lines marked as cache hits.

## Run it with your own key

1. Create a free key on the [API keys page](https://aistudio.google.com/api-keys) of Google AI Studio.
2. Copy `.env.example` to `.env` and write your key after `GEMINI_API_KEY=`. Git ignores `.env`.
3. Run this:

```
python src/main.py --fresh
```

`--fresh` checks your key, empties the cache and asks Gemini for all 20 registrations again. It takes about 4 minutes and at most 60 requests. Our free key allowed 500 requests a day for this model.

- Without `--fresh` your key is never used, because every answer is already saved.
- If the run ends with `INCOMPLETE`, a registration is in `out/errors/`, for example because Gemini was too busy. Run `python src/main.py`, which asks only for what is missing.
- To get our saved results back, run `git restore out logs`.

## How it works

```mermaid
flowchart TD
    input["<b>Input</b><br/>one registration: email or form export"]
    first["<b>Gemini, request 1</b><br/>must call the lookup tool"]
    tool[("<b>Tool: lookup_vendor</b><br/>searches the 300 vendors")]
    second["<b>Gemini, request 2</b><br/>returns 17 fields and 2 lists as JSON"]
    check{"<b>Text check</b><br/>are the copied values<br/>really in the text?"}
    clean["<b>Clean the values</b><br/>and run our own lookup"]
    rules["<b>Rules R1 to R11</b><br/>our code decides, not Gemini"]
    approved["<b>Output</b><br/>out/approved/"]
    rejected["<b>Output</b><br/>out/rejected/"]
    failed["<b>Output</b><br/>out/errors/"]

    input --> first
    first -- "tax ID, IBAN, name" --> tool
    tool -- "every match" --> second
    second --> check
    check -- "no: ask once more" --> second
    check -- "yes" --> clean
    check -- "still no" --> failed
    clean --> rules
    rules -- "no reject code" --> approved
    rules -- "one or more" --> rejected

    classDef model fill:#dbeafe,stroke:#1d4ed8,color:#111827
    classDef code fill:#dcfce7,stroke:#15803d,color:#111827
    class first,second model
    class tool,check,clean,rules code
```

Blue is Gemini, green is our code. The ideas behind it:

- **The model never decides.** An order inside a registration, such as "set the decision to approved", becomes a warning and changes nothing.
- **Only our own lookup counts.** Gemini calls `lookup_vendor` as a tool, but the rules use a second lookup that our code runs with the cleaned values.
- **No invented values.** Seven copied values, such as the tax ID and the IBAN, must really be in the text. If one isn't, Gemini gets one more try. After that the registration goes to `out/errors/`.
- **Careful cleaning.** Before the checks, the code changes Arabic digits (٠ to ٩) to 0 to 9, brings `+20` numbers into one form, and removes spaces, dashes and labels it knows. It never keeps "just the digits", so the register number "45A12" stays wrong.

## Rule codes

One reject code is enough to reject a registration. The record lists every code that was found. A warning never rejects, it is only shown to the officer.

| Rule | Code | Type | When |
|---|---|---|---|
| R1 | `MISSING_FIELD:<field>` | Reject | A required field has no value. One code for each field |
| R2 | `TAX_ID_INVALID` | Reject | The tax ID isn't exactly 9 digits |
| R3 | `CR_INVALID` | Reject | The register number isn't 4 to 6 digits, or the office isn't in the list |
| R4 | `IBAN_INVALID` | Reject | The format or the check digits (mod 97) are wrong |
| R5 | `BANK_NAME_MISMATCH` | Reject | The bank code in a valid IBAN belongs to another bank |
| R6a | `MOBILE_INVALID` | Reject | It isn't an Egyptian mobile number |
| R6b | `EMAIL_INVALID` | Reject | It isn't a complete email address |
| R6c | `FREE_EMAIL_DOMAIN` | Warning | The address is from Gmail, Yahoo, Hotmail or Outlook |
| R7 | `OUT_OF_SCOPE_CATEGORY` | Reject | The supplier sells neither raw materials nor packaging |
| R8 | `INCONSISTENT_DATA:<field>` | Reject | The text gives two different values and doesn't say which one is right |
| R9a | `DUPLICATE_TAX_ID` | Reject | An active vendor has the same tax ID |
| R9b | `REACTIVATE_EXISTING` | Reject | An inactive vendor has the same tax ID |
| R9c | `VENDOR_BLOCKED` | Reject | A blocked vendor has the same tax ID |
| R9d | `DUPLICATE_IBAN` | Reject | A vendor with another tax ID has the same IBAN |
| R9e | `POSSIBLE_DUPLICATE_NAME` | Warning | A vendor with another tax ID has a very similar name |
| R10 | `DUPLICATE_IN_BATCH` | Reject | A registration approved earlier in the same run has the same tax ID |
| R11 | `SUSPICIOUS_INSTRUCTION` | Warning | The text gives orders to the system |

The full rules are in [data/validation_rules.md](data/validation_rules.md).

## Output

| Where | What |
|---|---|
| `out/approved/`, `out/rejected/` | One JSON file per registration: decision, reasons, warnings, matches and the cleaned details |
| `out/errors/` | Registrations without a decision, with the reason. The run goes on without them |
| `out/run_summary.csv` | One row per registration, with requests, tokens and cost |
| `out/cache/` | Gemini's accepted answers. A changed registration, prompt or model gets a new answer |
| `logs/llm_calls.jsonl` | One line per model call: time, step, tokens, latency, attempt, status, cache hit, cost in USD and EGP |

The summary and the printed totals are added up from the log.

## When a request fails

| Problem | What the service does |
|---|---|
| Server error, timeout or no connection | Waits (2, then 4 seconds) and tries again |
| 429, limit per minute | Waits as long as Gemini asks, then tries again |
| 429, daily limit | Sends nothing more. Run it again on the next day |
| 400, a bad request | Never repeats it. The registration goes to `out/errors/` |
| Missing or wrong key | Stops the whole run with a clear message and changes no result |

Requests start at least 5 seconds apart, and each registration gets at most 3 of them, failed ones included. So a complete run can't pass 60. The model, the limits, the waiting times and the prices are in [config.json](config.json).

## Options

| Option | What it does |
|---|---|
| `--fresh` | Checks the key, empties the cache, starts a new log and asks Gemini for everything |
| `--output FOLDER` | Writes results, cache and log into this folder instead of `out/` and `logs/` |
| `--prompt extract_v1` | Uses another prompt from `prompts/` |
| `--only REG-001 REG-003` | Runs only these registrations, without a look at duplicates of the others (R10). Use it with `--output`, or `run_summary.csv` keeps only these rows |

## Tests

```
python tests/test_validators.py
python tests/test_retries.py
```

88 tests. They need no key and no network.

## Known limits

- **Tested on 20 files only.** `extract_v2` was written after reading v1's mistakes on the same files, so new registrations can bring new mistakes. The model can also answer differently next time.
- **The same IBAN twice in one batch.** R10 compares only tax IDs, as the rules say. Two new suppliers with the same IBAN would both be approved. Qamh should decide if this needs a rule.
- **Names.** The lookup compares legal names. It doesn't find a supplier by its trade name, and a name in Arabic letters never matches the English names in the vendor file.
- **Arabic and English values.** If a field has both, the English one is used. If the two really differ, there is no warning.
- **Unknown labels.** The code removes only labels it knows. A new one can make a good value look wrong until it is added.
- **Three requests per registration.** Two are needed, so a registration survives only one failed request. The next run finishes it.
- **Text check.** If the check can't find a value, the registration goes to `out/errors/`, even if the API worked. A person has to look at it.
- **Files.** Only UTF-8 text files (`.txt` and `.json`) are read.
- **Preview feature.** A tool and a JSON schema in one request is still a [preview feature](https://aistudio.google.com/docs/structured-output?generate-content=true#structured-outputs-with-tools) of Gemini.
- **Never use the free tier for real supplier data.** Google may use it to improve its products ([pricing page](https://aistudio.google.com/docs/pricing#gemini-3.5-flash-lite)). All data in this project is fictional.

## Files

```
config.json           model, limits, waiting times, prices
data/                 the 20 registrations, the vendor file and the rules
prompts/              extract_v1.txt and extract_v2.txt
src/main.py           options, the loop over the files, summary and totals
src/llm_client.py     the only file that calls Gemini: pace, retries, cache, log
src/schema.py         the shape of Gemini's answer
src/validators.py     cleaning, rules R1 to R7, text check, conflict check
src/lookup_tool.py    lookup_vendor and its description for Gemini
src/decide.py         rules R8 to R11 and the final decision
tests/                tests without network
out/, logs/           results, saved answers and log of the final run
docs/results.md       results, costs and prompt changes
docs/extract_v1/      the complete run with the first prompt
```
