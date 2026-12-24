"""lookup_vendor finds a supplier in data/vendor_master.csv.

It runs twice for each registration. Gemini calls it as a tool, and our own code calls
it again with the cleaned values. Only the second result feeds the decision.
"""

import csv
import difflib
import re
from functools import lru_cache
from pathlib import Path

from google.genai import types

from validators import clean_iban, clean_name, western_digits

VENDOR_MASTER = Path(__file__).resolve().parent.parent / "data" / "vendor_master.csv"
NAME_MATCH = 0.90  # section 3.4 of data/validation_rules.md

# What Gemini knows about the tool. Every parameter is required but may be null, so the
# model isn't pushed to invent an IBAN when the registration has none.
DECLARATION = types.FunctionDeclaration(
    name="lookup_vendor",
    description=(
        "Search the vendor master for existing vendors with this tax ID, this IBAN or a "
        "similar legal name. Returns every match."
    ),
    parameters=types.Schema(
        type="OBJECT",
        properties={
            "tax_id": types.Schema(
                type="STRING",
                nullable=True,
                description="Tax registration number as written, or null if not given.",
            ),
            "iban": types.Schema(
                type="STRING",
                nullable=True,
                description="IBAN as written, or null if not given.",
            ),
            "name": types.Schema(
                type="STRING",
                nullable=True,
                description="Legal name of the supplier as written, or null if not given.",
            ),
        },
        required=["tax_id", "iban", "name"],
    ),
)


def digits(text: str) -> str:
    return re.sub(r"\D", "", western_digits(text))


@lru_cache(maxsize=1)
def vendors() -> list[dict]:
    """All vendors, with values ready to compare. The file mixes 3 tax ID and 2 IBAN formats."""
    with VENDOR_MASTER.open(encoding="utf-8", newline="") as file:
        return [
            {
                "vendor_id": row["vendor_id"],
                "legal_name": row["legal_name"],
                "status": row["status"],
                "tax_id": digits(row["tax_id"]),
                "iban": clean_iban(row["iban"]),
                "name": clean_name(row["legal_name"]),
            }
            for row in csv.DictReader(file)
        ]


def names_match(name: str, vendor_name: str) -> bool:
    """Both names are cleaned already. An empty one never matches."""
    if not name or not vendor_name:
        return False
    if name == vendor_name:
        return True
    return difflib.SequenceMatcher(None, name, vendor_name).ratio() >= NAME_MATCH


def lookup_vendor(tax_id: str | None, iban: str | None, name: str | None) -> list[dict]:
    """Every vendor with the same tax ID, the same IBAN or a similar name.

    An argument that is None matches nothing.
    """
    tax_id, iban, name = digits(tax_id or ""), clean_iban(iban or ""), clean_name(name or "")
    matches = []
    for vendor in vendors():
        matched_on = []
        if tax_id and tax_id == vendor["tax_id"]:
            matched_on.append("tax_id")
        if iban and iban == vendor["iban"]:
            matched_on.append("iban")
        if names_match(name, vendor["name"]):
            matched_on.append("name")
        if matched_on:
            found = {key: vendor[key] for key in ("vendor_id", "legal_name", "status")}
            matches.append({**found, "matched_on": matched_on})
    return matches
