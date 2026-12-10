# Invoice Desk

A local invoice scanning and review app using **Google Cloud Document AI**.
The workflow is inspired by [TallyIra / Docs by Ira](https://tallysolutions.com/tally-ira/):
upload → extract → review and correct → approve. This is an independent app;
it does **not** connect to Tally, create vouchers, or export Tally XML.

## Run on Windows

Python 3.12 is used for development. In PowerShell, from this folder:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Open http://127.0.0.1:8000.

## Enable real extraction

1. Create/select a Google Cloud project, enable billing and the Document AI API.
2. In Document AI, create an **Invoice Parser** (`INVOICE_PROCESSOR`) in a supported
   region, such as `us` or `eu`. A generic OCR processor does not provide invoice fields.
3. Set these values in `.env`:

   ```text
   DOCUMENT_AI_PROJECT_ID=your-project-id
   DOCUMENT_AI_LOCATION=us
   DOCUMENT_AI_PROCESSOR_ID=your-processor-id
   ```

   Optionally set `DOCUMENT_AI_PROCESSOR_VERSION` to pin a compatible version.
4. Configure Application Default Credentials with the Google Cloud CLI:

   ```powershell
   gcloud auth application-default login
   gcloud auth application-default set-quota-project YOUR_PROJECT_ID
   ```

   The authenticated identity needs Document AI processing permissions (typically
   `roles/documentai.apiUser`) and access to the billing/quota project. Alternatively,
   set `GOOGLE_APPLICATION_CREDENTIALS` to a service-account JSON file **outside**
   this workspace. Never put keys into the UI, source code, or version control.
5. Restart the app. Upload an invoice and confirm permission to send it to Google.
   Configuration detection does not prove credentials, billing, or IAM are valid;
   those are checked on processing. Google API usage may incur charges.

See Google's [processing guide](https://docs.cloud.google.com/document-ai/docs/process-documents-client-libraries)
and [processor capabilities and limits](https://docs.cloud.google.com/document-ai/docs/processors-list).

## Pipeline and behavior

- The upload dialog also offers optional local OCR and a read-only comparison.
  See **Local OCR comparison** below for installation, limitations and privacy.
- PDF, JPEG or PNG upload / mobile photo capture → file signature and 20 MB size check.
- Server sends document bytes to the regional Google Invoice Parser using ADC.
- Normalize supplier/buyer, tax IDs, invoice number/dates, currency, subtotal,
  tax, total, and line items; keep per-field extraction confidence and raw AI output.
- Persist the original, original extraction, edits and status in local SQLite.
  Identical files are rejected before incurring another processing call.
- Side-by-side review: edit fields and line items, select general or Indian GST
  treatment, save drafts (`Ctrl+S`), resolve validation issues and approve.
- Approved invoices export as JSON (including original extraction and raw AI output)
  or CSV (fields and line items). Editing an approved invoice and saving a draft
  removes approval; unsaved UI edits hide export links.

Amounts must be finite numeric values without currency symbols, dates `YYYY-MM-DD`,
and currency a three-letter code. Required fields and available subtotal/tax/total
arithmetic are checked with a 0.02 tolerance. These are review aids, not a complete
accounting, tax, or GST compliance engine.

**GST and non-GST:** General mode supports invoices with or without tax; enter `0`
total tax on tax-free invoices to reconcile a provided subtotal. GST mode adds GSTIN
format and tax-component checks. The pretrained Invoice Parser may not extract
CGST/SGST/IGST or HSN. These remain blank for manual review; they are never guessed
from tax totals or product codes. Tax IDs remain optional for unregistered parties.
Extraction accuracy and field availability depend on language, scan quality and
processor version. Confidence below 85% is highlighted, but every field requires review.

## Scope and privacy

- A **single-user local prototype**, without login or multi-user isolation.
  Bind to loopback only. Do not expose it to a network or public hosting without
  adding authentication, authorization, request limits, secure storage and retention policies.
- Files and invoice data are saved in `data\invoices.sqlite3` unencrypted.
  Protect this folder with OS permissions; it is ignored by Git. Raw AI output may
  contain the entire invoice text. No automatic retention/deletion is implemented.
- Real uploads go to Google Cloud as explicitly authorized in the upload dialog.
  Review your organization's data policies and Google's processing terms first.
- Mobile capture uses the browser file picker. Remote phone access is not configured;
  it would require authenticated HTTPS deployment. No direct hardware-scanner driver.
- One transaction per file; synchronous processing only. Google's processor-specific
  page limits apply (commonly 15 pages for online Invoice Parser processing).
  No asynchronous bulk queue, OCR fallback, tax inference or automatic posting.
- Duplicate detection is byte-based, not semantic duplicate-invoice detection.
- Draft and edited data persist; no review history or concurrent-edit protection.

## Local OCR comparison

The existing Google upload is unchanged. Choose a local engine or comparison mode
in the upload dialog. **Compare All** asks for consent and confirmation before its
paid Google request; **Compare Free Engines Only** never calls Google. Engines run
one at a time and failures are shown independently. Local processing has no per-page
API charge but uses CPU, memory, disk and electricity. First runs can take longer
because models initialize; timings include initialization and page rendering.

Install optional common dependencies in the existing virtual environment:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-ocr.txt
```

- **Tesseract**: install the [Tesseract executable and English language data](https://tesseract-ocr.github.io/tessdoc/Installation.html)
  separately and add its installation folder to `PATH`. Restart the app. It is
  primarily designed for printed text and may perform poorly on handwriting.
- **PaddleOCR**: `.\.venv\Scripts\python.exe -m pip install -r requirements-paddle.txt`
  The CPU adapter disables oneDNN for compatibility with the current default model;
  this can make inference slower.
- **EasyOCR**: `.\.venv\Scripts\python.exe -m pip install -r requirements-easyocr.txt`
- **Local Vision AI**: install and start [Ollama](https://ollama.com/download), then
  pull a vision-capable model supported by your machine. Set `OLLAMA_VISION_MODEL`
  in `.env` to its exact installed name and restart the app. Only the local
  `127.0.0.1:11434` Ollama server is used; models without reported vision
  capability are rejected. Vision responses are unverified and can be incorrect.

PaddleOCR and EasyOCR may download model weights on first use and require substantial
disk space and memory; EasyOCR is configured for English. Downloads require network
access. For offline use, install dependencies and cache model weights in advance.
By default, PaddleOCR and EasyOCR keep models in the user's home directory
(`.paddlex\official_models` and `.EasyOCR\model` respectively), not in this project;
copying only the project to another machine does not copy those model caches.
Supported inputs are JPEG, PNG and PDFs up to 20 pages and 20 MB; oversized rendered
pages are rejected. PDFs are rendered locally. Optional per-engine preprocessing
never changes the original; processed previews appear in each result. Google always
receives the original document.

All engines use the same deliberately conservative labelled-text parser. It currently
recognizes selected labelled fields and pipe-delimited line items only; unfamiliar
layouts, dates, tax details and handwritten tables may require manual correction.
No business identity is configured, so purchase/sale classification is always
`UNKNOWN`. Google and vision native results are shown separately, not used as
ground-truth or merged into the common parser. Confidence scales are not compared.
The optional verified-reference JSON can measure CER, WER, exact fields, numeric values,
line items and classification; text scoring is limited to 5,000 characters per text.
Use the same reference for every result. Scores are not available without verified
reference data, and no score establishes accounting accuracy.

Comparison itself does not create invoices or update records. You may explicitly
create a draft from a result, edit it and use the existing approval/export flow.
This project has **no inventory, ledger or purchase/sales transaction integration**.
It cannot update those records; integrate and validate that separately in the other
application. The duplicate-file check also applies when creating a draft.

Comparison JSON can be downloaded or explicitly saved in
`data\ocr_comparisons` (under `INVOICE_DATA_DIR` if configured). It contains
sensitive invoice text and is unencrypted; protect and delete it according to your
retention policy. Original documents and approved invoices remain in the existing
SQLite data directory. JSON comparison export does not include preview images.

