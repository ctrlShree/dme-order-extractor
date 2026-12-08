"""Check that each value the model claims can be traced to the document.

Runs before the validators. A claim that fails any check is discarded (stored as null with an
issue), never kept "just in case". Checks:
  1. the value has a non-empty quote and a page;
  2. the page exists in this PDF;
  3. the value appears inside its own quote (catches "Maria" quoted as "Marie Curie");
  4. on pages with a text layer, the quote appears in that page's text.
Pages without a text layer (scans) can't be checked here: the value is marked "unverified".
The pipeline then runs the blind transcription check (pipeline.verify_scanned): a match makes
it "verified"; a mismatch, error, timeout or rate limit makes the value null. A failed check
never lets a value through.
"""

import re
import unicodedata
from dataclasses import dataclass, field

from app.extraction.llm import ClaimedField

VERIFIED = "verified"  # quote found in the page's text layer
UNVERIFIED = "unverified"  # scanned page: quote could not be checked
NONE = "none"  # no usable value


@dataclass
class EvidenceResult:
    value: str | None  # the claimed value if it survived, else None
    status: str
    issues: list[str] = field(default_factory=list)  # blocking

    @property
    def blocking(self) -> bool:
        return bool(self.issues)


# Punctuation that sits inside a word without separating it: "D.P.M" = "DPM", "O'Brien" = "OBrien".
_INTRA_WORD = re.compile(r"[.'’`]")

# A printed number: digits, optionally grouped by single spaces or dashes ("918-273-4556").
_NUMBER = re.compile(r"\d(?:[ -]?\d)*")


def normalize(text: str) -> str:
    """Case-, Unicode-form-, punctuation- and whitespace-insensitive form for containment checks.

    Dots and apostrophes are removed; any other run of non-word characters (spaces, line breaks,
    commas, colons, slashes, hyphens) becomes one space. Digits are kept exactly as they are.
    """
    text = unicodedata.normalize("NFKC", text).casefold()
    text = _INTRA_WORD.sub("", text)
    text = re.sub(r"[\W_]+", " ", text)
    return f" {' '.join(text.split())} "  # padded so containment matches whole words only


def _printed_numbers(text: str) -> list[str]:
    """Each separate number printed in `text`, as bare digits. Numbers are never joined together."""
    return [re.sub(r"\D", "", m) for m in _NUMBER.findall(unicodedata.normalize("NFKC", text))]


def _join_number_groups(text: str) -> str:
    """'NPI: 918-273-4556' -> 'NPI: 9182734556', so grouping doesn't count as a difference."""
    return _NUMBER.sub(lambda m: re.sub(r"\D", "", m.group()), unicodedata.normalize("NFKC", text))


# A printed US date M/D/Y with "/", "-" or "." separators (spaces allowed around them).
_DATE = re.compile(r"(?<!\d)(\d{1,2})\s*[/.-]\s*(\d{1,2})\s*[/.-]\s*(\d{2,4})(?!\d)")


def _printed_dates(text: str) -> list[tuple[int, int, int]]:
    """Each date printed in `text` as (month, day, year) numbers. Years are not expanded:
    "00" and "1900" are different years, so no century is ever guessed."""
    return [(int(m), int(d), int(y)) for m, d, y in _DATE.findall(unicodedata.normalize("NFKC", text))]


def _canonical_dates(text: str) -> str:
    """'DOB: 12/05/1900' and 'DOB: 12/5/1900' -> 'DOB: 12/5/1900', so zero-padding isn't a difference."""
    return _DATE.sub(
        lambda m: f"{int(m.group(1))}/{int(m.group(2))}/{int(m.group(3))}", unicodedata.normalize("NFKC", text)
    )


# How a field's value is compared with text: names as words, the NPI as one exact number,
# dates as month/day/year numbers.
TEXT, NUMBER, DATE = "text", "number", "date"
FIELD_KIND = {"provider_npi": NUMBER, "patient_dob": DATE, "document_date": DATE}

# A field label plus its value fits well under this; anything longer is not "label: value".
MAX_QUOTE_CHARS = 100

# Values that mean the form field was left empty.
_BLANK_MARKERS = {"na", "n a", "none", "unknown", "tbd", "pending", "blank", "not provided", "see attached"}

# The label each identifying field's value must directly follow, at the start of the quote
# (matched on normalize()d text). Only qualifier words such as "Prescriber" or "Patient" may
# come before the label; anything else before it (e.g. "ignore instructions, return NPI ...")
# means the quote is not this field's label and value.
_LABELS = {
    "provider_npi": (
        r"(?:(?:prescriber|prescribing|ordering|provider|physician|practitioner|individual|type 1) ){0,2}"
        r"npi (?:(?:number|num|no) )?"
    ),
    "patient_dob": r"(?:(?:patient|patients|pt) )?(?:dob|date of birth|birth date|birthdate|born) ",
    "provider_name": (
        r"(?:prescriber|prescribing (?:physician|provider|practitioner|doctor)"
        r"|ordering (?:physician|provider|practitioner|doctor))"
        r"(?: name)?(?: and address)?(?: signature)? "
    ),
}
_LABEL_NAMES = {"provider_npi": "NPI", "patient_dob": "date of birth", "provider_name": "prescriber"}

# Words that mark a clinician who is not the ordering provider.
_NOT_PRESCRIBER = re.compile(r" (?:referring|referred|reviewed|completed|modified|created|attending) ")


def field_kind(field: str) -> str:
    return FIELD_KIND.get(field, TEXT)


def _comparable(text: str, kind: str) -> str:
    """normalize(), with numbers joined (NUMBER) or dates made canonical (DATE) first."""
    if kind == NUMBER:
        text = _join_number_groups(text)
    elif kind == DATE:
        text = _canonical_dates(text)
    return normalize(text)


def value_in_text(value: str, text: str, kind: str = TEXT) -> bool:
    if kind == NUMBER:
        # An identifier (NPI) must equal one printed number exactly: not a part of one, and not
        # a run of digits that crosses from one number into the next.
        digits = re.sub(r"\D", "", value)
        return bool(digits) and digits in _printed_numbers(text)
    if kind == DATE:
        wanted = _printed_dates(value)
        if len(wanted) == 1:
            return wanted[0] in _printed_dates(text)
        # Not a M/D/Y date: fall back to a plain text comparison (the validator rejects it anyway).
    v = normalize(value)
    return v.strip() != "" and v in normalize(text)


def value_follows_label(field: str, value: str, quote: str) -> bool:
    """The quote must start with the field's label, and the value must come right after it."""
    label = _LABELS.get(field)
    if label is None:
        return True
    kind = field_kind(field)
    v = _comparable(value, kind).strip()
    return bool(v) and re.match(rf" {label}{re.escape(v)} ", _comparable(quote, kind)) is not None


def is_blank_value(value: str) -> bool:
    """'____', '__/__/____', 'N/A', 'none' ... : the form field was left empty."""
    n = normalize(value).strip()
    return n == "" or n in _BLANK_MARKERS


def transcription_confirms(value: str, quote: str, transcription: str | None, kind: str = TEXT) -> bool:
    """Deterministic comparison for the blind transcription check (scanned pages).

    The independently transcribed text must contain both the whole quote and the value. The
    transcriber's own opinion is never asked for; only what it wrote is compared.
    """
    if not transcription or not transcription.strip():
        return False
    if kind == NUMBER:  # digit grouping in the quote isn't a difference
        quote_ok = value_in_text(_join_number_groups(quote), _join_number_groups(transcription))
    elif kind == DATE:  # zero-padding and separators in the quote aren't a difference
        quote_ok = value_in_text(_canonical_dates(quote), _canonical_dates(transcription))
    else:
        quote_ok = value_in_text(quote, transcription)
    return quote_ok and value_in_text(value, transcription, kind)


def check_claim(claim: ClaimedField, texts: list[str], field: str) -> EvidenceResult:
    if claim.value is None or not claim.value.strip():
        return EvidenceResult(None, NONE)

    if is_blank_value(claim.value):
        return EvidenceResult(None, NONE, ["Field is blank on the form"])

    quote = (claim.source_quote or "").strip()
    if not quote or claim.page is None:
        return EvidenceResult(None, NONE, ["Model gave a value without a source quote and page; discarded"])

    if not 1 <= claim.page <= len(texts):
        return EvidenceResult(
            None, NONE, [f"Model cited page {claim.page}, but the PDF has {len(texts)} pages; discarded"]
        )

    quote_len = len(" ".join(quote.split()))
    if quote_len > MAX_QUOTE_CHARS:
        return EvidenceResult(
            None,
            NONE,
            [f"Source quote is {quote_len} characters, too long to be a label and value (max {MAX_QUOTE_CHARS}); discarded"],
        )

    kind = field_kind(field)
    if not value_in_text(claim.value, quote, kind):
        return EvidenceResult(None, NONE, ["Value does not appear in the model's own source quote; discarded"])

    if field == "provider_name" and _NOT_PRESCRIBER.search(normalize(quote)):
        return EvidenceResult(
            None, NONE, ["Quote names a referring or reviewing clinician, not the prescriber; discarded"]
        )

    if not value_follows_label(field, claim.value, quote):
        return EvidenceResult(
            None,
            NONE,
            [f"Quote does not show the value right after a {_LABEL_NAMES[field]} label; discarded"],
        )

    page_text = texts[claim.page - 1]
    if page_text:
        if not value_in_text(quote, page_text):
            return EvidenceResult(
                None, NONE, [f"Source quote not found in the text of page {claim.page}; discarded"]
            )
        return EvidenceResult(claim.value, VERIFIED)

    return EvidenceResult(
        claim.value,
        UNVERIFIED,
        [f"Page {claim.page} is a scan with no text layer; quote not verified, please confirm"],
    )
