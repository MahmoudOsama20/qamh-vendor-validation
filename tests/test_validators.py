"""Checks of the cleaning and the rules. Plain asserts, no network.

Run with: python tests/test_validators.py
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from schema import FIELDS, Extraction
from validators import (
    check_fields,
    clean,
    empty_to_none,
    fill_city_and_governorate,
    r2_tax_id,
    r3_commercial_register,
    r4_iban,
    r5_bank_name,
    r6a_mobile,
    r6b_email,
    r6c_free_email,
    r7_category,
)

# The two examples from section 3.1 of the rules file.
GOOD_IBAN = "EG81 0011 5306 2601 8159 0830 1661 3"
BAD_IBAN = "EG90 0011 5306 2601 8159 0830 1661 3"

GOOD_RECORD = {
    **dict.fromkeys(FIELDS),
    "legal_name": "Example Foods S.A.E.",
    "tax_id": "123456789",
    "cr_number": "12345",
    "cr_office": "Cairo",
    "category": "raw_materials",
    "city": "Nasr City",
    "governorate": "Cairo",
    "contact_name": "Sara Example",
    "contact_mobile": "01001234567",
    "contact_email": "sara@example.com",
    "bank_name": "Delta Commercial Bank",
    "iban": GOOD_IBAN.replace(" ", ""),
}


# ---------------------------------------------------------------- schema


def test_schema_has_17_nullable_fields_and_no_descriptions():
    nothing_found = {**dict.fromkeys(FIELDS), "conflicts": [], "suspicious_instructions": []}
    assert len(FIELDS) == 17
    assert Extraction.model_validate(nothing_found).legal_name is None
    assert '"description"' not in json.dumps(Extraction.model_json_schema())


# ---------------------------------------------------------------- R1


def test_a_complete_record_passes_every_rule():
    assert check_fields(GOOD_RECORD) == ([], [])


def test_each_missing_required_field_gets_its_own_code_in_table_order():
    record = {**GOOD_RECORD, "iban": None, "bank_name": None, "tax_id": None, "trade_name": None}
    expected = ["MISSING_FIELD:tax_id", "MISSING_FIELD:bank_name", "MISSING_FIELD:iban"]
    assert check_fields(record) == (expected, [])


def test_a_field_in_conflict_is_not_reported_as_missing():
    assert check_fields({**GOOD_RECORD, "tax_id": None}, in_conflict=["tax_id"]) == ([], [])


def test_words_for_nothing_count_as_missing():
    for word in ("", "  ", "null", "None", "N/A", "-"):
        assert empty_to_none(word) is None
    assert empty_to_none("Nadia") == "Nadia"


# ---------------------------------------------------------------- R2


def test_tax_id_formats():
    for written in ("318-402-557", "318402557", "318 402 557", "٣١٨-٤٠٢-٥٥٧", "318–402–557"):
        assert clean("tax_id", written) == "318402557"
        assert r2_tax_id(clean("tax_id", written)) == []


def test_tax_id_with_8_or_10_digits_fails():
    assert r2_tax_id(clean("tax_id", "417 362 08")) == ["TAX_ID_INVALID"]
    assert r2_tax_id(clean("tax_id", "771-903-5546")) == ["TAX_ID_INVALID"]


# ---------------------------------------------------------------- R3


def test_register_number_without_its_label_and_office():
    written = {
        "CR 30914 / Zagazig": "30914",
        "C.R. No. 30914": "30914",
        "No. 48213": "48213",
        "CR30914": "30914",
        "CR No.30914": "30914",
        "48213 / 10th of Ramadan": "48213",
        "No. 48213, 10th of Ramadan registry office": "48213",
        "Commercial register 5532 Mansoura": "5532",
        "٢٢٩٠٤": "22904",
    }
    for value, number in written.items():
        assert clean("cr_number", value) == number, value
        assert r3_commercial_register(number, "Zagazig") == []


def test_register_number_with_a_letter_fails():
    for written in ("45A12", "45A12 Beni Suef", "CR 45A12 Beni Suef"):
        assert clean("cr_number", written) == "45A12"
    assert r3_commercial_register("45A12", "Beni Suef") == ["CR_INVALID"]


def test_register_number_needs_4_to_6_digits():
    assert r3_commercial_register("123", "Cairo") == ["CR_INVALID"]
    assert r3_commercial_register("1234", "Cairo") == []
    assert r3_commercial_register("123456", "Cairo") == []
    assert r3_commercial_register("1234567", "Cairo") == ["CR_INVALID"]


def test_office_names():
    assert clean("cr_office", "10th of Ramadan registry office") == "10th of Ramadan"
    assert clean("cr_office", "Sadat City office") == "Sadat City"
    assert clean("cr_office", "6th of October City") == "6th of October"
    assert clean("cr_office", "Obour City") == "Obour"
    assert r3_commercial_register("12345", clean("cr_office", "Hurghada")) == ["CR_INVALID"]
    assert r3_commercial_register("45A12", "Hurghada") == ["CR_INVALID"]  # one code for both


# ---------------------------------------------------------------- R4 and R5


def test_iban_example_from_the_rules_is_valid():
    assert r4_iban(clean("iban", GOOD_IBAN)) == []


def test_iban_example_with_wrong_check_digits_is_invalid():
    assert r4_iban(clean("iban", BAD_IBAN)) == ["IBAN_INVALID"]


def test_iban_label_and_spaces_are_removed():
    assert clean("iban", "IBAN: eg81 0011 5306 2601 8159 0830 1661 3") == GOOD_IBAN.replace(" ", "")


def test_iban_with_a_missing_digit_is_invalid():
    assert r4_iban(clean("iban", GOOD_IBAN)[:-1]) == ["IBAN_INVALID"]


def test_bank_name_with_a_branch():
    bank = clean("bank_name", "Delta Commercial Bank, 10th of Ramadan branch")
    assert bank == "Delta Commercial Bank"
    assert r5_bank_name(clean("iban", GOOD_IBAN), bank) == []


def test_bank_code_of_another_bank():
    iban = clean("iban", GOOD_IBAN)
    assert r5_bank_name(iban, "Cairo Trade Bank") == ["BANK_NAME_MISMATCH"]
    assert r5_bank_name(iban, "Bank of Nowhere") == ["BANK_NAME_MISMATCH"]


def test_bank_is_checked_only_when_the_iban_is_valid():
    assert r5_bank_name(clean("iban", BAD_IBAN), "Cairo Trade Bank") == []
    assert r5_bank_name(None, "Cairo Trade Bank") == []


# ---------------------------------------------------------------- R6 and R7


def test_mobile_formats():
    for written in ("0100 482 3391", "+20 100 482 3391", "0020-100-482-3391", "٠١٠٠٤٨٢٣٣٩١"):
        assert clean("contact_mobile", written) == "01004823391", written
        assert r6a_mobile("01004823391") == []


def test_landline_short_and_wrong_prefix_mobiles_fail():
    for written in ("047 322 1845", "0109 552 813", "0130 482 3391", "+20 0100 482 3391"):
        assert r6a_mobile(clean("contact_mobile", written)) == ["MOBILE_INVALID"], written


def test_emails():
    assert r6b_email("n.kamel@ue-starch.com") == []
    assert r6b_email("h.barakat@deltaflour.com.eg") == []
    for wrong in ("a@b@example.com", "sara@example", "@example.com", "sara.example.com", "sara@example."):
        assert r6b_email(wrong) == ["EMAIL_INVALID"], wrong


def test_free_mailbox_is_only_a_warning():
    assert r6c_free_email("hassanbros.seeds@Gmail.com") == ["FREE_EMAIL_DOMAIN"]
    assert r6c_free_email("sara@example.com") == []
    assert check_fields({**GOOD_RECORD, "contact_email": "a@yahoo.com"}) == ([], ["FREE_EMAIL_DOMAIN"])


def test_employee_email_counts_as_missing():
    assert clean("contact_email", "ashraf.lotfy@qamhfoods.com.eg") is None


def test_other_categories_are_out_of_scope():
    assert r7_category("other") == ["OUT_OF_SCOPE_CATEGORY"]
    assert r7_category("packaging") == []


# ---------------------------------------------------------------- city and governorate


def place(city, governorate, in_conflict=()):
    record = {"city": clean("city", city), "governorate": clean("governorate", governorate)}
    filled = fill_city_and_governorate(record, in_conflict)
    return filled["city"], filled["governorate"]


def test_one_place_name_fills_both_fields():
    assert place("Giza", None) == ("Giza", "Giza")
    assert place(None, "Beni Suef Governorate") == ("Beni Suef", "Beni Suef")


def test_a_governorate_that_is_no_city_leaves_the_city_missing():
    assert place(None, "Sharqia") == (None, "Sharqia")
    assert place("Sharqia", None) == (None, "Sharqia")
    assert place("Sharqia", "Sharqia") == (None, "Sharqia")


def test_two_place_names_stay_as_they_are():
    assert place("Obour City", "qalyubia gov.") == ("Obour City", "Qalyubia")
    assert place("Borg El Arab", None) == ("Borg El Arab", None)


def test_places_in_conflict_are_not_filled():
    assert place("Giza", None, in_conflict=["governorate"]) == ("Giza", None)


if __name__ == "__main__":
    tests = [(name, test) for name, test in list(globals().items()) if name.startswith("test_")]
    for name, test in tests:
        test()
        print("ok ", name)
    print(f"{len(tests)} tests passed")
