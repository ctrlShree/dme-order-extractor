"""Turn the model's claims into checked order fields and an extraction report.

A claimed value is stored only if it comes with evidence (a quote and a page) and passes the
same validators as manual entry. Anything else is stored as null with the reason in the report.
"""

from dataclasses import dataclass
from datetime import date

from app.extraction import llm
from app.extraction.llm import ClaimedField, ModelOutput
from app.extraction.validate import (
    REQUIRED_FIELDS,
    FieldResult,
    derive_status,
    parse_document_date,
    validate_fields,
)


@dataclass
class ExtractionOutcome:
    values: dict[str, object]  # field name -> validated value or None
    provider_credentials: str | None
    status: str
    report: dict


def _has_evidence(claim: ClaimedField) -> bool:
    return bool(claim.source_quote and claim.source_quote.strip()) and claim.page is not None


def check_claims(output: ModelOutput, today: date | None = None) -> ExtractionOutcome:
    raw: dict[str, str | None] = {}
    pre_issues: dict[str, list[str]] = {f: [] for f in REQUIRED_FIELDS}

    for name in REQUIRED_FIELDS:
        claim: ClaimedField = getattr(output, name)
        if claim.value is None or not claim.value.strip():
            pre_issues[name].append(f"Not found in document: {claim.reason_if_null or 'no reason given'}")
            continue
        if not _has_evidence(claim):
            # A value with no quote/page can't be traced to the fax, so it is never stored.
            pre_issues[name].append("Model gave a value without a source quote and page; discarded")
            continue
        raw[name] = claim.value

    document_warnings: list[str] = []
    age_as_of = None
    doc_claim = output.document_date
    if doc_claim and doc_claim.value and _has_evidence(doc_claim):
        age_as_of = parse_document_date(doc_claim.value, today=today)
        if age_as_of is None:
            document_warnings.append("Document date could not be read as a real date; age measured from today")

    results, credentials = validate_fields(raw, age_as_of=age_as_of)

    fields_report = {}
    values = {}
    for name in REQUIRED_FIELDS:
        claim = getattr(output, name)
        result = results.get(name, FieldResult())
        value = result.value
        values[name] = value
        fields_report[name] = {
            "value": value.isoformat() if isinstance(value, date) else value,
            "raw_text": claim.source_quote,
            "claimed_value": claim.value,
            "page": claim.page,
            "confidence": claim.confidence,
            "issues": pre_issues[name] + result.issues,
            "warnings": result.warnings,
        }

    return ExtractionOutcome(
        values=values,
        provider_credentials=credentials,
        status=derive_status(results),  # fields that failed evidence checks never reach `results`
        report={"fields": fields_report, "document_warnings": document_warnings},
    )


def extract_order(pdf_bytes: bytes) -> ExtractionOutcome:
    """Raises llm.ExtractionUnavailable / llm.ExtractionMalformed; never returns guessed fields."""
    return check_claims(llm.extract_fields(pdf_bytes))
