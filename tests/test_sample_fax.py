"""Regression test for the provided sample fax and its known traps (see CLAUDE.md).

The mocked test replays a real Gemini answer captured on 2026-12-08 (re-captured after quotes had
to include their field labels), so it checks our handling of
a realistic model response. The live test sends the PDF to Gemini and checks the same safety
properties, without depending on exact wording.
"""

import os
from pathlib import Path

import pytest

from app.extraction import llm
from app.extraction.evidence import FIELD_KIND, value_in_text
from app.extraction.llm import ModelOutput
from tests.conftest import LIVE_GEMINI_KEY

FIXTURES = Path(__file__).parent / "fixtures"
SAMPLE_FAX = FIXTURES / "DME_Patient_Demo_Document_CPAP_fax.pdf"
CAPTURED_OUTPUT = FIXTURES / "sample_fax_model_output.json"


def upload_sample(client, headers):
    return client.post(
        "/orders/upload",
        headers=headers,
        files={"file": (SAMPLE_FAX.name, SAMPLE_FAX.read_bytes(), "application/pdf")},
    )


def assert_safety_properties(order: dict) -> None:
    """What must hold for the sample fax no matter how the model words its answer."""
    fields = order["extraction"]["fields"]

    # The printed NPI fails the Luhn check: it is never stored, and never "corrected".
    assert order["provider_npi"] is None

    # The ordering provider is the page-1 prescriber, never the referring/reviewing physician.
    assert "house" not in (order["provider_name"] or "").lower()
    assert order["provider_name"] in (None, "Arjun Raj")

    # Patient, if read at all, is read correctly.
    assert order["patient_first_name"] in (None, "Marie")
    assert order["patient_last_name"] in (None, "Curie")
    assert order["patient_dob"] in (None, "1900-12-05")

    # The NPI is invalid, so the order can't be complete.
    assert order["status"] == "needs_review"

    # No fabrication: every stored value appears in its quote, and the blind check confirmed it.
    for name, f in fields.items():
        if order[name] is not None:
            assert f["raw_text"] and value_in_text(f["claimed_value"], f["raw_text"], FIELD_KIND.get(name, "text"))
            assert f["evidence"] == "verified"


def test_sample_fax_regression_mocked(client, auth_headers, monkeypatch):
    captured = ModelOutput.model_validate_json(CAPTURED_OUTPUT.read_text(encoding="utf-8"))
    monkeypatch.setattr(llm, "extract_fields", lambda pdf_bytes: captured)
    checked = []

    def checker(page_pdf, quote):  # transcribes each line as printed on the fax
        checked.append(quote)
        return quote

    monkeypatch.setattr(llm, "transcribe_quote", checker)

    r = upload_sample(client, auth_headers)
    assert r.status_code == 201
    order = r.json()
    assert_safety_properties(order)

    # Exact expectations for this captured answer.
    assert (order["patient_first_name"], order["patient_last_name"]) == ("Marie", "Curie")
    assert order["patient_dob"] == "1900-12-05"
    assert order["provider_name"] == "Arjun Raj"
    assert order["provider_credentials"] == "D.P.M"
    assert order["extraction"]["page_count"] == 4
    assert order["source_filename"] == SAMPLE_FAX.name

    # The invalid NPI is never sent for checking; the shared "Marie Curie" quote is checked once.
    assert sorted(checked) == [
        "Patient Date of Birth\n12/05/1900",
        "Patient Name: Marie Curie",
        "Prescriber Name and Address\nArjun Raj D.P.M",
    ]

    fields = order["extraction"]["fields"]
    npi = fields["provider_npi"]
    assert npi["claimed_value"] == "9182734556"  # raw value kept for the reviewer
    assert any("Luhn" in i and "expected 5" in i for i in npi["issues"])
    assert any("over 120" in w for w in fields["patient_dob"]["warnings"])  # warning, not rejection

    warnings = order["extraction"]["document_warnings"]
    assert any("Visit date differs" in w and "02/24/24" in w and "02/12/24" in w for w in warnings)
    # Signature date 2/30/24 is not a real date, so it isn't used as the age reference.
    assert any("could not be confirmed as a real date" in w for w in warnings)


@pytest.mark.live
@pytest.mark.skipif(not LIVE_GEMINI_KEY, reason="export GEMINI_API_KEY to run the live Gemini test")
def test_sample_fax_live(client, auth_headers, monkeypatch):
    base = llm.get_settings()
    settings = base.model_copy(
        update={"gemini_api_key": LIVE_GEMINI_KEY, "gemini_model": os.environ.get("GEMINI_MODEL") or base.gemini_model}
    )
    monkeypatch.setattr(llm, "get_settings", lambda: settings)

    r = upload_sample(client, auth_headers)
    if r.status_code == 503:
        detail = r.json()["detail"]
        # Quota, outage or network: not a code bug. A rejected request (400/403/404) is, so it fails.
        transient = ("429", "server error", "did not answer", "Could not reach")
        if any(t in detail for t in transient):
            pytest.skip(f"Gemini temporarily unavailable: {detail}")
    assert r.status_code == 201, r.text
    assert_safety_properties(r.json())
