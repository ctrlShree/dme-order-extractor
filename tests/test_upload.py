import hashlib
from pathlib import Path

import pytest

from app.extraction import llm
from app.extraction.llm import (
    ClaimedConflict,
    ClaimedField,
    ExtractionMalformed,
    ExtractionUnavailable,
    ModelOutput,
)
from tests.conftest import register_and_login
from tests.pdf_helpers import blank_pdf, text_pdf

FIXTURE = Path(__file__).parent / "fixtures" / "DME_Patient_Demo_Document_CPAP_fax.pdf"

# A digital (text-layer) order whose text contains every quote in good_output().
ORDER_LINES = [
    "Standard Written Order",
    "Patient: Ada Lovelace",
    "DOB: 12/10/1955",
    "Prescriber: Grace Hopper MD",
    "NPI: 1234567893",
]


def text_order(extra_pages: int = 0) -> bytes:
    return text_pdf([ORDER_LINES] + [["Clinical Summary", "Visit Date: 02/24/24"]] * extra_pages)


def claim(value, quote=None, page=1, reason=None):
    return ClaimedField(value=value, source_quote=quote if quote is not None else value, page=page, reason_if_null=reason)


def good_output(**overrides) -> ModelOutput:
    fields = {
        "patient_first_name": claim("Ada", "Ada Lovelace"),
        "patient_last_name": claim("Lovelace", "Ada Lovelace"),
        "patient_dob": claim("12/10/1955", "DOB: 12/10/1955"),
        "provider_name": claim("Grace Hopper MD", "Prescriber: Grace Hopper MD"),
        "provider_npi": claim("1234567893", "NPI: 1234567893"),
    }
    fields.update(overrides)
    return ModelOutput(**fields)


@pytest.fixture
def fake_model(monkeypatch):
    """Replace the model call. Set `.output` to a ModelOutput or `.error` to an exception."""

    class Fake:
        output: ModelOutput | None = None
        error: Exception | None = None
        calls = 0

        def __call__(self, pdf_bytes):
            self.calls += 1
            if self.error:
                raise self.error
            return self.output

    fake = Fake()
    monkeypatch.setattr(llm, "extract_fields", fake)
    return fake


def upload(client, headers, data: bytes, filename="order.pdf", content_type="application/pdf"):
    return client.post("/orders/upload", headers=headers, files={"file": (filename, data, content_type)})


# ---------------- File validation ----------------

def test_upload_requires_token(client):
    assert upload(client, {}, blank_pdf()).status_code == 401


def test_non_pdf_is_415_even_with_pdf_content_type(client, auth_headers, fake_model):
    r = upload(client, auth_headers, b"GIF89a not a pdf", content_type="application/pdf")
    assert r.status_code == 415
    assert fake_model.calls == 0


def test_empty_file_is_400(client, auth_headers, fake_model):
    assert upload(client, auth_headers, b"").status_code == 400


def test_damaged_pdf_is_422(client, auth_headers, fake_model):
    r = upload(client, auth_headers, b"%PDF-1.7\n garbage without structure")
    assert r.status_code == 422
    assert fake_model.calls == 0


def test_oversized_file_is_413(client, auth_headers, fake_model):
    big = b"%PDF-1.7\n" + b"0" * (20 * 1024 * 1024)
    r = upload(client, auth_headers, big)
    assert r.status_code == 413
    assert fake_model.calls == 0


# ---------------- Model failures never create orders ----------------

@pytest.mark.parametrize(
    "error, code", [(ExtractionUnavailable("rate limited"), 503), (ExtractionMalformed("bad JSON"), 502)]
)
def test_model_failure_returns_error_and_saves_nothing(client, auth_headers, fake_model, error, code):
    fake_model.error = error
    r = upload(client, auth_headers, blank_pdf())
    assert r.status_code == code
    assert client.get("/orders", headers=auth_headers).json()["total"] == 0


def test_missing_api_key_returns_503(client, auth_headers):
    # The real extractor runs here (not faked); conftest blanks GEMINI_API_KEY.
    r = upload(client, auth_headers, text_order())
    assert r.status_code == 503
    assert "GEMINI_API_KEY is not set" in r.json()["detail"]
    assert client.get("/orders", headers=auth_headers).json()["total"] == 0


# ---------------- Successful extraction (digital PDF, text layer) ----------------

def test_verified_extraction_creates_complete_order(client, auth_headers, fake_model):
    fake_model.output = good_output()
    data = text_order(extra_pages=1)
    r = upload(client, auth_headers, data, filename="C:\\scans\\order 1.pdf")
    assert r.status_code == 201
    o = r.json()
    assert o["status"] == "complete"
    assert o["patient_dob"] == "1955-12-10"
    assert o["provider_name"] == "Grace Hopper" and o["provider_credentials"] == "MD"
    assert o["source_filename"] == "order 1.pdf"
    assert o["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert o["extraction"]["page_count"] == 2
    assert o["extraction"]["fields"]["provider_npi"] == {
        "value": "1234567893",
        "raw_text": "NPI: 1234567893",
        "claimed_value": "1234567893",
        "page": 1,
        "confidence": None,
        "evidence": "verified",
        "issues": [],
        "warnings": [],
    }
    bob = register_and_login(client, "bob")
    assert client.get(f"/orders/{o['id']}", headers=bob).status_code == 404


def test_invalid_npi_is_stored_null_with_raw_value_kept(client, auth_headers, fake_model):
    fake_model.output = good_output(provider_npi=claim("9182734556", "Prescriber NPI: 9182734556"))
    o = upload(client, auth_headers, text_pdf([ORDER_LINES + ["Prescriber NPI: 9182734556"]])).json()
    assert o["provider_npi"] is None
    assert o["status"] == "needs_review"
    f = o["extraction"]["fields"]["provider_npi"]
    assert f["claimed_value"] == "9182734556" and f["value"] is None
    assert "Luhn" in f["issues"][0]


def test_missing_field_is_null_with_model_reason(client, auth_headers, fake_model):
    fake_model.output = good_output(
        patient_dob=ClaimedField(value=None, source_quote=None, page=None, reason_if_null="DOB field is blank")
    )
    o = upload(client, auth_headers, text_order()).json()
    assert o["patient_dob"] is None and o["status"] == "needs_review"
    assert "DOB field is blank" in o["extraction"]["fields"]["patient_dob"]["issues"][0]


# ---------------- No fabrication: every value must trace to the document ----------------

@pytest.mark.parametrize("quote, page", [(None, 1), ("", 1), ("   ", 1), ("Ada Lovelace", None)])
def test_value_without_evidence_is_discarded(client, auth_headers, fake_model, quote, page):
    fake_model.output = good_output(patient_first_name=ClaimedField(value="Ada", source_quote=quote, page=page))
    o = upload(client, auth_headers, text_order()).json()
    assert o["patient_first_name"] is None
    assert o["status"] == "needs_review"
    assert "without a source quote" in o["extraction"]["fields"]["patient_first_name"]["issues"][0]


def test_value_not_in_its_own_quote_is_discarded(client, auth_headers, fake_model):
    fake_model.output = good_output(patient_first_name=claim("Maria", "Patient: Ada Lovelace"))
    o = upload(client, auth_headers, text_order()).json()
    assert o["patient_first_name"] is None
    assert "does not appear in the model's own source quote" in o["extraction"]["fields"]["patient_first_name"]["issues"][0]


def test_npi_digits_not_in_quote_are_discarded(client, auth_headers, fake_model):
    fake_model.output = good_output(provider_npi=claim("1245319599", "NPI: 1234567893"))
    o = upload(client, auth_headers, text_order()).json()
    assert o["provider_npi"] is None  # Luhn-valid, but not what the quote says


def test_page_out_of_range_is_discarded(client, auth_headers, fake_model):
    fake_model.output = good_output(patient_dob=claim("12/10/1955", "DOB: 12/10/1955", page=9))
    o = upload(client, auth_headers, text_order()).json()
    assert o["patient_dob"] is None
    assert "page 9, but the PDF has 1 pages" in o["extraction"]["fields"]["patient_dob"]["issues"][0]


def test_quote_missing_from_page_text_is_discarded(client, auth_headers, fake_model):
    # The model "quotes" text that isn't on the page: a fabricated quote.
    fake_model.output = good_output(patient_last_name=claim("Byron", "Patient: Ada Byron"))
    o = upload(client, auth_headers, text_order()).json()
    assert o["patient_last_name"] is None
    assert "not found in the text of page 1" in o["extraction"]["fields"]["patient_last_name"]["issues"][0]


def test_quote_on_wrong_page_is_discarded(client, auth_headers, fake_model):
    fake_model.output = good_output(provider_npi=claim("1234567893", "NPI: 1234567893", page=2))
    o = upload(client, auth_headers, text_order(extra_pages=1)).json()
    assert o["provider_npi"] is None


def test_conflicting_pages_null_the_field_instead_of_choosing(client, auth_headers, fake_model):
    fake_model.output = good_output(
        conflicts=[ClaimedConflict(field="patient_dob", values=["12/10/1955", "12/01/1955"], pages=[1, 2])]
    )
    o = upload(client, auth_headers, text_order(extra_pages=1)).json()
    assert o["patient_dob"] is None and o["status"] == "needs_review"
    assert "Pages disagree" in o["extraction"]["fields"]["patient_dob"]["issues"][-1]


def test_visit_date_conflict_is_a_document_warning(client, auth_headers, fake_model):
    fake_model.output = good_output(
        conflicts=[ClaimedConflict(field="visit_date", values=["02/24/24", "02/12/24"], pages=[2, 2])]
    )
    o = upload(client, auth_headers, text_order(extra_pages=1)).json()
    assert o["status"] == "complete"
    assert "Visit date differs" in o["extraction"]["document_warnings"][0]


# ---------------- Scanned pages: blind transcription check ----------------

@pytest.fixture
def fake_checker(monkeypatch):
    """Replace llm.transcribe_quote. By default it transcribes the line as printed (= the quote).
    Set `.answer` to a function quote -> transcription, or `.error` to an exception."""

    class Checker:
        answer = staticmethod(lambda quote: f"  {quote}  ")
        error: Exception | None = None

        def __init__(self):
            self.calls = []

        def __call__(self, *args, **kwargs):
            self.calls.append((args, kwargs))
            if self.error:
                raise self.error
            return self.answer(args[1])

    checker = Checker()
    monkeypatch.setattr(llm, "transcribe_quote", checker)
    return checker


def test_scanned_values_confirmed_by_checker_are_verified(client, auth_headers, fake_model, fake_checker):
    fake_model.output = good_output()
    o = upload(client, auth_headers, blank_pdf()).json()
    assert o["status"] == "complete"
    for name, f in o["extraction"]["fields"].items():
        assert f["evidence"] == "verified", name
        assert f["issues"] == []


def test_checker_receives_only_the_cited_page_and_the_quote(client, auth_headers, fake_model, fake_checker):
    """The check must not see the extracted value, the field name or the rest of the model's answer."""
    import io

    from pypdf import PdfReader, PdfWriter

    # Three blank pages of different widths, so we can tell which page was sent.
    writer = PdfWriter()
    for width in (300, 400, 500):
        writer.add_blank_page(width=width, height=792)
    buf = io.BytesIO()
    writer.write(buf)

    fake_model.output = good_output(provider_npi=claim("1234567893", "NPI: 1234567893", page=3))
    upload(client, auth_headers, buf.getvalue())

    for args, kwargs in fake_checker.calls:
        assert kwargs == {} and len(args) == 2  # exactly (page_pdf, quote)
        page_pdf, quote = args
        pages = PdfReader(io.BytesIO(page_pdf)).pages
        assert len(pages) == 1  # one page, never the whole document
        if quote == "NPI: 1234567893":
            assert float(pages[0].mediabox.width) == 500  # page 3, as cited
    quotes = [args[1] for args, _ in fake_checker.calls]
    assert "NPI: 1234567893" in quotes


def test_real_transcribe_quote_takes_only_page_and_quote():
    import inspect

    from app.extraction.llm import transcribe_quote

    assert list(inspect.signature(transcribe_quote).parameters) == ["page_pdf", "quote"]


def test_identical_quotes_are_checked_once(client, auth_headers, fake_model, fake_checker):
    fake_model.output = good_output()  # first and last name share the quote "Ada Lovelace"
    upload(client, auth_headers, blank_pdf())
    quotes = [args[1] for args, _ in fake_checker.calls]
    assert quotes.count("Ada Lovelace") == 1
    assert len(quotes) == 4


def test_invalid_values_and_text_layer_pages_are_not_sent_to_checker(client, auth_headers, fake_model, fake_checker):
    fake_model.output = good_output(provider_npi=claim("9182734556", "NPI: 9182734556"))
    upload(client, auth_headers, blank_pdf())
    assert "NPI: 9182734556" not in [args[1] for args, _ in fake_checker.calls]  # null anyway (Luhn)

    fake_checker.calls.clear()
    fake_model.output = good_output()
    upload(client, auth_headers, text_order())
    assert fake_checker.calls == []  # text layer already verified deterministically


@pytest.mark.parametrize(
    "answer, reason",
    [
        (lambda q: q.replace("Lovelace", "Lovelase"), "does not match"),  # page shows different text
        (lambda q: None, "found no such text"),  # nothing like it on the page
        (lambda q: "", "found no such text"),
        (lambda q: q.split()[0], "does not match"),  # only part of the quote
    ],
)
def test_checker_mismatch_nulls_the_value(client, auth_headers, fake_model, fake_checker, answer, reason):
    fake_checker.answer = staticmethod(answer)
    fake_model.output = good_output()
    o = upload(client, auth_headers, blank_pdf()).json()
    f = o["extraction"]["fields"]["patient_last_name"]
    assert o["patient_last_name"] is None
    assert f["evidence"] == "none"
    assert any("Verification failed" in i and reason in i for i in f["issues"])
    assert o["status"] == "needs_review"


@pytest.mark.parametrize(
    "error, reason",
    [
        (ExtractionUnavailable("Gemini rate limit or quota exceeded (429); try again later"), "429"),
        (ExtractionUnavailable("Gemini did not answer within 60s"), "did not answer"),
        (ExtractionMalformed("response did not match the schema at: transcription"), "schema"),
        (RuntimeError("Ada Lovelace"), "unexpected RuntimeError"),
    ],
)
def test_checker_failure_nulls_every_value_but_upload_succeeds(
    client, auth_headers, fake_model, fake_checker, error, reason
):
    fake_checker.error = error
    fake_model.output = good_output()
    r = upload(client, auth_headers, blank_pdf())
    assert r.status_code == 201  # the extraction itself succeeded
    o = r.json()
    assert o["status"] == "needs_review"
    for name, f in o["extraction"]["fields"].items():
        assert o[name] is None, name  # a failed check never lets a value through
        assert any("Verification failed" in i and reason in i for i in f["issues"])
        if isinstance(error, RuntimeError):
            assert not any("Ada Lovelace" in i for i in f["issues"])  # exception text may be PHI


def test_human_can_fill_fields_after_failed_check(client, auth_headers, fake_model, fake_checker):
    fake_checker.error = ExtractionUnavailable("429")
    fake_model.output = good_output()
    o = upload(client, auth_headers, blank_pdf()).json()

    r = client.patch(f"/orders/{o['id']}", json={"patient_first_name": "Ada"}, headers=auth_headers)
    assert r.json()["status"] == "needs_review"  # other fields still empty

    confirm = {
        "patient_last_name": "Lovelace",
        "patient_dob": "12/10/1955",
        "provider_name": "Grace Hopper MD",
        "provider_npi": "1234567893",
    }
    r = client.patch(f"/orders/{o['id']}", json=confirm, headers=auth_headers)
    assert r.json()["status"] == "complete"
    assert r.json()["extraction"]["fields"]["provider_npi"]["resolved_by_user"] is True


# ---------------- Document date ----------------

def test_document_date_sets_age_reference(client, auth_headers, fake_model):
    fake_model.output = good_output(
        patient_dob=claim("12/05/1900", "DOB: 12/05/1900"),
        document_date=claim("02/24/24", "Visit Date: 02/24/24", page=2),
    )
    pdf = text_pdf([["Patient: Ada Lovelace", "DOB: 12/05/1900", "Prescriber: Grace Hopper MD", "NPI: 1234567893"],
                    ["Visit Date: 02/24/24"]])
    o = upload(client, auth_headers, pdf).json()
    assert o["status"] == "complete"  # an age warning doesn't block
    assert "123 on 02/24/2024" in o["extraction"]["fields"]["patient_dob"]["warnings"][0]


def test_unreal_document_date_is_ignored_with_warning(client, auth_headers, fake_model):
    fake_model.output = good_output(document_date=claim("2/30/24", "2/30/24"))
    o = upload(client, auth_headers, text_pdf([ORDER_LINES + ["2/30/24"]])).json()
    assert "could not be confirmed" in o["extraction"]["document_warnings"][0]


def test_sample_fixture_passes_file_checks(client, auth_headers, fake_model, fake_checker):
    fake_model.output = good_output()
    r = upload(client, auth_headers, FIXTURE.read_bytes(), filename=FIXTURE.name)
    assert r.status_code == 201
    assert r.json()["extraction"]["page_count"] == 4


def test_without_checker_scanned_values_stay_unverified_and_block_complete():
    """check_claims without a verifier (the step-7 behaviour) must still never mark a scan complete."""
    from app.extraction.pipeline import check_claims

    outcome = check_claims(good_output(), texts=[""])
    assert outcome.status == "needs_review"
    assert outcome.report["fields"]["patient_first_name"]["evidence"] == "unverified"


# ---------------- One retry after a rate limit (429) ----------------

@pytest.fixture
def scripted_checker(monkeypatch):
    """A checker that answers each quote from a script: an exception to raise, or 'echo'."""
    from app.extraction import pipeline

    monkeypatch.setattr(pipeline, "RATE_LIMIT_RETRY_DELAY_S", 0)
    calls: dict[str, int] = {}
    script: list = []

    def checker(page_pdf, quote):
        n = calls.get(quote, 0)
        calls[quote] = n + 1
        step = script[min(n, len(script) - 1)]
        if isinstance(step, Exception):
            raise step
        return quote

    monkeypatch.setattr(llm, "transcribe_quote", checker)
    return script, calls


def test_429_then_success_is_retried_once_and_verified(client, auth_headers, fake_model, scripted_checker):
    script, calls = scripted_checker
    script[:] = [llm.RateLimited("Gemini rate limit or quota exceeded (429)"), "echo"]
    fake_model.output = good_output()
    o = upload(client, auth_headers, blank_pdf()).json()
    assert o["status"] == "complete"
    assert all(f["evidence"] == "verified" for f in o["extraction"]["fields"].values())
    assert set(calls.values()) == {2}  # each quote: one 429, one retry


def test_429_twice_keeps_value_null(client, auth_headers, fake_model, scripted_checker):
    script, calls = scripted_checker
    script[:] = [llm.RateLimited("Gemini rate limit or quota exceeded (429)")]
    fake_model.output = good_output()
    o = upload(client, auth_headers, blank_pdf()).json()
    assert o["status"] == "needs_review"
    for name, f in o["extraction"]["fields"].items():
        assert o[name] is None
        assert any("Verification failed" in i and "429" in i for i in f["issues"])
    assert set(calls.values()) == {2}  # retried once, never more


def test_other_errors_are_not_retried(client, auth_headers, fake_model, scripted_checker):
    script, calls = scripted_checker
    script[:] = [ExtractionUnavailable("Gemini did not answer within 60s")]
    fake_model.output = good_output()
    upload(client, auth_headers, blank_pdf())
    assert set(calls.values()) == {1}
