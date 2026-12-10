import re
from decimal import Decimal, InvalidOperation

from pydantic import BaseModel, ConfigDict, Field


class ExtractedField(BaseModel):
    value: str = ""
    confidence: float | None = Field(default=None, ge=0, le=1)


class LineItem(BaseModel):
    description: ExtractedField = Field(default_factory=ExtractedField)
    quantity: ExtractedField = Field(default_factory=ExtractedField)
    unit_price: ExtractedField = Field(default_factory=ExtractedField)
    amount: ExtractedField = Field(default_factory=ExtractedField)
    hsn: ExtractedField = Field(default_factory=ExtractedField)


FIELD_NAMES = (
    "supplier_name", "supplier_address", "supplier_tax_id", "receiver_name",
    "receiver_tax_id", "invoice_id", "invoice_date", "due_date", "currency",
    "net_amount", "total_tax_amount", "total_amount", "cgst", "sgst", "igst",
)


class InvoiceData(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: dict[str, ExtractedField]
    line_items: list[LineItem] = Field(default_factory=list, max_length=1000)
    tax_mode: str = Field(default="general", pattern="^(general|gst)$")


class ReviewRequest(BaseModel):
    data: InvoiceData
    approve: bool = False


def number(value: str) -> Decimal | None:
    text = value.strip().replace(",", "")
    if not text:
        return None
    try:
        result = Decimal(text)
        return result if result.is_finite() else None
    except InvalidOperation:
        return None


def issues(data: InvoiceData) -> list[str]:
    warnings = []
    fields = data.fields
    for name in ("supplier_name", "invoice_id", "invoice_date", "currency", "total_amount"):
        if not fields.get(name, ExtractedField()).value.strip():
            warnings.append(f"{name.replace('_', ' ').title()} is required.")
    currency = fields.get("currency", ExtractedField()).value
    if currency and not re.fullmatch(r"[A-Z]{3}", currency):
        warnings.append("Currency must be a three-letter code, such as INR or USD.")
    for name in ("invoice_date", "due_date"):
        value = fields.get(name, ExtractedField()).value
        if value:
            from datetime import date
            try:
                date.fromisoformat(value)
            except ValueError:
                warnings.append(f"{name.replace('_', ' ').title()} must be YYYY-MM-DD.")
    amounts: dict[str, Decimal | None] = {}
    for name in ("net_amount", "total_tax_amount", "total_amount", "cgst", "sgst", "igst"):
        value = fields.get(name, ExtractedField()).value
        amounts[name] = number(value)
        if value.strip() and amounts[name] is None:
            warnings.append(f"{name.replace('_', ' ').title()} must be a finite number without a currency symbol.")
    net, tax, total = (amounts[name] for name in ("net_amount", "total_tax_amount", "total_amount"))
    if net is not None and total is not None:
        if tax is None:
            warnings.append("Enter total tax (0 for tax-free invoices) to reconcile the total.")
        elif abs(net + tax - total) > Decimal("0.02"):
            warnings.append("Subtotal + total tax does not match the invoice total (tolerance 0.02).")
    if data.tax_mode == "gst":
        for name in ("supplier_tax_id", "receiver_tax_id"):
            value = fields.get(name, ExtractedField()).value.strip()
            if value and not re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", value):
                warnings.append(f"{name.replace('_', ' ').title()} is not a valid GSTIN format.")
        components = [amounts[name] for name in ("cgst", "sgst", "igst")]
        if any(value is not None for value in components) and tax is not None:
            if abs(sum((value for value in components if value is not None), Decimal(0)) - tax) > Decimal("0.02"):
                warnings.append("CGST + SGST + IGST does not match total tax.")
        if not any(value is not None for value in components) and tax is not None and tax != 0:
            warnings.append("Verify the GST split: the Invoice Parser may not extract CGST, SGST and IGST.")
    for index, item in enumerate(data.line_items, 1):
        for name in ("quantity", "unit_price", "amount"):
            value = getattr(item, name).value
            if value.strip() and number(value) is None:
                warnings.append(f"Line {index} {name.replace('_', ' ')} must be a finite number.")
    return warnings


def normalize_document(document: dict) -> InvoiceData:
    fields = {name: ExtractedField() for name in FIELD_NAMES}
    lines = []

    def extract(entity: dict) -> ExtractedField:
        normalized = entity.get("normalizedValue", {})
        value = normalized.get("text") or entity.get("mentionText", "")
        money = normalized.get("moneyValue")
        if money is not None:
            value = str(Decimal(str(money.get("units", 0))) + Decimal(str(money.get("nanos", 0))) / Decimal(10**9))
        elif normalized.get("dateValue"):
            d = normalized["dateValue"]
            value = f"{d.get('year', 0):04d}-{d.get('month', 0):02d}-{d.get('day', 0):02d}"
        return ExtractedField(value=str(value), confidence=entity.get("confidence"))

    for entity in document.get("entities", []):
        kind = entity.get("type", "")
        if kind in fields:
            candidate = extract(entity)
            current = fields[kind]
            if not current.value or (candidate.confidence or 0) > (current.confidence or 0):
                fields[kind] = candidate
        elif kind == "line_item":
            item = LineItem()
            for prop in entity.get("properties", []):
                name = prop.get("type", "").removeprefix("line_item/")
                if name in LineItem.model_fields:
                    setattr(item, name, extract(prop))
            lines.append(item)
        money = entity.get("normalizedValue", {}).get("moneyValue", {})
        if not fields["currency"].value and money.get("currencyCode"):
            fields["currency"] = ExtractedField(value=money["currencyCode"], confidence=entity.get("confidence"))
    return InvoiceData(fields=fields, line_items=lines)
