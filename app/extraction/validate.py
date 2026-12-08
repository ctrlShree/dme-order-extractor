"""Field validators shared by PDF extraction and manual order edits.

Every validator returns a FieldResult. On any failure the value is None and `issues` says why.
Validators never "fix" input: an NPI with a bad check digit is rejected, not corrected.
`warnings` are worth showing a reviewer but don't block an order from being complete.
"""

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

# CMS NPI check digit: Luhn over the prefix 80840 plus the first 9 digits of the NPI.
_NPI_PREFIX = "80840"

_DOB_RE = re.compile(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{2}|\d{4})$")

_NAME_PUNCTUATION = set(" -'.")

# Compared after removing dots and uppercasing, so "D.P.M" and "dpm" both match DPM.
_CREDENTIALS = {"MD", "DO", "DPM", "NP", "PA", "PAC", "APRN", "FNP", "CNP", "DNP", "RN", "DC", "OD", "PHD"}
_HONORIFICS = {"DR"}

MAX_PLAUSIBLE_AGE = 120


@dataclass
class FieldResult:
    value: Any = None
    issues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.value is not None and not self.issues


def _fail(issue: str) -> FieldResult:
    return FieldResult(value=None, issues=[issue])


def _is_blank(raw: str | None) -> bool:
    return raw is None or not raw.strip()


# ---------------- NPI ----------------

def npi_check_digit(first_nine: str) -> int:
    """Luhn check digit for an NPI, per CMS (prefix 80840 + first nine digits)."""
    digits = [int(d) for d in _NPI_PREFIX + first_nine]
    total = 0
    # The check digit will be appended on the right, so double every second digit starting
    # with the rightmost one of what we have.
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (10 - total % 10) % 10


def validate_npi(raw: str | None) -> FieldResult:
    if _is_blank(raw):
        return _fail("NPI is missing")
    digits = re.sub(r"[\s-]", "", raw)
    if not digits.isdigit() or not digits.isascii():
        return _fail("NPI must contain only digits")
    if len(digits) != 10:
        return _fail(f"NPI must be exactly 10 digits (got {len(digits)})")
    expected = npi_check_digit(digits[:9])
    if int(digits[9]) != expected:
        return _fail(
            f"NPI fails the CMS Luhn check (last digit is {digits[9]}, expected {expected}); "
            "not corrected, needs human review"
        )
    return FieldResult(value=digits)


# ---------------- Date of birth ----------------

def validate_dob(raw: str | None, today: date | None = None, age_as_of: date | None = None) -> FieldResult:
    """US MM/DD/YYYY only. Two-digit years are rejected as ambiguous, never guessed.

    `today` is the real current date, used for the "not in the future" check.
    `age_as_of` is the date to measure age at for the plausibility warning: the document's
    date when known (a fax from 2024 states the patient's age in 2024), otherwise today.
    An age printed on the document is never used to derive or check the DOB.
    """
    if _is_blank(raw):
        return _fail("Date of birth is missing")
    today = today or date.today()
    age_as_of = age_as_of or today
    m = _DOB_RE.match(raw.strip())
    if not m:
        return _fail("Date of birth is not in MM/DD/YYYY format")
    month, day, year = m.group(1), m.group(2), m.group(3)
    if len(year) == 2:
        return _fail("Date of birth has a two-digit year, which is ambiguous (century unknown)")
    try:
        dob = date(int(year), int(month), int(day))
    except ValueError:
        return _fail("Date of birth is not a real calendar date")
    if dob > today:
        return _fail("Date of birth is in the future")

    result = FieldResult(value=dob)
    if age_as_of < dob:  # document dated before the birth: the DOB or the date is wrong
        result.warnings.append(f"Date of birth is after the document date {age_as_of:%m/%d/%Y}; please confirm")
        return result
    age = age_as_of.year - dob.year - ((age_as_of.month, age_as_of.day) < (dob.month, dob.day))
    if age > MAX_PLAUSIBLE_AGE:
        result.warnings.append(
            f"Patient age would be {age} on {age_as_of:%m/%d/%Y}, over {MAX_PLAUSIBLE_AGE}; please confirm"
        )
    return result


_DOC_DATE_RE = re.compile(r"^(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})$")


def parse_document_date(raw: str | None, today: date | None = None) -> date | None:
    """The date an order was written (signature or visit date), used only to measure age.

    Unlike a DOB, a two-digit year is read as 20YY: a fax is recent, and this date only changes
    the wording of an age warning, never a stored field. Returns None if not a real past date.
    """
    if _is_blank(raw):
        return None
    m = _DOC_DATE_RE.match(raw.strip())
    if not m:
        return None
    year = int(m.group(3))
    if year < 100:
        year += 2000
    try:
        d = date(year, int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None
    return d if d <= (today or date.today()) else None


# ---------------- Names ----------------

def _clean_spaces(s: str) -> str:
    return " ".join(s.split())


def _name_issue(name: str) -> str | None:
    if not any(ch.isalpha() for ch in name):
        return "must contain letters"
    bad = sorted({ch for ch in name if not (ch.isalpha() or ch in _NAME_PUNCTUATION)})
    if bad:
        return f"contains characters not allowed in a name: {''.join(bad)!r}"
    return None


def validate_person_name(raw: str | None, label: str) -> FieldResult:
    """A single name part, e.g. a patient's first or last name."""
    if _is_blank(raw):
        return _fail(f"{label} is missing")
    name = _clean_spaces(raw)
    issue = _name_issue(name)
    if issue:
        return _fail(f"{label} {issue}")
    return FieldResult(value=name)


def split_patient_name(raw: str | None) -> tuple[FieldResult, FieldResult]:
    """Split a full patient name into (first, last) only when it is unambiguous.

    "Marie Curie" and "Curie, Marie" are unambiguous. Three or more parts without a comma
    (middle name vs. compound surname?) are not, so both parts come back null with an issue.
    """
    if _is_blank(raw):
        return _fail("Patient first name is missing"), _fail("Patient last name is missing")
    name = _clean_spaces(raw)
    if name.count(",") == 1:
        last, first = (p.strip() for p in name.split(","))
    elif "," not in name and len(name.split(" ")) == 2:
        first, last = name.split(" ")
    else:
        issue = f"Cannot split patient name into first and last unambiguously ({len(name.split())} parts)"
        return _fail(issue), _fail(issue)
    return (
        validate_person_name(first, "Patient first name"),
        validate_person_name(last, "Patient last name"),
    )


def _norm_token(token: str) -> str:
    return token.replace(".", "").replace("-", "").upper()


def validate_provider_name(raw: str | None) -> tuple[FieldResult, str | None]:
    """Validate a provider name and split off credentials.

    Returns (name result, credentials). "Arjun Raj D.P.M" -> ("Arjun Raj", "D.P.M").
    """
    if _is_blank(raw):
        return _fail("Provider name is missing"), None

    # Credentials may follow a comma ("Jane Doe, MD, PhD") or just a space ("Arjun Raj D.P.M").
    tokens = _clean_spaces(raw.replace(",", " , ")).split(" ")
    tokens = [t for t in tokens if t != ","]
    if tokens and _norm_token(tokens[0]) in _HONORIFICS:
        tokens = tokens[1:]
    credentials = []
    while tokens and _norm_token(tokens[-1]) in _CREDENTIALS:
        credentials.insert(0, tokens.pop())
    creds = " ".join(credentials) or None

    if not tokens:
        return _fail("Provider name is missing (only credentials found)"), creds
    name = " ".join(tokens)
    issue = _name_issue(name)
    if issue:
        return _fail(f"Provider name {issue}"), creds
    if len(tokens) < 2:
        return _fail("Provider name looks incomplete (need first and last name)"), creds
    return FieldResult(value=name), creds


# Template / example names printed on blank forms. Extraction only: a human typing one of these
# into the API may mean a real person, so manual entry doesn't use this list.
_PLACEHOLDER_FULL_NAMES = {
    "john doe", "jane doe", "baby doe", "richard roe", "jane roe", "john q public", "test patient",
    "sample patient", "patient name", "first last", "firstname lastname", "first name last name",
    "test test", "doctor name", "physician name", "prescriber name",
}
_PLACEHOLDER_NAME_PARTS = {
    "first", "last", "first name", "last name", "firstname", "lastname", "name", "patient", "test",
    "sample", "xxx", "xxxx",
}


def _name_key(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", "", text.casefold()).split())


def is_placeholder_name(full_name: str) -> bool:
    return _name_key(full_name) in _PLACEHOLDER_FULL_NAMES


def is_placeholder_name_part(part: str) -> bool:
    return _name_key(part) in _PLACEHOLDER_NAME_PARTS


# ---------------- Whole order ----------------

REQUIRED_FIELDS = ("patient_first_name", "patient_last_name", "patient_dob", "provider_name", "provider_npi")


def validate_fields(
    raw: dict[str, str | None], age_as_of: date | None = None
) -> tuple[dict[str, FieldResult], str | None]:
    """Validate whichever of the five order fields are present in `raw`.

    Returns per-field results and, if `provider_name` was given, its stripped credentials.
    """
    results: dict[str, FieldResult] = {}
    credentials = None
    for key, value in raw.items():
        if key == "patient_first_name":
            results[key] = validate_person_name(value, "Patient first name")
        elif key == "patient_last_name":
            results[key] = validate_person_name(value, "Patient last name")
        elif key == "patient_dob":
            results[key] = validate_dob(value, age_as_of=age_as_of)
        elif key == "provider_name":
            results[key], credentials = validate_provider_name(value)
        elif key == "provider_npi":
            results[key] = validate_npi(value)
        else:
            raise KeyError(f"Unknown order field: {key}")
    return results, credentials


def derive_status(results: dict[str, FieldResult]) -> str:
    """`complete` only when all five required fields are present and valid; warnings don't block."""
    if all(f in results and results[f].ok for f in REQUIRED_FIELDS):
        return "complete"
    return "needs_review"
