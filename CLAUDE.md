# CLAUDE.md

Guidance for AI agents working in this repository. Read this fully before making changes.

## Project

A small **order-intake REST API** for a durable medical equipment (DME) supplier. Doctors' offices fax
orders as scanned PDFs; this service extracts key fields, validates them, and stores them as `Order`
records. A wrong value means a denied claim or a delayed patient, so **correctness beats coverage**:
a field we leave empty and flag is better than a field we fill in wrongly.

This is a timeboxed (2-hour) take-home for GenHealth. Reviewers will:
- run it locally by following `README.md` only,
- upload PDFs we have never seen (scanned faxes, messy multi-page documents),
- read the git history and the exported agent sessions.

## Hard requirements (do not break these)

1. API is written in **Python**. Any frontend must be JS/TS (a frontend is optional; skip it unless asked).
2. **CRUD on `Order`**, persisted to a database.
3. **PDF upload endpoint** that extracts:
   - patient first name, last name, date of birth
   - ordering provider name and NPI
4. **Validate before saving; never guess** a missing or unreadable field.
5. **Authentication required**; each user can only see and modify their own orders.
6. **Runs locally via the README.** If a fresh clone doesn't work by following it, the submission fails.

## Stack

- FastAPI + Uvicorn
- SQLAlchemy 2.x + SQLite (file DB, zero setup). Keep the DB URL in config so Postgres is a one-line swap.
- Pydantic v2 for request/response schemas and settings (`pydantic-settings`, `.env`)
- Auth: username/password registration + login returning a JWT (bearer). Passwords hashed (bcrypt/argon2).
- PDF text: `pypdf` or `pdfplumber` for the text layer
- Extraction: Google Gemini API via the official `google-genai` SDK, with the PDF sent directly as a file
  part, which handles scanned pages without a separate OCR step. Use JSON output with a response schema.
  Free-tier key from Google AI Studio (aistudio.google.com). Config in `.env`:
  `GEMINI_API_KEY` and `GEMINI_MODEL`. Never hardcode the model name; models and free quotas change often.
- Free-tier data caveat: Google may use free-tier prompts to improve its products. That's acceptable for
  the fake sample data here, but the README must state that a real deployment needs a paid tier
  or a covered agreement before any real patient data (PHI) is sent.
- Tests: `pytest` + FastAPI `TestClient`
- Dependency management: `requirements.txt` (or `uv`), pinned versions

Do not add infrastructure that makes local setup harder (no Docker-only setup, no required external DB,
no message queues). Docker is fine as an *optional* extra.

## Suggested layout

```
app/
  main.py            # FastAPI app, router wiring
  config.py          # settings from env
  db.py              # engine, session, Base
  models.py          # SQLAlchemy models: User, Order
  schemas.py         # Pydantic models
  auth.py            # hashing, JWT, get_current_user dependency
  routers/
    auth.py          # POST /auth/register, POST /auth/token
    orders.py        # CRUD + POST /orders/upload
  extraction/
    pdf_text.py      # text-layer extraction, page splitting, blank-page detection
    llm.py           # Gemini call, prompt, structured JSON parsing
    validate.py      # field validators (NPI, DOB, names)
tests/
  fixtures/          # sample PDFs (including the provided CPAP fax demo)
README.md
CLAUDE.md
```

## Data model

`Order` (owned by a `User` via `owner_id`, enforced on every query):
- `id`, `owner_id`, `created_at`, `updated_at`
- `patient_first_name`, `patient_last_name`, `patient_dob` (date), `provider_name`, `provider_npi`
  — all **nullable**; null means "not found or failed validation", never a placeholder
- `status`: `needs_review` | `complete` (complete only when all five fields are present and valid)
- `extraction`: JSON with per-field `{value, raw_text, page, confidence, issues[]}` plus a list of
  document-level warnings
- `source_filename`, `source_sha256`

Manual CRUD edits re-run the same validators as extraction.

## Extraction rules

The prompt and post-processing must enforce these:

- **Return null, not a guess.** If a field is absent, illegible, or ambiguous, return `null` with a reason.
  Never infer a DOB from an age, never complete a partial NPI, never pick a name "most likely" meant.
- **Require evidence.** For each field, the model returns the exact source text and page number. If a
  text layer exists, check that the quoted text actually appears on that page; if not, downgrade the field
  to `needs_review`.
- **Ordering provider = the prescriber who signed the order**, not a referring physician, the clinician on
  a clinical summary, the supplier, or the fax sender. Prefer the field labeled Prescriber / Ordering
  Physician on the order page itself.
- **Multi-page documents:** search all pages, but when pages disagree, record the conflict as an issue
  instead of silently choosing one.
- Ignore fax headers, footers, logos, and blank pages.
- Use temperature 0 and a strict JSON schema; reject and report malformed model output rather than
  trying to repair it creatively.

## Validation rules

- **NPI:** exactly 10 digits after stripping spaces/dashes, and passes the CMS Luhn check (prefix `80840`
  to the first 9 digits, Luhn-compute the check digit, compare with digit 10). On failure, store
  `provider_npi = null`, keep the raw value in `extraction`, and add an issue. Do **not** "correct" it.
- **DOB:** must parse as a real calendar date (reject things like `2/30/24`), must not be in the future.
  Interpret as US `MM/DD/YYYY`. A two-digit year is ambiguous: flag it. Age over 120 is a *warning*, not
  a rejection.
- **Names:** non-empty, letters plus spaces/hyphens/apostrophes/periods. Split patient name into first and
  last only when unambiguous. Strip credentials (MD, DO, DPM, NP, "D.P.M") from the provider name and keep
  them in a separate `provider_credentials` field if useful.
- Validation failures make the order `needs_review`; they don't fail the upload. The upload response
  always shows exactly which fields failed and why.

## Known traps in the sample PDF (`DME_Patient_Demo_Document_CPAP_fax.pdf`)

Use this as a regression test. Expected behavior:
- Patient: Marie Curie, DOB `12/05/1900` (valid date). The fax prints "AGE: 124", but her computed age on
  the 02/24/24 visit is 123. Measure age from the DOB as of the document date, never read it off the page;
  over 120 → warning only.
- Prescriber on page 1 is **Arjun Raj, D.P.M.** Page 2/3 mention **Gregory House MD** as referring
  physician and reviewer: he is *not* the ordering provider.
- Prescriber NPI printed as `9182734556`, which **fails the Luhn check** (expected check digit is 5).
  The correct result is: NPI flagged invalid, not silently accepted, not "fixed".
- Signature date `2/30/24` is not a real date. Not a required field, but if captured, flag it.
- Visit date differs between body (02/24/24) and footer (02/12/24): a document-level warning.
- Page 4 is blank.
- Filename says "CPAP" but the order is for foot orthotics (L3020). Don't trust filenames.

## API conventions

- All `/orders*` routes require a bearer token. Filter every query by `owner_id`; return **404** (not 403)
  for another user's order so IDs don't leak.
- `POST /orders/upload` (multipart) → creates an order from the PDF, returns order + extraction report.
- Reject non-PDFs and oversized files (e.g. > 20 MB) with clear 4xx errors. Check the `%PDF` magic bytes,
  not only the content type.
- Standard CRUD: `POST /orders`, `GET /orders` (paginated), `GET /orders/{id}`, `PATCH /orders/{id}`,
  `DELETE /orders/{id}`.
- `GET /health` for a basic liveness check.
- Never log PHI (names, DOBs, NPIs, PDF contents). Log order IDs and field *status* only.
- Handle Gemini failures explicitly: a missing key, rate limit (429) or timeout returns a clear error
  (503 with a message), never an order with guessed or empty-but-"complete" fields.

## Working style for agents

- **Never commit without explicit user approval.** At the end of each step, run `pytest`, show the
  diff summary and the proposed commit message, then wait for a yes. Approving one commit doesn't
  approve the next one.
- Keep commits small, one logical change each, with clear messages
  (`feat: add NPI luhn validator`, `test: sample fax regression`). Reviewers read the history.
- Write or update tests with each feature. Run `pytest` before every commit. Validators get unit tests
  with good and bad cases; the sample fax gets an end-to-end test (mock the LLM call in CI-style tests,
  plus one optional live test gated on `GEMINI_API_KEY`).
- **Keep `README.md` runnable at every commit:** prerequisites, setup, `.env.example`, how to start the
  server, curl examples for register → login → upload → list. Re-verify it from a clean venv before
  finishing.
- Prefer simple, readable code over abstractions. This is an MVP; no speculative features.
- Don't commit secrets, `.env`, the SQLite DB file, or uploaded PDFs. Keep `.gitignore` current.
- When unsure about a requirement, choose the safer behavior for patients/claims and note the decision in
  the README under "Design decisions".
- Agent sessions must be exported and included with the submission; don't delete or rewrite history in
  ways that disconnect commits from those sessions.

## Commands

The developer works on **Windows (PowerShell)**; reviewers may use macOS/Linux. Run commands in
the PowerShell form here, but the README must document both.

Windows (PowerShell):
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env     # then set GEMINI_API_KEY, GEMINI_MODEL and JWT_SECRET
uvicorn app.main:app --reload   # http://localhost:8000/docs
pytest -q
```

macOS / Linux:
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then set GEMINI_API_KEY, GEMINI_MODEL and JWT_SECRET
uvicorn app.main:app --reload   # http://localhost:8000/docs
pytest -q
```

Keep code cross-platform: use `pathlib` for paths, no shell-specific scripts as the only way to run
something, and open files with an explicit `encoding="utf-8"`.
