"""The Gemini wrapper, with the SDK client faked. No network, no key needed."""

import json

import httpx2
import pytest
from google.genai import errors as genai_errors

from app.extraction import llm
from app.extraction.llm import ExtractionMalformed, ExtractionUnavailable, parse_model_output

SECRET_NAME = "Zebulon Quixote"  # stands in for PHI; must never appear in error messages


def _field(value, quote=None, page=1):
    return {"value": value, "source_quote": quote or value, "page": page, "reason_if_null": None, "confidence": 0.9}


VALID_JSON = json.dumps(
    {
        "patient_first_name": _field("Zebulon", SECRET_NAME),
        "patient_last_name": _field("Quixote", SECRET_NAME),
        "patient_dob": _field("01/02/1950"),
        "provider_name": _field("Jane Doe MD"),
        "provider_npi": _field("1234567893"),
        "document_date": None,
        "conflicts": [],
    }
)


class FakeResponse:
    def __init__(self, text):
        self.text = text


class FakeClient:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []
        self.models = self

    def close(self):
        self.closed = True

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return FakeResponse(self.result)


@pytest.fixture
def configured(monkeypatch):
    """Pretend a key and model are configured, and capture the client the wrapper builds."""
    settings = llm.get_settings().model_copy(update={"gemini_api_key": "fake-key", "gemini_model": "some-model"})
    monkeypatch.setattr(llm, "get_settings", lambda: settings)

    def install(result=None, error=None):
        fake = FakeClient(result, error)
        monkeypatch.setattr(llm, "_client", lambda api_key: fake)
        return fake

    return install


def test_missing_key_is_unavailable():
    with pytest.raises(ExtractionUnavailable, match="GEMINI_API_KEY"):
        llm.extract_fields(b"%PDF-")


def test_missing_model_is_unavailable(monkeypatch):
    settings = llm.get_settings().model_copy(update={"gemini_api_key": "k", "gemini_model": ""})
    monkeypatch.setattr(llm, "get_settings", lambda: settings)
    with pytest.raises(ExtractionUnavailable, match="GEMINI_MODEL"):
        llm.extract_fields(b"%PDF-")


def test_request_uses_temperature_zero_and_strict_schema(configured):
    fake = configured(result=VALID_JSON)
    out = llm.extract_fields(b"%PDF-1.7 bytes")
    assert out.provider_npi.value == "1234567893"
    call = fake.calls[0]
    assert call["model"] == "some-model"  # from config, never hardcoded
    assert call["config"].temperature == 0
    assert call["config"].response_mime_type == "application/json"
    schema = call["config"].response_json_schema
    assert schema == llm.ModelOutput.model_json_schema()
    assert schema["additionalProperties"] is False  # no invented fields accepted
    assert call["contents"][0].inline_data.mime_type == "application/pdf"


def _client_error(code, status):
    return genai_errors.ClientError(code, {"error": {"code": code, "message": SECRET_NAME, "status": status}})


@pytest.mark.parametrize(
    "error, fragment",
    [
        (_client_error(429, "RESOURCE_EXHAUSTED"), "429"),
        (_client_error(400, "INVALID_ARGUMENT"), "400"),
        (_client_error(403, "PERMISSION_DENIED"), "403"),
        (genai_errors.ServerError(500, {"error": {"code": 500, "message": SECRET_NAME, "status": "INTERNAL"}}), "500"),
        (httpx2.ReadTimeout("timed out"), "did not answer"),
        (httpx2.ConnectError("no route"), "Could not reach"),
    ],
)
def test_api_failures_become_unavailable_without_leaking_content(configured, error, fragment):
    configured(error=error)
    with pytest.raises(ExtractionUnavailable) as exc_info:
        llm.extract_fields(b"%PDF-")
    assert fragment in str(exc_info.value)
    assert SECRET_NAME not in str(exc_info.value)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "{not json",
        "[]",
        json.dumps({"patient_first_name": _field("Zebulon", SECRET_NAME)}),  # fields missing
        VALID_JSON.replace('"conflicts": []', '"conflicts": [], "invented_field": "x"'),  # extra key
        VALID_JSON.replace('"page": 1', '"page": "one"', 1),  # wrong type
    ],
)
def test_malformed_output_is_rejected_not_repaired(configured, text):
    configured(result=text)
    with pytest.raises(ExtractionMalformed) as exc_info:
        llm.extract_fields(b"%PDF-")
    assert SECRET_NAME not in str(exc_info.value)


def test_parse_accepts_valid_output():
    out = parse_model_output(VALID_JSON)
    assert out.patient_first_name.source_quote == SECRET_NAME
    assert out.conflicts == []


# ---------------- Blind transcription call ----------------

def test_transcribe_sends_only_the_page_and_quote(configured):
    fake = configured(result=json.dumps({"transcription": "Prescriber NPI: 1234567893"}))
    out = llm.transcribe_quote(b"%PDF-one-page", "NPI: 1234567893")
    assert out == "Prescriber NPI: 1234567893"

    contents = fake.calls[0]["contents"]
    assert len(contents) == 2
    assert contents[0].inline_data.data == b"%PDF-one-page"
    prompt = contents[1]
    assert "<<<NPI: 1234567893>>>" in prompt
    assert prompt == llm.TRANSCRIBE_PROMPT.format(quote="NPI: 1234567893")  # nothing else added
    assert fake.calls[0]["config"].temperature == 0
    assert fake.calls[0]["config"].response_json_schema == llm.Transcription.model_json_schema()


def test_transcribe_null_means_not_found(configured):
    configured(result=json.dumps({"transcription": None}))
    assert llm.transcribe_quote(b"%PDF-", "x") is None


@pytest.mark.parametrize(
    "text", ["", "{bad", json.dumps({"transcription": "x", "present": True}), json.dumps({"verdict": "yes"})]
)
def test_transcribe_rejects_malformed_or_verdict_output(configured, text):
    configured(result=text)
    with pytest.raises(ExtractionMalformed):
        llm.transcribe_quote(b"%PDF-", "x")


def test_transcribe_rate_limit_is_unavailable(configured):
    configured(error=_client_error(429, "RESOURCE_EXHAUSTED"))
    with pytest.raises(ExtractionUnavailable, match="429"):
        llm.transcribe_quote(b"%PDF-", "x")
