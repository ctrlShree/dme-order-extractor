# DME Order Intake API

A REST API for a durable medical equipment supplier. It takes faxed order PDFs, extracts the
patient and ordering-provider fields, validates them, and stores them as `Order` records.

> Status: work in progress. The app currently exposes only `GET /health`. Auth, orders and PDF
> upload are added in later commits.

## Prerequisites

- Python 3.11+ (developed on 3.13)
- Optional: a free Gemini API key from [Google AI Studio](https://aistudio.google.com). You need it only
  for PDF upload; everything else, including the test suite, runs without one.

## Setup

**Windows (PowerShell)**
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

**macOS / Linux**
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

Then edit `.env`:
- `JWT_SECRET` (required): any long random string. Generate one with
  `python -c "import secrets; print(secrets.token_urlsafe(48))"`.
- `GEMINI_API_KEY` and `GEMINI_MODEL` (optional, for upload). Model names change often, so check AI Studio
  for a current one.

## Run

```bash
uvicorn app.main:app --reload
```

On first start the app creates a SQLite file, `dme_orders.db`, in the project folder. There are no
migrations: if the schema changes, delete that file and restart.

Open http://localhost:8000/docs for interactive API docs, or check liveness:

```bash
curl http://localhost:8000/health
```

## Test

```bash
pytest -q
```

Tests mock the Gemini call and need no API key.

## Data privacy note

The Gemini free tier allows Google to use prompts to improve its products. That's acceptable for the
fake sample data in `tests/fixtures`, but a real deployment must use a paid tier or a covered agreement
before any real patient data (PHI) is sent.
