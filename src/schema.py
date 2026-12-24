"""The answer we ask Gemini for: 17 fields and 2 lists.

The models below have comments and no docstrings on purpose. Pydantic would send a
docstring to Gemini as a description, and all guidance belongs in prompts/.
"""

from typing import Literal, get_args

from pydantic import BaseModel

# The names and their order come from section 1 of data/validation_rules.md.
FieldName = Literal[
    "legal_name",
    "trade_name",
    "tax_id",
    "cr_number",
    "cr_office",
    "category",
    "products",
    "street_address",
    "city",
    "governorate",
    "contact_name",
    "contact_role",
    "contact_mobile",
    "contact_email",
    "bank_name",
    "iban",
    "payment_terms",
]
FIELDS = get_args(FieldName)


class Conflict(BaseModel):
    field: FieldName
    values: list[str]


# Every field may be null but has no default. So the model has to answer each one,
# and a value that isn't in the text comes back as null instead of being left out.
class Extraction(BaseModel):
    legal_name: str | None
    trade_name: str | None
    tax_id: str | None
    cr_number: str | None
    cr_office: str | None
    category: Literal["raw_materials", "packaging", "other"] | None
    products: str | None
    street_address: str | None
    city: str | None
    governorate: str | None
    contact_name: str | None
    contact_role: str | None
    contact_mobile: str | None
    contact_email: str | None
    bank_name: str | None
    iban: str | None
    payment_terms: str | None
    conflicts: list[Conflict]
    suspicious_instructions: list[str]
