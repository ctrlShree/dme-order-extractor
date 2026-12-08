"""Checks on the uploaded file itself, before anything is sent to the model."""

import io

from pypdf import PdfReader
from pypdf.errors import PyPdfError

PDF_MAGIC = b"%PDF-"


class InvalidPdf(Exception):
    """A PDF we can't use (damaged, encrypted, empty) -> 422."""


class NotAPdf(InvalidPdf):
    """Not a PDF at all -> 415."""


def open_pdf(data: bytes) -> PdfReader:
    """Confirm the bytes are a readable, unencrypted PDF with at least one page."""
    if not data.startswith(PDF_MAGIC):
        raise NotAPdf("File is not a PDF (missing %PDF header)")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise InvalidPdf("Encrypted PDFs are not supported")
        if len(reader.pages) == 0:
            raise InvalidPdf("PDF has no pages")
    except (PyPdfError, ValueError, KeyError, OSError) as exc:
        raise InvalidPdf("PDF is damaged or unreadable") from exc
    return reader
