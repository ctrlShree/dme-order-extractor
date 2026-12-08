from datetime import date

import pytest

from app.extraction.validate import (
    FieldResult,
    derive_status,
    npi_check_digit,
    split_patient_name,
    validate_dob,
    validate_npi,
    validate_person_name,
    validate_provider_name,
)

TODAY = date(2026, 12, 8)


# ---------------- NPI ----------------

@pytest.mark.parametrize("npi", ["1234567893", "1245319599", "123-456-7893", " 1234 567 893 "])
def test_valid_npis(npi):
    r = validate_npi(npi)
    assert r.ok
    assert r.value == npi.replace("-", "").replace(" ", "")


def test_sample_fax_npi_fails_luhn_and_is_not_corrected():
    # Printed on the sample fax. The correct check digit would be 5.
    r = validate_npi("9182734556")
    assert r.value is None
    assert "Luhn" in r.issues[0]
    assert "expected 5" in r.issues[0]


def test_check_digit_matches_cms_example():
    assert npi_check_digit("123456789") == 3
    assert npi_check_digit("918273455") == 5


@pytest.mark.parametrize(
    "npi, fragment",
    [
        (None, "missing"),
        ("", "missing"),
        ("123456789", "exactly 10 digits"),
        ("12345678931", "exactly 10 digits"),
        ("12345678O3", "only digits"),  # letter O, not zero
        ("١٢٣٤٥٦٧٨٩٣", "only digits"),  # non-ASCII digits
        ("1234567890", "Luhn"),
    ],
)
def test_invalid_npis(npi, fragment):
    r = validate_npi(npi)
    assert r.value is None
    assert fragment in r.issues[0]


# ---------------- DOB ----------------

def test_sample_fax_dob_is_valid_with_age_warning_as_of_visit_date():
    # The fax prints "AGE: 124", but on the 02/24/2024 visit she was 123 (birthday is in December).
    # Age is computed from the DOB, never read from the document.
    r = validate_dob("12/05/1900", today=TODAY, age_as_of=date(2024, 2, 24))
    assert r.ok
    assert r.value == date(1900, 12, 5)
    assert r.warnings and "123 on 02/24/2024" in r.warnings[0]


def test_age_defaults_to_today_without_document_date():
    r = validate_dob("12/05/1900", today=TODAY)
    assert r.ok and "126 on 12/08/2026" in r.warnings[0]


def test_dob_after_document_date_warns():
    r = validate_dob("03/01/2024", today=TODAY, age_as_of=date(2024, 2, 24))
    assert r.ok  # still a valid date; the conflict is for a human to resolve
    assert "after the document date" in r.warnings[0]


def test_future_check_uses_real_today_not_document_date():
    r = validate_dob("06/01/2025", today=TODAY, age_as_of=date(2024, 2, 24))
    assert r.value is not None  # 2025 is past today, even though it's after the document


@pytest.mark.parametrize("raw, expected", [("1/2/1980", date(1980, 1, 2)), ("02-29-2000", date(2000, 2, 29))])
def test_valid_dobs(raw, expected):
    r = validate_dob(raw, today=TODAY)
    assert r.ok and r.value == expected and not r.warnings


@pytest.mark.parametrize(
    "raw, fragment",
    [
        (None, "missing"),
        ("2/30/2024", "not a real calendar date"),
        ("02/29/2023", "not a real calendar date"),
        ("13/01/1980", "not a real calendar date"),  # not read as DD/MM
        ("02/24/24", "two-digit year"),
        ("12/09/2026", "future"),
        ("1980-01-02", "MM/DD/YYYY"),  # ISO is not accepted, to avoid month/day mix-ups
        ("January 2, 1980", "MM/DD/YYYY"),
        ("age 124", "MM/DD/YYYY"),
    ],
)
def test_invalid_dobs(raw, fragment):
    r = validate_dob(raw, today=TODAY)
    assert r.value is None
    assert fragment in r.issues[0]


def test_dob_today_is_allowed():
    assert validate_dob("12/08/2026", today=TODAY).ok


# ---------------- Names ----------------

@pytest.mark.parametrize("raw", ["Marie", "O'Brien", "Smith-Jones", "St. John", "José"])
def test_valid_name_parts(raw):
    assert validate_person_name(raw, "Patient last name").value == raw


@pytest.mark.parametrize("raw", [None, "  ", "R2D2", "Marie;", "---"])
def test_invalid_name_parts(raw):
    r = validate_person_name(raw, "Patient first name")
    assert r.value is None and r.issues


def test_name_whitespace_is_collapsed():
    assert validate_person_name("  Mary   Ann ", "x").value == "Mary Ann"


def test_split_two_part_name():
    first, last = split_patient_name("Marie Curie")
    assert (first.value, last.value) == ("Marie", "Curie")


def test_split_last_comma_first():
    first, last = split_patient_name("Curie, Marie")
    assert (first.value, last.value) == ("Marie", "Curie")


@pytest.mark.parametrize("raw", ["Mary Ann Smith", "Curie", "A, B, C"])
def test_ambiguous_names_are_not_split(raw):
    first, last = split_patient_name(raw)
    assert first.value is None and last.value is None
    assert first.issues and last.issues


# ---------------- Provider ----------------

def test_sample_fax_provider_strips_dpm():
    name, creds = validate_provider_name("Arjun Raj D.P.M")
    assert name.value == "Arjun Raj"
    assert creds == "D.P.M"


@pytest.mark.parametrize(
    "raw, name, creds",
    [
        ("Gregory House MD", "Gregory House", "MD"),
        ("Jane Doe, MD, PhD", "Jane Doe", "MD PhD"),
        ("Dr. Jane Doe", "Jane Doe", None),
        ("Jane Doe", "Jane Doe", None),
        ("Lee Ann Park NP", "Lee Ann Park", "NP"),
    ],
)
def test_provider_names(raw, name, creds):
    r, c = validate_provider_name(raw)
    assert r.value == name
    assert c == creds


@pytest.mark.parametrize("raw", [None, "MD", "House MD", "J0hn Smith MD"])
def test_invalid_provider_names(raw):
    r, _ = validate_provider_name(raw)
    assert r.value is None and r.issues


# ---------------- Status ----------------

def _all_ok():
    return {
        "patient_first_name": FieldResult("Marie"),
        "patient_last_name": FieldResult("Curie"),
        "patient_dob": FieldResult(date(1950, 1, 1)),
        "provider_name": FieldResult("Arjun Raj"),
        "provider_npi": FieldResult("1234567893"),
    }


def test_status_complete_when_all_fields_valid():
    assert derive_status(_all_ok()) == "complete"


def test_warning_does_not_block_complete():
    results = _all_ok()
    results["patient_dob"].warnings.append("age over 120")
    assert derive_status(results) == "complete"


def test_any_invalid_or_missing_field_needs_review():
    results = _all_ok()
    results["provider_npi"] = validate_npi("9182734556")
    assert derive_status(results) == "needs_review"
    results = _all_ok()
    del results["patient_dob"]
    assert derive_status(results) == "needs_review"
