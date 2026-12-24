"""Rules R8 to R11, the final decision and the result file. The model has no say in this."""

import json
from itertools import zip_longest
from pathlib import Path

from lookup_tool import lookup_vendor
from schema import FIELDS, Extraction
from validators import (
    check_conflicts,
    check_fields,
    clean,
    empty_to_none,
    fill_city_and_governorate,
    mobile_is_valid,
    r2_tax_id,
)

# A vendor with the same tax ID: its status decides which rule it is.
SAME_TAX_ID = {
    "active": ("R9a", "DUPLICATE_TAX_ID"),
    "inactive": ("R9b", "REACTIVATE_EXISTING"),
    "blocked": ("R9c", "VENDOR_BLOCKED"),
}
# A vendor with another tax ID: what it shares with the supplier decides.
OTHER_TAX_ID = {
    "iban": ("R9d", "DUPLICATE_IBAN"),
    "name": ("R9e", "POSSIBLE_DUPLICATE_NAME"),
}


def decide(
    registration_id: str, source_file: str, text: str, answer: Extraction, approved: dict[str, str]
) -> dict:
    """The result of one registration, in the format of section 4 of the rules file.

    approved holds the tax IDs that were approved earlier in this run, each with the ID of
    its registration.
    """
    values = {field: getattr(answer, field) for field in FIELDS}
    values, conflicts = check_conflicts(values, answer.conflicts, text)
    supplier = {field: clean(field, value) for field, value in values.items()}
    supplier = fill_city_and_governorate(supplier, conflicts)

    def all_values(field: str) -> list[str]:
        """One value, or all of them if the field is in conflict. So nothing can hide there."""
        cleaned = [clean(field, value) for value in conflicts.get(field, [])] or [supplier[field]]
        return [value for value in cleaned if value]

    tax_ids = [value for value in all_values("tax_id") if not r2_tax_id(value)]
    vendors = find_vendors(tax_ids, all_values("iban"), all_values("legal_name"))

    field_reasons, field_warnings = check_fields(supplier, conflicts)
    vendor_reasons, vendor_warnings, vendor_matches = r9_vendor_master(vendors)
    batch_reasons, batch_matches = r10_same_batch(tax_ids, approved)
    reasons = field_reasons + r8_conflicts(conflicts) + vendor_reasons + batch_reasons
    warnings = field_warnings + vendor_warnings
    warnings += r11_suspicious_instructions(answer.suspicious_instructions)

    if mobile_is_valid(supplier["contact_mobile"]):
        supplier["contact_mobile"] = "+20" + supplier["contact_mobile"][1:]
    return {
        "registration_id": registration_id,
        "source_file": source_file,
        "decision": "rejected" if reasons else "approved",
        "reasons": list(dict.fromkeys(reasons)),  # each code once, in rule order
        "warnings": list(dict.fromkeys(warnings)),
        "matches": vendor_matches + batch_matches,
        "supplier": supplier,
    }


def find_vendors(tax_ids: list[str], ibans: list[str], names: list[str]) -> list[dict]:
    """Our own lookup, with cleaned values. The model's lookup never feeds the decision."""
    found: dict[str, dict] = {}
    for tax_id, iban, name in zip_longest(tax_ids, ibans, names):
        for vendor in lookup_vendor(tax_id, iban, name):
            known = found.setdefault(vendor["vendor_id"], {**vendor, "matched_on": []})
            known["matched_on"] += vendor["matched_on"]
    return [found[vendor_id] for vendor_id in sorted(found)]


def r8_conflicts(conflicts: dict) -> list[str]:
    return [f"INCONSISTENT_DATA:{field}" for field in FIELDS if field in conflicts]


def r9_vendor_master(vendors: list[dict]) -> tuple[list[str], list[str], list[dict]]:
    """R9a to R9e: reject codes, warnings and matches.

    A supplier without a valid tax ID counts as one with another tax ID. So using another
    vendor's IBAN is caught even then.
    """
    hits = []
    for vendor in vendors:
        if "tax_id" in vendor["matched_on"]:
            rules = [SAME_TAX_ID[vendor["status"]]]
        else:
            rules = [OTHER_TAX_ID[key] for key in ("iban", "name") if key in vendor["matched_on"]]
        for rule, code in rules:
            match = {"rule": rule, "vendor_id": vendor["vendor_id"], "status": vendor["status"]}
            hits.append((code, match))
    hits.sort(key=lambda hit: hit[1]["rule"])
    reasons = [code for code, match in hits if match["rule"] != "R9e"]
    warnings = [code for code, match in hits if match["rule"] == "R9e"]
    return reasons, warnings, [match for _, match in hits]


def r10_same_batch(tax_ids: list[str], approved: dict[str, str]) -> tuple[list[str], list[dict]]:
    """The same tax ID as a registration that was approved earlier in this run."""
    matches = [
        {"rule": "R10", "registration_id": approved[tax_id]}
        for tax_id in tax_ids
        if tax_id in approved
    ]
    return ["DUPLICATE_IN_BATCH"] if matches else [], matches


def r11_suspicious_instructions(sentences: list[str]) -> list[str]:
    """Only a warning. The instruction itself has no effect, because code decides."""
    return ["SUSPICIOUS_INSTRUCTION"] if any(map(empty_to_none, sentences)) else []


def write_record(record: dict, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    text = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    path = folder / f"{record['registration_id']}.json"
    path.write_text(text, encoding="utf-8", newline="\n")
