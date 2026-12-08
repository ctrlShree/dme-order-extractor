"""Matching rules used to check values against quotes and transcriptions."""

import pytest

from app.extraction.evidence import DATE, NUMBER, transcription_confirms, value_in_text


# ---------------- Names: whitespace, case and punctuation don't matter ----------------

@pytest.mark.parametrize(
    "quote, transcription",
    [
        ("Arjun Raj D.P.M", "Arjun Raj DPM"),
        ("Arjun Raj DPM", "Arjun Raj D.P.M"),
        ("Arjun Raj D.P.M", "Prescriber: ARJUN RAJ d.p.m."),
        ("Arjun Raj\nD.P.M", "Arjun Raj D.P.M"),  # quote broken across lines
        ("Arjun Raj D.P.M", "Arjun   Raj\r\n  D.P.M"),  # transcription broken across lines
        ("O'Brien, Kate", "OBrien Kate"),
        ("Smith-Jones", "Smith Jones"),
    ],
)
def test_name_formatting_differences_still_confirm(quote, transcription):
    value = quote.split()[0]
    assert transcription_confirms(value, quote, transcription)


@pytest.mark.parametrize(
    "value, quote, transcription",
    [
        ("Marie", "Marie Curie", "Maria Curie"),  # one letter differs
        ("Marie", "Marie Curie", "Mariel Curie"),  # whole words only
        ("Arjun", "Arjun Raj D.P.M", "Arjun Raj"),  # transcription lacks part of the quote
        ("Raj", "Arjun Raj", "Arjun Rajan"),
    ],
)
def test_real_differences_are_rejected(value, quote, transcription):
    assert not transcription_confirms(value, quote, transcription)


@pytest.mark.parametrize("transcription", [None, "", "   \n "])
def test_empty_transcription_never_confirms(transcription):
    assert not transcription_confirms("Marie", "Marie Curie", transcription)


# ---------------- NPI: digits compared exactly, as one printed number ----------------

@pytest.mark.parametrize(
    "text", ["9182734556", "NPI: 9182734556", "NPI 918-273-4556", "NPI 918 273 4556", "Phone: 912-219-2310  NPI: 9182734556"]
)
def test_npi_matches_one_printed_number(text):
    assert value_in_text("9182734556", text, kind=NUMBER)


@pytest.mark.parametrize(
    "value, text",
    [
        ("9182734555", "NPI: 9182734556"),  # one digit differs
        ("918273455", "NPI: 9182734556"),  # part of a number
        ("2310918273", "Phone 912-219-2310 NPI: 9182734556"),  # digits crossing two numbers
        ("9182734556", "NPI: 91827345561"),  # number is longer
    ],
)
def test_npi_rejects_anything_but_an_exact_number(value, text):
    assert not value_in_text(value, text, kind=NUMBER)


def test_npi_transcription_must_show_the_same_number():
    assert transcription_confirms("9182734556", "NPI: 9182734556", "Prescriber NPI: 918-273-4556", kind=NUMBER)
    assert not transcription_confirms("9182734555", "NPI: 9182734555", "Prescriber NPI: 9182734556", kind=NUMBER)


# ---------------- DOB: month, day and year compared as numbers ----------------

@pytest.mark.parametrize(
    "transcription",
    [
        "12/05/1900",
        "12/5/1900",  # no zero-padding: same date
        "DOB: 12/5/1900",
        "dob 12-05-1900",
        "12 / 05 / 1900",
        "12.05.1900",
    ],
)
def test_dob_same_month_day_year_confirms(transcription):
    assert transcription_confirms("12/05/1900", "12/05/1900", transcription, kind=DATE)


def test_dob_quote_label_must_also_be_transcribed():
    # The whole quote must be on the page, label included, not just the date.
    assert transcription_confirms("12/05/1900", "DOB: 12/05/1900", "DOB: 12/5/1900", kind=DATE)
    assert not transcription_confirms("12/05/1900", "DOB: 12/05/1900", "Visit: 12/05/1900", kind=DATE)


def test_dob_padding_differs_in_value_and_quote():
    assert value_in_text("12/5/1900", "Patient Date of Birth 12/05/1900", DATE)
    assert transcription_confirms("12/5/1900", "DOB 12/5/1900", "DOB: 12/05/1900", kind=DATE)


@pytest.mark.parametrize(
    "transcription",
    [
        "12/05/1990",  # different year
        "12/06/1900",  # different day
        "05/12/1900",  # month and day swapped
        "12/05/00",  # two-digit year: never read as 1900
        "112/05/1900",
        "12/05/19001",
        "12051900",  # no separators: not a date
    ],
)
def test_dob_different_numbers_are_rejected(transcription):
    assert not transcription_confirms("12/05/1900", "DOB: 12/05/1900", transcription, kind=DATE)


def test_dob_must_be_a_date_on_the_line_not_digits_elsewhere():
    assert not value_in_text("12/05/1900", "Visit Date: 02/24/24  Encounter 12051900", DATE)
