"""Turn the model's claims into checked order fields and an extraction report.

A claimed value is stored only if it passes the evidence checks (evidence.py), the same
validators as manual entry, and, on scanned pages, the blind transcription check.
Anything else is stored as null with the reason in the report.
"""

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date

from pypdf import PdfReader

from app.extraction import llm
from app.extraction.evidence import (
    NONE,
    UNVERIFIED,
    VERIFIED,
    check_claim,
    field_kind,
    transcription_confirms,
)
from app.extraction.llm import ModelOutput
from app.extraction.pdf_text import page_texts, single_page_pdf
from app.extraction.validate import (
    REQUIRED_FIELDS,
    is_placeholder_name,
    is_placeholder_name_part,
    parse_document_date,
    validate_fields,
)

# (page_number, quote) -> transcription of what is printed there, or None.
Verifier = Callable[[int, str], str | None]

MAX_PARALLEL_CHECKS = 4
RATE_LIMIT_RETRY_DELAY_S = 5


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


def verify_scanned(checks: dict[tuple[int, str], None], verifier: Verifier) -> dict[tuple[int, str], object]:
    """Run the blind check once per distinct (page, quote). Each result is a transcription or the
    exception raised; nothing raised here escapes (a failed check must null the value, not 503)."""

    def attempt(key):
        try:
            return verifier(*key)
        except Exception as exc:  # noqa: BLE001  any failure is a failed check
            return exc

    def run(key):
        result = attempt(key)
        if isinstance(result, llm.RateLimited):
            # The free tier's per-minute limit is easy to hit with parallel checks: retry once.
            # A second 429 stays a failed check (value null).
            time.sleep(RATE_LIMIT_RETRY_DELAY_S)
            result = attempt(key)
        return result

    keys = list(checks)
    if not keys:
        return {}
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_CHECKS, len(keys))) as pool:
        return dict(zip(keys, pool.map(run, keys)))


def _failure_reason(result: object) -> str:
    if isinstance(result, (llm.ExtractionUnavailable, llm.ExtractionMalformed)):
        return str(result)
    if isinstance(result, Exception):
        return f"unexpected {type(result).__name__}"  # message omitted: could contain PHI
    if result is None or not str(result).strip():
        return "the checker found no such text on the page"
    return "the checker's transcription of the page does not match the quote"


def check_claims(
    output: ModelOutput, texts: list[str], verifier: Verifier | None = None, today: date | None = None
) -> ExtractionOutcome:
    """`texts` is the text layer of each page ("" for scanned pages); its length is the page count.

    With `verifier`, values on scanned pages get the blind transcription check. Without it they
    stay "unverified" (blocking `complete`).
    """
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
        ev = check_claim(claim, texts, field=name)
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
        doc_ev = check_claim(doc_claim, texts, field="document_date")
        age_as_of = parse_document_date(doc_ev.value, today=today) if doc_ev.value else None
        if age_as_of is None:
            document_warnings.append("Document date could not be confirmed as a real date; age measured from today")

    results, credentials = validate_fields(raw, age_as_of=age_as_of)
    values = {name: (results[name].value if name in results else None) for name in REQUIRED_FIELDS}

    # Template names printed on blank forms ("John Doe", "First Name") are not a real person.
    placeholder = "Looks like a template placeholder name, not a real person; discarded"
    first, last = values["patient_first_name"], values["patient_last_name"]
    if first and last and is_placeholder_name(f"{first} {last}"):
        for name in ("patient_first_name", "patient_last_name"):
            values[name] = None
            pre_issues[name].append(placeholder)
    for name in ("patient_first_name", "patient_last_name"):
        if values[name] and is_placeholder_name_part(values[name]):
            values[name] = None
            pre_issues[name].append(placeholder)
    if values["provider_name"] and is_placeholder_name(values["provider_name"]):
        values["provider_name"] = None
        pre_issues["provider_name"].append(placeholder)
    evidence_status = {name: (evidence[name].status if values[name] is not None else NONE) for name in REQUIRED_FIELDS}

    # A scanned value the validators already rejected is null; its "not verified" note would mislead.
    for name in REQUIRED_FIELDS:
        if evidence[name].status == UNVERIFIED and values[name] is None:
            pre_issues[name] = [i for i in pre_issues[name] if i not in evidence[name].issues]

    # Blind check for scanned-page values that are otherwise valid (invalid ones are null anyway).
    if verifier is not None:
        pending = {
            name: (getattr(output, name).page, getattr(output, name).source_quote.strip())
            for name in REQUIRED_FIELDS
            if evidence_status[name] == UNVERIFIED and not results[name].issues
        }
        outcomes = verify_scanned(dict.fromkeys(pending.values()), verifier)
        for name, key in pending.items():
            result = outcomes[key]
            claim = getattr(output, name)
            confirmed = isinstance(result, str) and transcription_confirms(
                claim.value, key[1], result, kind=field_kind(name)
            )
            unverified_note = evidence[name].issues  # the "scan, not verified" issue
            pre_issues[name] = [i for i in pre_issues[name] if i not in unverified_note]
            if confirmed:
                evidence_status[name] = VERIFIED
            else:
                values[name] = None
                evidence_status[name] = NONE
                pre_issues[name].append(f"Verification failed: {_failure_reason(result)}; value discarded")

    fields_report = {}
    for name in REQUIRED_FIELDS:
        claim = getattr(output, name)
        result = results.get(name)
        value = values[name]
        fields_report[name] = {
            "value": value.isoformat() if isinstance(value, date) else value,
            "raw_text": claim.source_quote,
            "claimed_value": claim.value,
            "page": claim.page,
            "confidence": claim.confidence,
            "evidence": evidence_status[name],
            "issues": pre_issues[name] + (result.issues if result else []),
            "warnings": result.warnings if result else [],
        }

    return ExtractionOutcome(
        values=values,
        provider_credentials=credentials if values["provider_name"] is not None else None,
        status=status_from_report(values, fields_report),
        report={"fields": fields_report, "document_warnings": document_warnings},
    )


def extract_order(pdf_bytes: bytes, reader: PdfReader) -> ExtractionOutcome:
    """Raises llm.ExtractionUnavailable / llm.ExtractionMalformed; never returns guessed fields."""
    output = llm.extract_fields(pdf_bytes)

    def verifier(page: int, quote: str) -> str | None:
        # Only the single page and the quote are sent; see llm.transcribe_quote.
        return llm.transcribe_quote(single_page_pdf(reader, page), quote)

    return check_claims(output, page_texts(reader), verifier=verifier)
