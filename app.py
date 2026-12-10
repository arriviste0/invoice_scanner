import csv
import hashlib
import io
import json
import logging
import os
import sqlite3
import tempfile
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from google.api_core.exceptions import GoogleAPICallError, RetryError
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from google.cloud import documentai
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from invoice import FIELD_NAMES, InvoiceData, ReviewRequest, issues, normalize_document
from ocr_comparison import GoogleDocumentAIProvider, PROVIDERS, evaluate, run_engine

load_dotenv()
ROOT = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("INVOICE_DATA_DIR", str(ROOT / "data")))
MAX_BYTES = 20 * 1024 * 1024
logger = logging.getLogger(__name__)


@contextmanager
def database():
    connection = sqlite3.connect(DATA_DIR / "invoices.sqlite3")
    try:
        connection.row_factory = sqlite3.Row
        with connection:
            yield connection
    finally:
        connection.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with database() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS invoices (
            id TEXT PRIMARY KEY, filename TEXT NOT NULL, mime TEXT NOT NULL,
            digest TEXT UNIQUE NOT NULL, created_at TEXT NOT NULL,
            status TEXT NOT NULL, source TEXT NOT NULL, data TEXT NOT NULL,
            extracted TEXT NOT NULL, raw TEXT NOT NULL, content BLOB NOT NULL)""")
    yield


app = FastAPI(title="Invoice Desk", lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "testserver"])
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


@app.middleware("http")
async def local_request_guard(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        expected_origin = f"{request.url.scheme}://{request.url.netloc}"
        if (origin and origin != expected_origin) or request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Cross-origin writes are not allowed."}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def configured() -> bool:
    return all(os.environ.get(name) for name in (
        "DOCUMENT_AI_PROJECT_ID", "DOCUMENT_AI_LOCATION", "DOCUMENT_AI_PROCESSOR_ID"))


def get_row(invoice_id: str):
    with database() as db:
        row = db.execute("SELECT * FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Invoice not found.")
    return row


def serialize(row) -> dict:
    data = InvoiceData.model_validate_json(row["data"])
    return {
        "id": row["id"], "filename": row["filename"], "created_at": row["created_at"],
        "status": row["status"], "source": row["source"], "mime": row["mime"],
        "data": data.model_dump(), "issues": issues(data),
        "extracted": json.loads(row["extracted"]),
    }


def persist(filename: str, mime: str, content: bytes, data: InvoiceData, raw: dict, source: str):
    digest = hashlib.sha256(content).hexdigest()
    invoice_id = str(uuid4())
    try:
        with database() as db:
            existing = db.execute("SELECT id FROM invoices WHERE digest = ?", (digest,)).fetchone()
            if existing:
                raise HTTPException(409, f"This document already exists: {existing['id']}")
            db.execute("INSERT INTO invoices VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                invoice_id, filename, mime, digest, datetime.now(timezone.utc).isoformat(),
                "draft", source, data.model_dump_json(), data.model_dump_json(),
                json.dumps(raw), content))
    except sqlite3.IntegrityError:
        with database() as db:
            existing = db.execute("SELECT id FROM invoices WHERE digest = ?", (digest,)).fetchone()
        if existing is None:
            raise
        raise HTTPException(409, f"This document already exists: {existing['id']}") from None
    return serialize(get_row(invoice_id))


def process(content: bytes, mime: str) -> dict:
    location = os.environ["DOCUMENT_AI_LOCATION"]
    with documentai.DocumentProcessorServiceClient(
        client_options={"api_endpoint": f"{location}-documentai.googleapis.com"}
    ) as client:
        name = client.processor_path(
            os.environ["DOCUMENT_AI_PROJECT_ID"], location, os.environ["DOCUMENT_AI_PROCESSOR_ID"])
        version = os.environ.get("DOCUMENT_AI_PROCESSOR_VERSION")
        if version:
            name += f"/processorVersions/{version}"
        result = client.process_document(request=documentai.ProcessRequest(
            name=name, raw_document=documentai.RawDocument(content=content, mime_type=mime)),
            timeout=120)
        return documentai.Document.to_dict(result.document, preserving_proto_field_name=False)


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/config")
def config():
    return {"configured": configured(), "max_upload_mb": MAX_BYTES // (1024 * 1024)}


@app.get("/api/invoices")
def list_invoices():
    with database() as db:
        rows = db.execute("SELECT * FROM invoices ORDER BY created_at DESC").fetchall()
    return [serialize(row) for row in rows]


@app.post("/api/invoices")
async def upload(file: UploadFile):
    if not configured():
        raise HTTPException(503, "Configure Google Document AI in .env and Application Default Credentials first.")
    content = await file.read(MAX_BYTES + 1)
    await file.close()
    if not content:
        raise HTTPException(400, "The uploaded file is empty.")
    if len(content) > MAX_BYTES:
        raise HTTPException(413, "Maximum upload size is 20 MB.")
    if content.startswith(b"%PDF-"):
        mime = "application/pdf"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif content.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    else:
        raise HTTPException(415, "Only PDF, PNG and JPEG invoices are supported.")
    with database() as db:
        duplicate = db.execute("SELECT id FROM invoices WHERE digest = ?",
                               (hashlib.sha256(content).hexdigest(),)).fetchone()
    if duplicate:
        raise HTTPException(409, f"This document already exists: {duplicate['id']}")
    try:
        raw = await run_in_threadpool(process, content, mime)
    except (DefaultCredentialsError, RefreshError):
        logger.exception("Document AI authentication failed")
        raise HTTPException(503, "Google authentication failed. Configure Application Default Credentials and check IAM permissions.") from None
    except (GoogleAPICallError, RetryError):
        logger.exception("Document AI processing failed")
        raise HTTPException(502, "Document AI processing failed. Check processor region, IAM, billing, quotas and page limits; see server logs.") from None
    return persist(Path(file.filename or "invoice").name, mime, content, normalize_document(raw), raw, "document_ai")


async def read_ocr_upload(file: UploadFile):
    content = await file.read(MAX_BYTES + 1)
    await file.close()
    if not content:
        raise HTTPException(400, "The uploaded file is empty.")
    if len(content) > MAX_BYTES:
        raise HTTPException(413, "Maximum upload size is 20 MB.")
    if content.startswith(b"%PDF-"):
        mime = "application/pdf"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif content.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    else:
        raise HTTPException(415, "Only PDF, PNG and JPEG invoices are supported.")
    return content, mime


@app.post("/api/ocr/compare")
async def compare_ocr(file: UploadFile, engine: str = Form(), options: str = Form("[]"),
                      allow_google: bool = Form(False)):
    if engine not in (*PROVIDERS, "google"):
        raise HTTPException(422, "Unknown OCR engine.")
    if engine == "google" and not allow_google:
        raise HTTPException(403, "Confirm paid Google processing before sending the invoice.")
    try:
        selected = json.loads(options)
    except json.JSONDecodeError:
        raise HTTPException(422, "Invalid preprocessing options.") from None
    valid = {"deskew", "denoise", "contrast", "resize", "grayscale", "threshold"}
    if not isinstance(selected, list) or not all(isinstance(item, str) and item in valid for item in selected):
        raise HTTPException(422, "Invalid preprocessing options.")
    if engine == "google" and selected:
        raise HTTPException(422, "Google Document AI uses the original document.")
    content, mime = await read_ocr_upload(file)
    provider = GoogleDocumentAIProvider(process, configured) if engine == "google" else PROVIDERS[engine]()
    return await run_in_threadpool(run_engine, engine, provider, content, mime, selected)


@app.post("/api/ocr/evaluate")
def evaluate_ocr(payload: dict):
    if not isinstance(payload.get("results"), list) or not isinstance(payload.get("reference"), dict):
        raise HTTPException(422, "Results and reference are required.")
    reference = payload["reference"]
    if not isinstance(reference.get("reference_text", ""), str) or len(reference.get("reference_text", "")) > 5000:
        raise HTTPException(422, "Reference text must be at most 5,000 characters.")
    if not isinstance(reference.get("fields", {}), dict):
        raise HTTPException(422, "Reference fields must be an object.")
    if not isinstance(reference.get("line_items", []), list):
        raise HTTPException(422, "Reference line items must be a list.")
    for result in payload["results"]:
        if (not isinstance(result, dict) or not isinstance(result.get("raw_text"), str)
                or not isinstance(result.get("parsed"), (dict, type(None)))):
            raise HTTPException(422, "Invalid OCR result.")
        if len(result["raw_text"]) > 5000 and reference.get("reference_text"):
            raise HTTPException(422, "Text accuracy evaluation supports OCR results up to 5,000 characters.")
        if result["parsed"] is not None:
            try:
                parsed_data = InvoiceData.model_validate(result["parsed"]["data"])
                if set(parsed_data.fields) != set(FIELD_NAMES):
                    raise ValueError("Invalid invoice fields")
                if result["parsed"]["invoice_type"] not in ("PURCHASE", "SALE", "UNKNOWN"):
                    raise ValueError("Invalid invoice type")
            except (KeyError, TypeError, ValueError):
                raise HTTPException(422, "Invalid parsed invoice.") from None
    return [evaluate(result, payload["reference"]) for result in payload["results"]]


@app.post("/api/ocr/comparisons")
def save_ocr_comparison(payload: dict):
    results = payload.get("results")
    if not isinstance(results, list) or not results:
        raise HTTPException(422, "At least one comparison result is required.")
    content = json.dumps(payload, indent=2, ensure_ascii=False)
    if len(content.encode("utf-8")) > MAX_BYTES:
        raise HTTPException(413, "Comparison exceeds the 20 MB storage limit.")
    directory = DATA_DIR / "ocr_comparisons"
    filename = f"comparison-{uuid4().hex}.json"
    temporary = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
        temporary.replace(directory / filename)
    except OSError:
        logger.exception("Could not save OCR comparison")
        raise HTTPException(500, "Could not save comparison in the configured data directory.") from None
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    return {"filename": filename, "directory": str(directory)}


@app.post("/api/ocr/draft")
async def create_ocr_draft(file: UploadFile, engine: str = Form(), data: str = Form(), raw: str = Form("{}")):
    if engine not in (*PROVIDERS, "google"):
        raise HTTPException(422, "Unknown OCR engine.")
    try:
        invoice_data = InvoiceData.model_validate_json(data)
        raw_data = json.loads(raw)
    except (ValueError, TypeError):
        raise HTTPException(422, "Invalid OCR extraction data.") from None
    if set(invoice_data.fields) != set(FIELD_NAMES) or not isinstance(raw_data, dict):
        raise HTTPException(422, "Invalid OCR extraction data.")
    content, mime = await read_ocr_upload(file)
    source = "document_ai" if engine == "google" else engine
    return persist(Path(file.filename or "invoice").name, mime, content, invoice_data, raw_data, source)


@app.get("/api/invoices/{invoice_id}/document")
def document(invoice_id: str):
    row = get_row(invoice_id)
    return Response(row["content"], media_type=row["mime"],
                    headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


@app.put("/api/invoices/{invoice_id}")
def review(invoice_id: str, request: ReviewRequest):
    get_row(invoice_id)
    if set(request.data.fields) != set(FIELD_NAMES):
        raise HTTPException(422, "Invoice fields must match the supported schema.")
    warnings = issues(request.data)
    if request.approve and warnings:
        raise HTTPException(422, {"message": "Resolve validation issues before approval.", "issues": warnings})
    with database() as db:
        db.execute("UPDATE invoices SET data = ?, status = ? WHERE id = ?", (
            request.data.model_dump_json(), "approved" if request.approve else "draft", invoice_id))
    return serialize(get_row(invoice_id))


@app.get("/api/invoices/{invoice_id}/export")
def export(invoice_id: str, format: str = "json"):
    row = get_row(invoice_id)
    if row["status"] != "approved":
        raise HTTPException(409, "Review and approve this invoice before export.")
    if format not in ("json", "csv"):
        raise HTTPException(400, "Export format must be json or csv.")
    payload = serialize(row)
    raw_key = "raw_document_ai" if row["source"] in ("document_ai", "demo") else "raw_local_ocr"
    payload[raw_key] = json.loads(row["raw"])
    if format == "json":
        content = json.dumps(payload, indent=2)
        mime = "application/json"
    else:
        stream = io.StringIO(newline="")
        writer = csv.writer(stream)

        def safe(value: str) -> str:
            return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value

        writer.writerow(["field", "value", "extraction_confidence"])
        for name, field in payload["data"]["fields"].items():
            writer.writerow([name, safe(field["value"]), field["confidence"]])
        writer.writerow([])
        writer.writerow(["description", "quantity", "unit_price", "amount", "hsn"])
        for item in payload["data"]["line_items"]:
            writer.writerow([safe(item[name]["value"]) for name in ("description", "quantity", "unit_price", "amount", "hsn")])
        content, mime = stream.getvalue(), "text/csv"
    return Response(content, media_type=mime, headers={
        "Content-Disposition": f'attachment; filename="invoice-{invoice_id}.{format}"',
        "Cache-Control": "no-store"})
