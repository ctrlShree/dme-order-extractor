"""The model call. Returns the model's *claims* about the document; nothing here is trusted.

The pipeline checks every claim (evidence + validators) before anything is stored.
Step 5 ships a stub; the Gemini implementation replaces `extract_fields` in step 6.
"""

from pydantic import BaseModel, ConfigDict, Field


class ExtractionUnavailable(Exception):
    """The model can't be reached or isn't configured (missing key, rate limit, timeout) -> 503."""


class ExtractionMalformed(Exception):
    """The model answered, but not in the required schema -> 502. Never repaired."""


class ClaimedField(BaseModel):
    """One field as the model claims to have read it."""

    model_config = ConfigDict(extra="forbid")

    value: str | None = Field(description="Exactly as printed, or null if absent, illegible or ambiguous")
    source_quote: str | None = Field(description="Exact text copied from the page that contains the value")
    page: int | None = Field(description="1-based page number the quote is on")
    reason_if_null: str | None = Field(default=None, description="Why value is null")
    confidence: float | None = Field(default=None, ge=0, le=1, description="Model's own estimate; not used to decide")


class ModelOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patient_first_name: ClaimedField
    patient_last_name: ClaimedField
    patient_dob: ClaimedField
    provider_name: ClaimedField
    provider_npi: ClaimedField
    # The order's own date (signature or visit date), used only to measure age for a warning.
    document_date: ClaimedField | None = None


def extract_fields(pdf_bytes: bytes) -> ModelOutput:
    raise ExtractionUnavailable("PDF extraction is not available yet (Gemini integration pending)")
