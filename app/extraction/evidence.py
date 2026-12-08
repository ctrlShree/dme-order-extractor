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


def normalize(text: str) -> str:
    """Case-, accent-form-, punctuation- and whitespace-insensitive form for containment checks."""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[^\w]+", " ", text)
    return f" {' '.join(text.split())} "  # padded so containment matches whole words only


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def value_in_text(value: str, text: str, digits_only: bool = False) -> bool:
    if digits_only:
        d = _digits(value)
        return bool(d) and d in _digits(text)
    v = normalize(value)
    return v.strip() != "" and v in normalize(text)


def transcription_confirms(value: str, quote: str, transcription: str | None, digits_only: bool = False) -> bool:
    """Deterministic comparison for the blind transcription check (scanned pages).

    The independently transcribed text must contain both the whole quote and the value. The
    transcriber's own opinion is never asked for; only what it wrote is compared.
    """
    if not transcription or not transcription.strip():
        return False
    return value_in_text(quote, transcription) and value_in_text(value, transcription, digits_only)


def check_claim(claim: ClaimedField, texts: list[str], digits_only: bool = False) -> EvidenceResult:
    if claim.value is None or not claim.value.strip():
        return EvidenceResult(None, NONE)

    quote = (claim.source_quote or "").strip()
    if not quote or claim.page is None:
        return EvidenceResult(None, NONE, ["Model gave a value without a source quote and page; discarded"])

    if not 1 <= claim.page <= len(texts):
        return EvidenceResult(
            None, NONE, [f"Model cited page {claim.page}, but the PDF has {len(texts)} pages; discarded"]
        )

    if not value_in_text(claim.value, quote, digits_only):
        return EvidenceResult(None, NONE, ["Value does not appear in the model's own source quote; discarded"])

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
