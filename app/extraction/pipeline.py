"""Turn the model's claims into checked order fields and an extraction report.

A claimed value is stored only if it passes the evidence checks (evidence.py) and the same
validators as manual entry. Anything else is stored as null with the reason in the report.
"""

from dataclasses import dataclass
from datetime import date

from app.extraction import llm
from app.extraction.evidence import NONE, check_claim
from app.extraction.llm import ModelOutput
from app.extraction.validate import REQUIRED_FIELDS, parse_document_date, validate_fields


@dataclass
class ExtractionOutcome:
    values: dict[str, object]  # field name -> validated value or None
    provider_credentials: str | None
    status: str
    report: dict


def status_from_report(values: dict[str, object], fields_report: dict) -> str:
    """`complete` only if every required field has a value and no unresolved blocking issue."""
    for name in REQUIRED_FIELDS:
        if values.get(name) is None:
            return "needs_review"
        f = fields_report.get(name)
        if f and f["issues"] and not f.get("resolved_by_user"):
            return "needs_review"
    return "complete"


def check_claims(output: ModelOutput, texts: list[str], today: date | None = None) -> ExtractionOutcome:
    """`texts` is the text layer of each page ("" for scanned pages); its length is the page count."""
    conflicts = {c.field: c for c in output.conflicts}
    document_warnings: list[str] = []
    if "visit_date" in conflicts:
        c = conflicts["visit_date"]
        document_warnings.append(
            f"Visit date differs between pages: {', '.join(f'{v!r} (page {p})' for v, p in zip(c.values, c.pages))}"
        )

    evidence = {}
    pre_issues: dict[str, list[str]] = {}
    raw: dict[str, str] = {}
    for name in REQUIRED_FIELDS:
        claim = getattr(output, name)
        ev = check_claim(claim, texts, digits_only=(name == "provider_npi"))
        evidence[name] = ev
        pre_issues[name] = list(ev.issues)
        if ev.status == NONE and not ev.issues:
            pre_issues[name].append(f"Not found in document: {claim.reason_if_null or 'no reason given'}")
        if name in conflicts:
            c = conflicts[name]
            pages = ", ".join(str(p) for p in c.pages)
            pre_issues[name].append(f"Pages disagree on this field (pages {pages}); not choosing one")
            continue
        if ev.value is not None:
            raw[name] = ev.value

    age_as_of = None
    doc_claim = output.document_date
    if doc_claim and doc_claim.value:
        doc_ev = check_claim(doc_claim, texts)
        age_as_of = parse_document_date(doc_ev.value, today=today) if doc_ev.value else None
        if age_as_of is None:
            document_warnings.append("Document date could not be confirmed as a real date; age measured from today")

    results, credentials = validate_fields(raw, age_as_of=age_as_of)

    fields_report = {}
    values = {}
    for name in REQUIRED_FIELDS:
        claim = getattr(output, name)
        result = results.get(name)
        value = result.value if result else None
        values[name] = value
        fields_report[name] = {
            "value": value.isoformat() if isinstance(value, date) else value,
            "raw_text": claim.source_quote,
            "claimed_value": claim.value,
            "page": claim.page,
            "confidence": claim.confidence,
            "evidence": evidence[name].status if value is not None else NONE,
            "issues": pre_issues[name] + (result.issues if result else []),
            "warnings": result.warnings if result else [],
        }

    return ExtractionOutcome(
        values=values,
        provider_credentials=credentials if values["provider_name"] is not None else None,
        status=status_from_report(values, fields_report),
        report={"fields": fields_report, "document_warnings": document_warnings},
    )


def extract_order(pdf_bytes: bytes, texts: list[str]) -> ExtractionOutcome:
    """Raises llm.ExtractionUnavailable / llm.ExtractionMalformed; never returns guessed fields."""
    return check_claims(llm.extract_fields(pdf_bytes), texts)
