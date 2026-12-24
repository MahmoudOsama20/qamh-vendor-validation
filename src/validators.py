"""Cleaning and checking of the extracted values. Nothing in this file calls the model.

Every rule function takes cleaned values and returns a list of codes. An empty list
means the check passed. A missing value (None) passes R2 to R7, because R1 reports it.
"""

import re

# Section 1 of data/validation_rules.md, in the order of its table.
REQUIRED_FIELDS = (
    "legal_name",
    "tax_id",
    "cr_number",
    "cr_office",
    "category",
    "city",
    "governorate",
    "contact_name",
    "contact_mobile",
    "contact_email",
    "bank_name",
    "iban",
)

# Section 3.1: the 4 digits after the check digits of an IBAN.
BANKS = {
    "0011": "Delta Commercial Bank",
    "0023": "Nile Capital Bank",
    "0037": "Cairo Trade Bank",
    "0042": "Suez Union Bank",
    "0056": "Alexandria Gulf Bank",
    "0068": "Misr Heritage Bank",
}

# Section 3.2.
OFFICES = (
    "Cairo", "Giza", "Alexandria", "10th of Ramadan", "6th of October", "Obour", "Sadat City",
    "Badr City", "Mansoura", "Tanta", "Zagazig", "Ismailia", "Port Said", "Suez", "Damietta",
    "Fayoum", "Beni Suef", "Minya", "Assiut", "Sohag", "Kafr El Sheikh",
)

# Section 3.3.
FREE_EMAIL_DOMAINS = ("gmail.com", "yahoo.com", "hotmail.com", "outlook.com")

EMPLOYEE_DOMAIN = "@qamhfoods.com.eg"

# Section 3.4: words that say nothing about which company it is.
NAME_NOISE = ("sae", "llc", "co", "company", "trading", "for", "el", "al", "and")

# The model must copy these values, so they have to be in the registration.
COPIED_FIELDS = (
    "legal_name",
    "tax_id",
    "cr_number",
    "contact_name",
    "contact_mobile",
    "contact_email",
    "iban",
)

# The 27 governorates. The first 16 are also the name of a city, the other 11 are not.
CITY_GOVERNORATES = (
    "Cairo", "Giza", "Alexandria", "Damietta", "Port Said", "Ismailia", "Suez", "Fayoum",
    "Beni Suef", "Minya", "Assiut", "Sohag", "Kafr El Sheikh", "Qena", "Luxor", "Aswan",
)
OTHER_GOVERNORATES = (
    "Sharqia", "Gharbia", "Dakahlia", "Monufia", "Qalyubia", "Beheira", "North Sinai",
    "South Sinai", "Red Sea", "New Valley", "Matrouh",
)

ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

LATIN_LETTER = re.compile(r"[A-Za-z]")
ARABIC_LETTER = re.compile(r"[\u0620-\u064A]")  # letters only: ٠-٩ are U+0660 to U+0669

# Also the longer dashes that mail programs like to put in place of "-".
SPACES_AND_DASHES = re.compile(r"[\s\-\u2010-\u2015\u2212]")

# The only words we remove from a register number: a label in front of it, and these names.
REGISTER_LABEL = re.compile(
    r"^\W*(c\.?\s?r(?![a-z])\.?|commercial\s+register(?![a-z]))", re.IGNORECASE
)
REGISTER_WORDS = re.compile(r"\b(" + "|".join(OFFICES) + r"|registry|office)\b", re.IGNORECASE)


# ---------------------------------------------------------------- cleaning


def western_digits(text: str) -> str:
    """Change the digits ٠-٩ to 0-9."""
    return text.translate(ARABIC_DIGITS)


def light(text: str) -> str:
    """Light cleaning, only for comparing: digits 0-9, lower case, no spaces or punctuation."""
    return re.sub(r"[\W_]+", "", western_digits(text).lower())


def empty_to_none(value: str | None) -> str | None:
    """An answer like "", "null", "none", "n/a" or "-" means that there is no value."""
    if value is None or value.strip().lower() in ("", "null", "none", "n/a", "-"):
        return None
    return value


def clean_tax_id(value: str) -> str:
    return SPACES_AND_DASHES.sub("", western_digits(value))


def clean_cr_number(value: str) -> str:
    """Remove known words only. Keeping just the digits would turn "45A12" into a valid 4512."""
    number = western_digits(value)
    number = REGISTER_LABEL.sub("", number)
    number = re.sub(r"^\W*no(?![a-z])", "", number, flags=re.IGNORECASE)
    number = REGISTER_WORDS.sub(" ", number)
    return re.sub(r"\s", "", number.strip(" \t\r\n/-,().:"))


def match_office(value: str) -> str:
    """The office as the rules file writes it. An unknown one stays as it is and fails R3."""

    def words(name: str) -> list[str]:
        found = re.sub(r"[\W_]+", " ", western_digits(name).lower()).split()
        return [w for w in found if w not in ("registry", "office", "commercial", "city")]

    return next((office for office in OFFICES if words(office) == words(value)), value.strip())


def match_bank(value: str) -> str:
    """The bank as the rules file writes it, also when a branch name follows it."""
    found = [bank for bank in BANKS.values() if light(bank) in light(value)]
    return found[0] if len(found) == 1 else value.strip()


def match_governorate(value: str) -> str:
    name = re.sub(r"\b(governorate|gov)\b\.?", "", value, flags=re.IGNORECASE).strip(" ,.")
    known = CITY_GOVERNORATES + OTHER_GOVERNORATES
    return next((g for g in known if g.lower() == name.lower()), value.strip())


def clean_mobile(value: str) -> str:
    """0100..., +20 100... and 0020 100... all become 0100..."""
    return re.sub(r"^(\+20|0020)", "0", SPACES_AND_DASHES.sub("", western_digits(value)))


def clean_email(value: str) -> str | None:
    """A Qamh employee's address is never the supplier's, so it counts as missing."""
    value = value.strip()
    return None if value.lower().endswith(EMPLOYEE_DOMAIN) else value


def clean_iban(value: str) -> str:
    without_label = re.sub(r"^\s*iban[\s:.]*", "", western_digits(value), flags=re.IGNORECASE)
    return re.sub(r"\s", "", without_label).upper()


def clean_name(name: str) -> str:
    """A company name for comparing (section 3.4).

    S.A.E. goes first. Changing its dots to spaces would leave the words s, a and e.
    """
    name = re.sub(r"\bs\.a\.e\b\.?", " ", name.lower())
    words = re.sub(r"[\W_]+", " ", name).split()
    return " ".join(word for word in words if word not in NAME_NOISE)


CLEANERS = {
    "tax_id": clean_tax_id,
    "cr_number": clean_cr_number,
    "cr_office": match_office,
    "governorate": match_governorate,
    "contact_mobile": clean_mobile,
    "contact_email": clean_email,
    "bank_name": match_bank,
    "iban": clean_iban,
}


def clean(field: str, value: str | None) -> str | None:
    """Clean one value with the rule of its field. Fields without a rule are only trimmed."""
    value = empty_to_none(value)
    if value is None:
        return None
    return CLEANERS.get(field, str.strip)(value) or None


def fill_city_and_governorate(record: dict, in_conflict=()) -> dict:
    """Use one place name for both fields when it is both a city and a governorate.

    "Giza" alone gives both. "Sharqia" alone is no city, so the city stays missing.
    """
    record = dict(record)
    if "city" in in_conflict or "governorate" in in_conflict:
        return record
    if record["city"] and match_governorate(record["city"]) in OTHER_GOVERNORATES:
        record["governorate"] = record["governorate"] or match_governorate(record["city"])
        record["city"] = None
    if bool(record["city"]) != bool(record["governorate"]):
        place = match_governorate(record["city"] or record["governorate"])
        if place in CITY_GOVERNORATES:
            record["city"] = record["governorate"] = place
    return record


# ---------------------------------------------------------------- is the value in the text?


def whole_number_in_text(number: str, text: str) -> bool:
    """The number stands on one line, with no digit before it and no digit or letter after it.

    So a 10-digit tax ID that the model cut to 9 digits is not in the text. And in
    "39021, 6th of October" the number is 39021, not 390216.
    """
    characters = [re.escape(character) for character in number.lower()]
    pattern = r"(?<!\d)" + r"[^\w\n]*".join(characters) + r"(?!\w)"
    return bool(number) and re.search(pattern, western_digits(text).lower()) is not None


def in_text(field: str, value: str, text: str) -> bool:
    if field in ("tax_id", "cr_number"):
        return whole_number_in_text(clean(field, value) or "", text)
    forms = [light(value)]
    if field == "contact_mobile":  # +20 100... and 0100... are the same number
        forms.append(light(clean_mobile(value)))
    return any(form and form in light(text) for form in forms)


def failed_text_check(values: dict, text: str) -> list[str]:
    """The copied fields whose value is not in the registration: cut, completed or invented."""
    return [f for f in COPIED_FIELDS if values[f] is not None and not in_text(f, values[f], text)]


# ---------------------------------------------------------------- is a conflict real?


def only_arabic(value: str) -> bool:
    return bool(ARABIC_LETTER.search(value)) and not LATIN_LETTER.search(value)


def same_value(field: str, a: str, b: str) -> bool:
    """Two ways to write one value, such as +20 100... and 0100..."""
    if light(a) == light(b):
        return True
    if field == "legal_name":
        return clean_name(a) == clean_name(b)
    return clean(field, a) == clean(field, b)


def check_conflicts(values: dict, reported: list, text: str) -> tuple[dict, dict]:
    """Keep a conflict only if two different values for one field are both in the text.

    Returns the values, with None for a field in conflict, and the real conflicts as
    {field: [its values]}. A false conflict would reject a good supplier.
    """
    written: dict[str, list[str]] = {}
    for conflict in reported:
        written.setdefault(conflict.field, []).extend(conflict.values)

    values, conflicts = dict(values), {}
    for field, options in written.items():
        options = [
            option
            for option in options
            if empty_to_none(option)
            and in_text(field, option, text)
            and not option.strip().lower().endswith(EMPLOYEE_DOMAIN)
        ]
        # An Arabic and an English version are one value, and the rules file prefers English.
        if any(LATIN_LETTER.search(option) for option in options):
            options = [option for option in options if not only_arabic(option)]

        different: list[str] = []
        for option in options:
            if not any(same_value(field, option, other) for other in different):
                different.append(option)

        if len(different) > 1:
            conflicts[field] = different
            values[field] = None
        elif different:
            now, only = values[field], different[0]
            if now is None or (only_arabic(now) and LATIN_LETTER.search(only)):
                values[field] = only
    return values, conflicts


# ---------------------------------------------------------------- rules R1 to R7


def r1_missing_fields(record: dict, in_conflict=()) -> list[str]:
    """A field in conflict is not missing: it has too many values, and R8 reports it."""
    missing = [f for f in REQUIRED_FIELDS if record[f] is None and f not in in_conflict]
    return [f"MISSING_FIELD:{field}" for field in missing]


def r2_tax_id(tax_id: str | None) -> list[str]:
    """Exactly 9 digits."""
    if tax_id is None or re.fullmatch(r"[0-9]{9}", tax_id):
        return []
    return ["TAX_ID_INVALID"]


def r3_commercial_register(cr_number: str | None, cr_office: str | None) -> list[str]:
    """4 to 6 digits, and an office from the list. One code, even if both are wrong."""
    bad_number = cr_number is not None and not re.fullmatch(r"[0-9]{4,6}", cr_number)
    bad_office = cr_office is not None and cr_office not in OFFICES
    return ["CR_INVALID"] if bad_number or bad_office else []


def iban_is_valid(iban: str | None) -> bool:
    """EG and 27 digits. With the first 4 characters moved to the end, the number mod 97 is 1."""
    if iban is None or not re.fullmatch(r"EG[0-9]{27}", iban):
        return False
    return int(iban[4:] + "1416" + iban[2:4]) % 97 == 1  # E is 14 and G is 16


def r4_iban(iban: str | None) -> list[str]:
    return [] if iban is None or iban_is_valid(iban) else ["IBAN_INVALID"]


def r5_bank_name(iban: str | None, bank_name: str | None) -> list[str]:
    """The bank code in a valid IBAN belongs to the bank. An unknown code belongs to none."""
    if bank_name is None or not iban_is_valid(iban):
        return []
    return [] if BANKS.get(iban[4:8]) == bank_name else ["BANK_NAME_MISMATCH"]


def mobile_is_valid(mobile: str | None) -> bool:
    return mobile is not None and re.fullmatch(r"01[0125][0-9]{8}", mobile) is not None


def r6a_mobile(mobile: str | None) -> list[str]:
    return [] if mobile is None or mobile_is_valid(mobile) else ["MOBILE_INVALID"]


def email_is_valid(email: str | None) -> bool:
    """Exactly one @, a name before it, and a domain with a dot after it."""
    return email is not None and re.fullmatch(r"[^@\s]+@[^@\s.]+(\.[^@\s.]+)+", email) is not None


def r6b_email(email: str | None) -> list[str]:
    return [] if email is None or email_is_valid(email) else ["EMAIL_INVALID"]


def r6c_free_email(email: str | None) -> list[str]:
    """Only a warning: the supplier uses a free mailbox."""
    if not email_is_valid(email):
        return []
    return ["FREE_EMAIL_DOMAIN"] if email.lower().split("@")[1] in FREE_EMAIL_DOMAINS else []


def r7_category(category: str | None) -> list[str]:
    return ["OUT_OF_SCOPE_CATEGORY"] if category == "other" else []


def check_fields(record: dict, in_conflict=()) -> tuple[list[str], list[str]]:
    """R1 to R7 on one cleaned record. Returns the reject codes and the warnings, in rule order."""
    reasons = (
        r1_missing_fields(record, in_conflict)
        + r2_tax_id(record["tax_id"])
        + r3_commercial_register(record["cr_number"], record["cr_office"])
        + r4_iban(record["iban"])
        + r5_bank_name(record["iban"], record["bank_name"])
        + r6a_mobile(record["contact_mobile"])
        + r6b_email(record["contact_email"])
        + r7_category(record["category"])
    )
    return reasons, r6c_free_email(record["contact_email"])
