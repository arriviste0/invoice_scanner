"""Local OCR adapters and read-only comparison helpers."""

import base64
import io
import json
import logging
import os
import re
import time
from decimal import Decimal
from functools import lru_cache

import httpx

from invoice import FIELD_NAMES, ExtractedField, InvoiceData, LineItem, issues, number

logger = logging.getLogger(__name__)


class OCRSetupError(Exception):
    pass


def pages_from_document(content, mime):
    try:
        from PIL import Image, ImageOps
        import pymupdf
    except ImportError as exc:
        raise OCRSetupError("Install the common local OCR dependencies from requirements-ocr.txt.") from exc
    if mime == "application/pdf":
        try:
            with pymupdf.open(stream=content, filetype="pdf") as document:
                if len(document) > 20:
                    raise OCRSetupError("Local OCR supports at most 20 pages per document.")
                pages = []
                total_pixels = 0
                for page in document:
                    pixels = int(page.rect.width * 2) * int(page.rect.height * 2)
                    total_pixels += pixels
                    if pixels > 12000000 or total_pixels > 60000000:
                        raise OCRSetupError("The PDF is too large to render safely for local OCR.")
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
                    pages.append(Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB"))
                return pages
        except (RuntimeError, ValueError) as exc:
            raise OCRSetupError("Could not read the PDF; check that it is valid and unencrypted.") from exc
    try:
        image = Image.open(io.BytesIO(content))
        if image.width * image.height > 12000000:
            raise OCRSetupError("The image is too large for local OCR (maximum 12 megapixels).")
        return [ImageOps.exif_transpose(image).convert("RGB")]
    except (OSError, ValueError) as exc:
        raise OCRSetupError("Could not read the image.") from exc


def prepare_page(image, options):
    if not options:
        return image
    try:
        import cv2
        import numpy as np
        from PIL import Image
    except ImportError as exc:
        raise OCRSetupError("Install OpenCV and the common local OCR dependencies.") from exc
    arr = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)
    if "resize" in options:
        if image.width * image.height * 2.25 > 12000000:
            raise OCRSetupError("Resize would exceed the 12-megapixel local processing limit.")
        arr = cv2.resize(arr, None, fx=1.5, fy=1.5, interpolation=cv2.INTER_CUBIC)
    if "denoise" in options:
        arr = cv2.fastNlMeansDenoisingColored(arr, None, 10, 10, 7, 21)
    if "contrast" in options:
        lab = cv2.cvtColor(arr, cv2.COLOR_BGR2LAB)
        light, a, b = cv2.split(lab)
        arr = cv2.cvtColor(cv2.merge((cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(light), a, b)), cv2.COLOR_LAB2BGR)
    if "deskew" in options:
        gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
        points = cv2.findNonZero(binary)
        if points is not None and len(points) > 1:
            angle = cv2.minAreaRect(points)[-1]
            angle = -(90 + angle) if angle < -45 else -angle
            if abs(angle) <= 15:
                h, w = arr.shape[:2]
                matrix = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1)
                arr = cv2.warpAffine(arr, matrix, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    if "grayscale" in options or "threshold" in options:
        arr = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
    if "threshold" in options:
        arr = cv2.adaptiveThreshold(arr, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 11)
    if len(arr.shape) == 3:
        arr = cv2.cvtColor(arr, cv2.COLOR_BGR2RGB)
    return Image.fromarray(arr)


def image_png(image):
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def image_bgr(image):
    import numpy as np
    return np.ascontiguousarray(np.asarray(image.convert("RGB"))[:, :, ::-1])


def block(text, page, bbox=None, confidence=None):
    return {"text": str(text), "page": page, "bbox": bbox, "confidence": confidence}


class GoogleDocumentAIProvider:
    def __init__(self, process, configured):
        self.process, self.configured = process, configured

    def run(self, content, mime, pages):
        if not self.configured():
            raise OCRSetupError("Configure Google Document AI and Application Default Credentials first.")
        native = self.process(content, mime)
        text = native.get("text", "")
        blocks = []
        for page_no, page in enumerate(native.get("pages", []), 1):
            for line in page.get("lines", []):
                layout = line.get("layout", {})
                segments = layout.get("textAnchor", {}).get("textSegments", [])
                line_text = "".join(text[int(seg.get("startIndex", 0)):int(seg.get("endIndex", 0))]
                                    for seg in segments)
                polygon = layout.get("boundingPoly", {})
                vertices = polygon.get("vertices") or polygon.get("normalizedVertices")
                blocks.append(block(line_text, page_no, vertices, layout.get("confidence")))
        return text, blocks, native


class TesseractProvider:
    def run(self, content, mime, pages):
        try:
            import pytesseract
            from pytesseract import Output
        except ImportError as exc:
            raise OCRSetupError("Install pytesseract and the Tesseract executable.") from exc
        blocks = []
        text_lines = []
        try:
            for page_no, image in enumerate(pages, 1):
                result = pytesseract.image_to_data(image, output_type=Output.DICT)
                lines = {}
                for i, text in enumerate(result["text"]):
                    if text.strip():
                        conf = float(result["conf"][i])
                        x, y = result["left"][i], result["top"][i]
                        w, h = result["width"][i], result["height"][i]
                        blocks.append(block(text, page_no, [[x, y], [x+w, y], [x+w, y+h], [x, y+h]], conf / 100 if conf >= 0 else None))
                        key = (result["block_num"][i], result["par_num"][i], result["line_num"][i])
                        lines.setdefault(key, []).append(text)
                text_lines.extend(" ".join(words) for words in lines.values())
        except pytesseract.TesseractNotFoundError as exc:
            raise OCRSetupError("Install Tesseract OCR and add its executable to PATH.") from exc
        return "\n".join(text_lines), blocks, None


@lru_cache(maxsize=1)
def paddle_reader():
    try:
        from paddleocr import PaddleOCR
    except ImportError as exc:
        raise OCRSetupError("Install PaddleOCR and PaddlePaddle; see requirements-ocr.txt.") from exc
    return PaddleOCR(use_doc_orientation_classify=False, use_doc_unwarping=False,
                     use_textline_orientation=False, device="cpu", enable_mkldnn=False)


class PaddleOCRProvider:
    def run(self, content, mime, pages):
        blocks = []
        reader = paddle_reader()
        for page_no, image in enumerate(pages, 1):
            for result in reader.predict(image_bgr(image)):
                data = result.json
                data = data.get("res", data)
                for text, score, polygon in zip(data["rec_texts"], data["rec_scores"], data["rec_polys"]):
                    points = polygon.tolist() if hasattr(polygon, "tolist") else polygon
                    blocks.append(block(text, page_no, points, float(score)))
        return "\n".join(b["text"] for b in blocks), blocks, None


@lru_cache(maxsize=1)
def easy_reader():
    try:
        import easyocr
    except ImportError as exc:
        raise OCRSetupError("Install EasyOCR; see requirements-ocr.txt.") from exc
    return easyocr.Reader(["en"], gpu=False, verbose=False)


class EasyOCRProvider:
    def run(self, content, mime, pages):
        blocks = []
        for page_no, image in enumerate(pages, 1):
            for polygon, text, score in easy_reader().readtext(image_bgr(image)):
                blocks.append(block(text, page_no, [[float(v) for v in point] for point in polygon], float(score)))
        return "\n".join(b["text"] for b in blocks), blocks, None


class LocalVisionProvider:
    def run(self, content, mime, pages):
        model = os.environ.get("OLLAMA_VISION_MODEL", "").strip()
        if not model:
            raise OCRSetupError("Set OLLAMA_VISION_MODEL to an installed vision-capable Ollama model.")
        try:
            with httpx.Client(base_url="http://127.0.0.1:11434", timeout=300, trust_env=False) as client:
                info = client.post("/api/show", json={"model": model})
                info.raise_for_status()
                if "vision" not in info.json().get("capabilities", []):
                    raise OCRSetupError("Ollama did not report vision capability for this model. Install a supported vision model.")
                texts, native = [], []
                for page in pages:
                    payload = {
                        "model": model, "stream": False, "format": "json",
                        "prompt": ("Return JSON with raw_text containing the visible invoice transcription, "
                                   "and fields containing visibly stated invoice fields. Do not infer missing information. "
                                   "Use an empty string or null when a value is not visible."),
                        "images": [base64.b64encode(image_png(page)).decode("ascii")],
                    }
                    response = client.post("/api/generate", json=payload)
                    response.raise_for_status()
                    raw_response = response.json().get("response", "").strip()
                    if not raw_response:
                        fallback_payload = {k: v for k, v in payload.items() if k != "format"}
                        fallback_payload["think"] = False
                        response = client.post("/api/generate", json=fallback_payload)
                        response.raise_for_status()
                        raw_response = response.json().get("response", "").strip()
                    if raw_response.startswith("```"):
                        raw_response = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_response, flags=re.IGNORECASE).strip()
                    result = json.loads(raw_response)
                    if not isinstance(result, dict) or not isinstance(result.get("raw_text"), str):
                        raise OCRSetupError("The vision model returned invalid JSON; choose a compatible model.")
                    texts.append(result["raw_text"])
                    native.append(result)
                return "\n".join(texts), [block(text, i, None, None) for i, text in enumerate(texts, 1)], native
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise OCRSetupError("The vision model returned invalid JSON; choose a compatible model.") from exc
        except httpx.HTTPError as exc:
            raise OCRSetupError("Cannot access the local Ollama model. Start Ollama and verify the configured model is installed.") from exc


PROVIDERS = {
    "paddleocr": PaddleOCRProvider,
    "tesseract": TesseractProvider,
    "easyocr": EasyOCRProvider,
    "local_vision": LocalVisionProvider,
}


def parse_text(text):
    fields = {name: ExtractedField() for name in FIELD_NAMES}
    patterns = {
        "invoice_id": r"(?im)^\s*invoice\s*(?:no|number|#)\.?\s*[:#-]\s*(\S+)",
        "invoice_date": r"(?im)^\s*invoice\s*date\s*[:#-]\s*(\d{4}-\d{2}-\d{2})",
        "supplier_name": r"(?im)^\s*(?:supplier|seller)\s*(?:name)?\s*[:#-]\s*([^\r\n]+)",
        "receiver_name": r"(?im)^\s*(?:buyer|customer|bill to)\s*(?:name)?\s*[:#-]\s*([^\r\n]+)",
        "supplier_tax_id": r"(?im)^\s*(?:supplier|seller)\s*(?:gstin|gst|tax id)\s*[:#-]\s*([A-Z0-9]+)\s*$",
        "receiver_tax_id": r"(?im)^\s*(?:buyer|customer)\s*(?:gstin|gst|tax id)\s*[:#-]\s*([A-Z0-9]+)\s*$",
        "due_date": r"(?im)^\s*due\s*date\s*[:#-]\s*(\d{4}-\d{2}-\d{2})",
        "currency": r"(?im)^\s*currency\s*[:#-]\s*([A-Z]{3})\s*$",
        "net_amount": r"(?im)^\s*sub\s*total\s*[:#-]\s*([\d,]+(?:\.\d{1,2})?)\s*$",
        "total_tax_amount": r"(?im)^\s*(?:total\s+tax|tax\s+total)\s*[:#-]\s*([\d,]+(?:\.\d{1,2})?)\s*$",
        "total_amount": r"(?im)^\s*(?:grand\s+total|total\s+amount)\s*[:#-]\s*([\d,]+(?:\.\d{1,2})?)\s*$",
    }
    for name, pattern in patterns.items():
        matches = list(re.finditer(pattern, text))
        values = {match.group(1).strip() for match in matches}
        if len(values) == 1:
            fields[name].value = values.pop()
    lines, units = [], []
    rows = [line.strip() for line in text.splitlines()]
    for index, row in enumerate(rows):
        columns = [cell.strip().casefold() for cell in row.strip("|").split("|")]
        if columns not in (["description", "quantity", "unit", "unit price", "amount"],
                           ["description", "quantity", "unit price", "amount"]):
            continue
        for line in rows[index + 1:]:
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            if len(cells) != len(columns):
                break
            row_values = dict(zip(columns, cells))
            if any(number(row_values[key]) is None for key in ("quantity", "unit price", "amount")):
                break
            lines.append(LineItem(description=ExtractedField(value=row_values["description"]),
                                  quantity=ExtractedField(value=row_values["quantity"]),
                                  unit_price=ExtractedField(value=row_values["unit price"]),
                                  amount=ExtractedField(value=row_values["amount"])))
            units.append(row_values.get("unit", ""))
        break
    data = InvoiceData(fields=fields, line_items=lines)
    warnings = issues(data)
    for index, item in enumerate(lines, 1):
        quantity, price, amount = (number(getattr(item, name).value) for name in ("quantity", "unit_price", "amount"))
        if quantity is not None and quantity <= 0:
            warnings.append(f"Line {index} quantity is not positive; verify it.")
        if price is not None and price < 0:
            warnings.append(f"Line {index} unit price is negative; verify it.")
        if quantity is not None and price is not None and amount is not None and abs(quantity * price - amount) > Decimal("0.02"):
            warnings.append(f"Line {index} quantity times unit price does not match amount.")
    payment = re.search(r"(?im)^\s*payment\s+status\s*:\s*(paid|unpaid|partial)\s*$", text)
    discount = re.search(r"(?im)^\s*discount\s*:\s*([\d,]+(?:\.\d{1,2})?)\s*$", text)
    return {"data": data.model_dump(), "invoice_type": "UNKNOWN", "line_item_units": units,
            "payment_status": payment.group(1).upper() if payment else None,
            "discount": discount.group(1) if discount else None, "issues": warnings + [
        "Invoice type is UNKNOWN; no business identity is configured.",
        "Product and stock matches are not checked; no inventory system is connected.",
        "Verify all fields and line items; the common parser only extracts unambiguous labelled values.",
    ]}


def run_engine(engine, provider, content, mime, options):
    start = time.perf_counter()
    result = {"engine": engine, "status": "error", "error": None, "raw_text": "", "text_blocks": [],
              "native_fields": None, "processing_time_ms": 0, "pages": [], "parsed": None}
    try:
        pages = [] if engine == "google" else pages_from_document(content, mime)
        processed = [prepare_page(page, options) for page in pages]
        text, blocks, native = provider.run(content, mime, processed)
        result.update(status="success", raw_text=text, text_blocks=blocks, native_fields=native,
                      parsed=parse_text(text))
        for index, page in enumerate(processed, 1):
            preview = None
            if options:
                thumbnail = page.copy()
                thumbnail.thumbnail((1200, 1200))
                preview = base64.b64encode(image_png(thumbnail)).decode("ascii")
            result["pages"].append({"page": index, "width": page.width, "height": page.height,
                                    "processed_preview": preview})
        if engine == "google":
            for index, page in enumerate(native.get("pages", []), 1):
                dimension = page.get("dimension", {})
                result["pages"].append({"page": index, "width": dimension.get("width"),
                                        "height": dimension.get("height"), "processed_preview": None})
    except OCRSetupError as exc:
        result["error"] = str(exc)
    except Exception as exc:
        logger.error("OCR provider %s failed: %s", engine, type(exc).__name__)
        if engine == "paddleocr" and ("No available model hosting platforms" in str(exc)
                                       or "No model source is available" in str(exc)):
            result["error"] = "PaddleOCR model weights are unavailable. Connect to a supported model host or install the models in its local cache."
        else:
            result["error"] = f"{type(exc).__name__}: processing failed. Check the engine installation, model, and server logs."
    result["processing_time_ms"] = round((time.perf_counter() - start) * 1000)
    return result


def edit_distance(reference, actual):
    previous = list(range(len(actual) + 1))
    for i, left in enumerate(reference, 1):
        current = [i]
        for j, right in enumerate(actual, 1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j-1] + (left != right)))
        previous = current
    return previous[-1]


def evaluate(result, reference):
    if reference.get("verified") is not True:
        return {"message": "Accuracy not measured: verified reference data required."}
    parsed = result["parsed"]
    if not parsed:
        return {"message": "Accuracy not measured: engine did not succeed."}
    metrics = {}
    text = reference.get("reference_text", "")
    reference_fields = reference.get("fields", {})
    exact, numeric = [], []
    numeric_fields = {"net_amount", "total_tax_amount", "total_amount", "cgst", "sgst", "igst"}
    for key, expected in reference_fields.items():
        if key not in parsed["data"]["fields"] or not isinstance(expected, str) or not expected.strip():
            continue
        actual = parsed["data"]["fields"][key]["value"]
        if key in numeric_fields:
            expected_number = number(expected)
            actual_number = number(actual)
            numeric.append(expected_number is not None and actual_number == expected_number)
        else:
            exact.append(actual.strip().casefold() == expected.strip().casefold())
    if numeric:
        metrics["numeric_accuracy"] = sum(numeric) / len(numeric)
    if exact:
        metrics["field_exact_match"] = sum(exact) / len(exact)
    expected_type = reference.get("invoice_type", "")
    if expected_type in ("PURCHASE", "SALE"):
        metrics["classification_accuracy"] = float(parsed["invoice_type"] == expected_type)
    expected_lines = reference.get("line_items")
    if isinstance(expected_lines, list) and expected_lines:
        actual_lines = parsed["data"]["line_items"]
        matches = 0
        for index, expected in enumerate(expected_lines):
            if not isinstance(expected, dict) or index >= len(actual_lines):
                continue
            checked = [(key, str(value).strip()) for key, value in expected.items()
                       if key in actual_lines[index] and str(value).strip()]
            def same(key, value):
                actual = actual_lines[index][key]["value"].strip()
                if key in ("quantity", "unit_price", "amount"):
                    expected_number = number(value)
                    return expected_number is not None and number(actual) == expected_number
                return actual.casefold() == value.casefold()
            if checked and all(same(key, value) for key, value in checked):
                matches += 1
        metrics["line_item_accuracy"] = matches / len(expected_lines)
    if text:
        actual = result["raw_text"]
        metrics["cer"] = edit_distance(text, actual) / len(text)
        words = text.split()
        if words:
            metrics["wer"] = edit_distance(words, actual.split()) / len(words)
    return metrics or {"message": "Accuracy not measured: enter at least one verified reference value."}
