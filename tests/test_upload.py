import hashlib
import io
from pathlib import Path

import pytest
from pypdf import PdfWriter

from app.extraction import llm
from app.extraction.llm import ClaimedField, ExtractionMalformed, ExtractionUnavailable, ModelOutput
from tests.conftest import register_and_login

FIXTURE = Path(__file__).parent / "fixtures" / "DME_Patient_Demo_Document_CPAP_fax.pdf"


def blank_pdf(pages: int = 1) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def claim(value, quote=None, page=1, reason=None):
    return ClaimedField(value=value, source_quote=quote if quote is not None else value, page=page, reason_if_null=reason)


def good_output(**overrides) -> ModelOutput:
    fields = {
        "patient_first_name": claim("Ada", "Ada Lovelace"),
        "patient_last_name": claim("Lovelace", "Ada Lovelace"),
        "patient_dob": claim("12/10/1955"),
        "provider_name": claim("Jane Doe MD"),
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


def test_stub_extractor_returns_503(client, auth_headers):
    r = upload(client, auth_headers, blank_pdf())
    assert r.status_code == 503
    assert "Extraction unavailable" in r.json()["detail"]


# ---------------- Successful extraction ----------------

def test_valid_extraction_creates_complete_order(client, auth_headers, fake_model):
    fake_model.output = good_output()
    data = blank_pdf(2)
    r = upload(client, auth_headers, data, filename="C:\\scans\\order 1.pdf")
    assert r.status_code == 201
    o = r.json()
    assert o["status"] == "complete"
    assert o["patient_dob"] == "1955-12-10"
    assert o["provider_name"] == "Jane Doe" and o["provider_credentials"] == "MD"
    assert o["source_filename"] == "order 1.pdf"
    assert o["source_sha256"] == hashlib.sha256(data).hexdigest()
    assert o["extraction"]["page_count"] == 2
    npi = o["extraction"]["fields"]["provider_npi"]
    assert npi == {
        "value": "1234567893",
        "raw_text": "NPI: 1234567893",
        "claimed_value": "1234567893",
        "page": 1,
        "confidence": None,
        "issues": [],
        "warnings": [],
    }
    # The uploaded order belongs to the uploader only.
    bob = register_and_login(client, "bob")
    assert client.get(f"/orders/{o['id']}", headers=bob).status_code == 404


def test_invalid_npi_is_stored_null_with_raw_value_kept(client, auth_headers, fake_model):
    fake_model.output = good_output(provider_npi=claim("9182734556", "Prescriber NPI: 9182734556"))
    o = upload(client, auth_headers, blank_pdf()).json()
    assert o["provider_npi"] is None
    assert o["status"] == "needs_review"
    f = o["extraction"]["fields"]["provider_npi"]
    assert f["claimed_value"] == "9182734556" and f["value"] is None
    assert "Luhn" in f["issues"][0]


def test_missing_field_is_null_with_model_reason(client, auth_headers, fake_model):
    fake_model.output = good_output(patient_dob=ClaimedField(value=None, source_quote=None, page=None,
                                                             reason_if_null="DOB field is blank"))
    o = upload(client, auth_headers, blank_pdf()).json()
    assert o["patient_dob"] is None and o["status"] == "needs_review"
    assert "DOB field is blank" in o["extraction"]["fields"]["patient_dob"]["issues"][0]


@pytest.mark.parametrize("quote, page", [(None, 1), ("", 1), ("   ", 1), ("Ada Lovelace", None)])
def test_value_without_evidence_is_discarded(client, auth_headers, fake_model, quote, page):
    no_evidence = ClaimedField(value="Ada", source_quote=quote, page=page)
    fake_model.output = good_output(patient_first_name=no_evidence)
    o = upload(client, auth_headers, blank_pdf()).json()
    assert o["patient_first_name"] is None
    assert o["status"] == "needs_review"
    assert "without a source quote" in o["extraction"]["fields"]["patient_first_name"]["issues"][0]


def test_document_date_sets_age_reference(client, auth_headers, fake_model):
    fake_model.output = good_output(
        patient_dob=claim("12/05/1900"), document_date=claim("02/24/24", "Visit Date: 02/24/24", page=2)
    )
    o = upload(client, auth_headers, blank_pdf(2)).json()
    assert o["status"] == "complete"  # an age warning doesn't block
    assert "123 on 02/24/2024" in o["extraction"]["fields"]["patient_dob"]["warnings"][0]


def test_unreal_document_date_is_ignored_with_warning(client, auth_headers, fake_model):
    fake_model.output = good_output(document_date=claim("2/30/24"))
    o = upload(client, auth_headers, blank_pdf()).json()
    assert "could not be read" in o["extraction"]["document_warnings"][0]


def test_sample_fixture_passes_file_checks(client, auth_headers, fake_model):
    fake_model.output = good_output()
    r = upload(client, auth_headers, FIXTURE.read_bytes(), filename=FIXTURE.name)
    assert r.status_code == 201
    assert r.json()["extraction"]["page_count"] == 4
