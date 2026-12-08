# DME Order Intake API

A REST API for a durable medical equipment supplier. It takes faxed order PDFs, extracts the
patient and ordering-provider fields, validates them, and stores them as `Order` records.

> Built as a timeboxed take-home MVP: registration/login, owner-scoped order CRUD, and PDF upload with Gemini extraction and evidence checks.

## Prerequisites

- Python 3.13 (tested). 3.11 or newer should work but was not tested.
- The macOS/Linux commands in this README are written out but were only tested on Windows.
- Optional: a free Gemini API key from [Google AI Studio](https://aistudio.google.com). You need it only
  for PDF upload; everything else, including the test suite, runs without one.

## Setup

**Windows (PowerShell)**
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1   # if blocked: Set-ExecutionPolicy -Scope Process Bypass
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
- `JWT_SECRET` (required): a random string of at least 32 characters. Generate one with
  `python -c "import secrets; print(secrets.token_urlsafe(48))"`. The app refuses to start if it's missing,
  too short, or still the `.env.example` placeholder.
- `GEMINI_API_KEY` and `GEMINI_MODEL` (optional, for upload). The example uses `gemini-3.5-flash`, which
  worked on 2026-12-08. Model names change often: if uploads return 503 saying the model was rejected,
  pick a current "flash" model in AI Studio.

## Run

```bash
uvicorn app.main:app --reload
```

On first start the app creates a SQLite file, `dme_orders.db`, in the project folder. There are no
migrations: if the schema changes, delete that file and restart.

Open http://localhost:8000/docs for interactive API docs (http://localhost:8000/ redirects there), or
check liveness:

```bash
curl http://localhost:8000/health
```

## Register and log in

Every `/orders` route needs a bearer token. Create a user, then exchange the username and password for a
token. The token expires after 60 minutes. In `/docs`, the **Authorize** button does the same thing.

**macOS / Linux (bash)**
```bash
curl -X POST http://localhost:8000/auth/register \
  -H "Content-Type: application/json" \
  -d '{"username": "demo", "password": "demo-password-1"}'

TOKEN=$(curl -s -X POST http://localhost:8000/auth/token \
  -d "username=demo&password=demo-password-1" | python3 -c "import sys, json; print(json.load(sys.stdin)['access_token'])")

curl http://localhost:8000/auth/me -H "Authorization: Bearer $TOKEN"
```

**Windows (PowerShell)**
```powershell
Invoke-RestMethod -Method Post http://localhost:8000/auth/register `
  -ContentType "application/json" `
  -Body '{"username": "demo", "password": "demo-password-1"}'

$TOKEN = (Invoke-RestMethod -Method Post http://localhost:8000/auth/token `
  -Body @{ username = "demo"; password = "demo-password-1" }).access_token

Invoke-RestMethod http://localhost:8000/auth/me -Headers @{ Authorization = "Bearer $TOKEN" }
```

## Orders

Each user sees only their own orders. Requesting another user's order returns 404.

| Method | Path | |
|---|---|---|
| `POST` | `/orders` | Create an order from JSON (manual entry) |
| `GET` | `/orders?limit=50&offset=0` | List your orders, newest first (`limit` 1–100) |
| `GET` | `/orders/{id}` | One order |
| `PATCH` | `/orders/{id}` | Change only the fields you send; send `null` to clear a field |
| `DELETE` | `/orders/{id}` | Delete an order |

Manual entries go through the same validators as PDF extraction:
- **DOB** must be `MM/DD/YYYY` in requests. Responses return it as an ISO date (`YYYY-MM-DD`).
- **NPI** must pass the CMS Luhn check.
- **Provider credentials** such as "MD" or "D.P.M" are split into `provider_credentials`.

If any field fails, the request returns **422** listing each failing field and why, and nothing is saved.

You can't set `status` yourself. It is `complete` only when all five fields (patient first name, last name,
DOB, provider name and NPI) are present and valid; otherwise it is `needs_review`.

**macOS / Linux (bash)**
```bash
curl -X POST http://localhost:8000/orders -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"patient_first_name": "Ada", "patient_last_name": "Lovelace", "patient_dob": "12/10/1955",
       "provider_name": "Grace Hopper MD", "provider_npi": "1234567893"}'

curl "http://localhost:8000/orders?limit=10" -H "Authorization: Bearer $TOKEN"

curl -X PATCH http://localhost:8000/orders/1 -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"provider_npi": null}'

curl -X DELETE http://localhost:8000/orders/1 -H "Authorization: Bearer $TOKEN"
```

**Windows (PowerShell)**
```powershell
$H = @{ Authorization = "Bearer $TOKEN" }
Invoke-RestMethod -Method Post http://localhost:8000/orders -Headers $H -ContentType "application/json" `
  -Body '{"patient_first_name": "Ada", "patient_last_name": "Lovelace", "patient_dob": "12/10/1955",
          "provider_name": "Grace Hopper MD", "provider_npi": "1234567893"}'

Invoke-RestMethod "http://localhost:8000/orders?limit=10" -Headers $H

Invoke-RestMethod -Method Patch http://localhost:8000/orders/1 -Headers $H `
  -ContentType "application/json" -Body '{"provider_npi": null}'

Invoke-RestMethod -Method Delete http://localhost:8000/orders/1 -Headers $H
```

## Upload a PDF order

`POST /orders/upload` (multipart, field name `file`) creates an order from a faxed or digital PDF.

How it behaves:
- **File checks:** the file must start with the `%PDF` magic bytes, so the declared content type doesn't
  matter. It must be at most 20 MB, readable and not encrypted.
- **Extraction:** the extracted fields go through the same validators as manual entry. A field that is
  missing, unreadable or invalid is stored as **null**, never guessed. Its reason, the source text the
  model quoted and the page number go in the order's `extraction` report, and the order is marked
  `needs_review`.
- **No order is created** when the extraction service is unavailable (missing key, rate limit, timeout:
  **503**) or returns malformed output (**502**).
- **Every value must trace back to the document.** The model must quote the text it read and give its page.
  A value is discarded (stored as null) if:
  - it has no quote or page,
  - the page doesn't exist,
  - the value isn't inside its own quote, or
  - on digital PDFs, the quote isn't in that page's text.
- **A value must sit right after its own label.** For the NPI, DOB and prescriber, the quote must start
  with that field's label, with the value directly after it (e.g. `Prescriber NPI: …`,
  `Patient Date of Birth` then the date). This stops these from being stored, even though they are
  real text on the page:
  - a phone or fax number taken as the NPI,
  - a visit, signature or fax-header date taken as the DOB,
  - a referring or reviewing physician taken as the prescriber,
  - a value from text that tries to give the model instructions.

  Quotes over 100 characters are rejected.
- **Blank and template fields are null:** `____`, `N/A`, and example names such as "John Doe".
- **Scanned faxes** have no text layer to check quotes against, so each value gets a second, blind check.
  - The checker gets only that one page and the quote. It doesn't see the value, the field name or
    anything else from the first answer.
  - It must transcribe what is printed there.
  - Our code then checks that the transcription contains the quote and the value. If so, the field is
    `"evidence": "verified"`.
  - On a mismatch, timeout, rate limit or any other error, the value is stored as **null** with the
    reason. The upload still succeeds, with status `needs_review`.
- **To fill in or confirm a value**, `PATCH` the field. Sending the extracted value unchanged counts as
  confirming it.
- **If pages disagree** on a field (e.g. two different DOBs), it is stored as null with the conflict
  noted. The service never picks one.

An upload takes 20–80 seconds: one extraction call, plus for a scanned fax up to five check calls (four at a time). A check that hits a rate limit is retried once.

**macOS / Linux (bash)**
```bash
curl -X POST http://localhost:8000/orders/upload -H "Authorization: Bearer $TOKEN" \
  -F "file=@tests/fixtures/DME_Patient_Demo_Document_CPAP_fax.pdf;type=application/pdf"
```

**Windows (PowerShell 7+)**
```powershell
Invoke-RestMethod -Method Post http://localhost:8000/orders/upload -Headers $H `
  -Form @{ file = Get-Item tests\fixtures\DME_Patient_Demo_Document_CPAP_fax.pdf }
```
On Windows PowerShell 5.1, which has no `-Form`, use `curl.exe` with the bash arguments above
(replace `\` line continuations with `` ` ``).

## Test

```bash
pytest -q
```

The tests mock the Gemini call, so they need no API key or network access. Even with a key in `.env`,
`pytest -q` won't call Gemini.

`tests/test_sample_fax.py` is a regression test for the provided sample fax, which contains known traps:
- a referring physician who is not the prescriber,
- an NPI that fails its check digit,
- a signature date that doesn't exist (2/30/24),
- conflicting visit dates,
- a blank page.

The mocked version replays a real Gemini answer. To also run it against the live API, export your key in
the shell. This uses up to seven requests from your quota: one extraction plus the scan checks.

**macOS / Linux (bash)**
```bash
GEMINI_API_KEY=your-key pytest -m live -rs
```

**Windows (PowerShell)**
```powershell
$env:GEMINI_API_KEY = "your-key"; pytest -m live -rs; Remove-Item Env:GEMINI_API_KEY
```

If Gemini is rate-limited or down, the live test is skipped with the reason. If Gemini rejects the request
itself (bad model name, bad key), the test fails.

## Design decisions

- **The model's answer is a claim, not data.** Every value must come with the exact text it was read
  from and its page. Code checks that the value is inside that quote, and that the quote is on that page.
  This uses the PDF's text layer when there is one, and the blind transcription check on scans.
  Anything that fails is stored as null with the reason. A wrong value means a denied claim or a
  delayed patient, so an empty, flagged field is the safer failure.
- **Being printed on the page isn't enough; it must be printed in the right place.** Requiring each
  identifying value to follow its own label means a correct value printed without a recognisable
  label (e.g. an NPI in an unlabeled box, or a prescriber line labeled only "Physician") is stored as
  null and needs a human. That is the safe direction: a missing field is caught at review, while a
  phone number stored as an NPI would only be caught when the claim is denied.
- **Template names are rejected for uploads only.** "John Doe" on a faxed form is almost always an
  example. A person typing it into the API may mean a real patient, so manual entry accepts it.
- **The scanned-page check is not fully independent.** Both the extraction and the check use the same
  Gemini model, so the same model could misread the same smudge the same way twice. The check catches
  fabricated values, values that don't match their quote, and quotes that aren't on the page. It
  doesn't catch every misreading.
  - In a live test on the sample fax, it rejected all three fabricated quotes:
    - a name not on the page,
    - the NPI with its check digit "corrected" to pass Luhn (it transcribed the real digit instead),
    - a one-letter misspelling of the patient's name.
  - Orders marked `needs_review` still need a human.
- **Invalid manual edits are rejected, not nulled.** An upload stores a failing field as null with
  the reason. A `POST`/`PATCH` with an invalid field returns 422 and saves nothing, because the person
  is there to fix it, and silently dropping what they typed would lose data.
- **Invalid values are never corrected.** An NPI failing the Luhn check is not "fixed", even when only
  the last digit is off. A two-digit DOB year is rejected, because the century is unknown. A date
  that doesn't exist is rejected.
- **Age is a warning, measured as of the document.** Age over 120 doesn't block an order. It is
  computed from the DOB as of the order's date, never read from an "AGE" field on the page.
- **Other users' orders return 404, not 403**, so order IDs don't reveal what exists.
- **Uploaded PDFs are not stored.** Only the file name and SHA-256 are kept. Logs carry order IDs and
  per-field ok/null status, never names, DOBs, NPIs or document text.

## Known limitations

- **A Luhn-valid NPI is not proven real.** The check digit catches typos and misreads, but the API
  doesn't look the NPI up in the CMS NPPES registry or confirm it belongs to the named prescriber.
- **Strict labels mean some correct values come back null.** See Design decisions. A human fills
  them in with `PATCH`.
- **Free-tier rate limits.** A burst of uploads can hit Gemini's per-minute limit. An extraction that's
  rate-limited returns 503. A check that's rate-limited twice leaves that field null.
- **Only 429s are retried.** On a slow Gemini day, 504s and timeouts make the scan check fail closed,
  so a scanned upload can come back with every field null and `needs_review`. A production version
  would retry 5xx errors with backoff, or keep the value as unverified for human review.
- **Flash-Lite models are not reliable for verification.** With `GEMINI_MODEL` set to a Flash-Lite
  model, the scan check may transcribe only the first line of a multi-line quote (the label but not
  the value below it), so those values fail closed and come back null. Use `gemini-3.5-flash`.
- **SQLite with no migrations.** Fine for a single local process. Swapping `DATABASE_URL` to Postgres
  is a one-line change, but schema changes need the DB file deleted.

- **Uploads are synchronous.** `POST /orders/upload` holds the request open while Gemini runs: one
  extraction call, plus the check calls for a scanned fax. In testing that took **20–80 seconds**; each
  call is capped at 60 s. A production service would accept the file, return `202 Accepted` with an
  order ID right away, run extraction in a background job queue, and let clients poll the order or
  receive a webhook. This MVP skips that to keep local setup to one process with no queue.

## Data privacy note

The Gemini free tier allows Google to use prompts to improve its products. That's acceptable for the
fake sample data in `tests/fixtures`, but a real deployment must use a paid tier or a covered agreement
before any real patient data (PHI) is sent.
