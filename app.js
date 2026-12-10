"use strict";
const $ = (id) => document.getElementById(id);
const labels = {
  supplier_name: "Supplier name", supplier_address: "Supplier address", supplier_tax_id: "Supplier tax ID / GSTIN",
  receiver_name: "Buyer name", receiver_tax_id: "Buyer tax ID / GSTIN", invoice_id: "Invoice number",
  invoice_date: "Invoice date", due_date: "Due date", currency: "Currency",
  net_amount: "Subtotal", total_tax_amount: "Total tax", total_amount: "Invoice total",
  cgst: "CGST", sgst: "SGST", igst: "IGST",
};
let invoices = [], filter = "all", current = null, selectedFile = null, busy = false, dirty = false;

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}
async function api(url, options = {}) {
  const response = await fetch(url, options);
  if (!response.ok) {
    const payload = await response.json();
    const detail = payload.detail;
    throw new Error(typeof detail === "string" ? detail :
      detail?.message ? [detail.message, ...(detail.issues || [])].join(" ") : JSON.stringify(detail));
  }
  return response.json();
}
function showError(id, error) {
  $(id).textContent = error.message;
  $(id).hidden = false;
}
function notify(text) {
  $("message").textContent = text;
  $("message").className = "";
  $("message").hidden = false;
}
async function refresh() {
  invoices = await api("/api/invoices");
  renderList();
}
function renderList() {
  $("total-count").textContent = invoices.length;
  $("nav-count").textContent = invoices.length;
  $("draft-count").textContent = invoices.filter((i) => i.status === "draft").length;
  $("approved-count").textContent = invoices.filter((i) => i.status === "approved").length;
  const search = $("search").value.toLowerCase();
  const rows = invoices.filter((i) => (filter === "all" || i.status === filter) &&
    [i.filename, i.data.fields.supplier_name.value, i.data.fields.invoice_id.value].join(" ").toLowerCase().includes(search));
  $("invoice-list").replaceChildren();
  $("empty").hidden = invoices.length > 0;
  for (const invoice of rows) {
    const row = node("tr");
    const supplier = node("td");
    supplier.append(node("strong", invoice.data.fields.supplier_name.value || "Supplier not extracted"),
      node("small", invoice.source === "demo" ? "DEMO - not AI extracted" : invoice.filename));
    row.append(supplier, node("td", invoice.data.fields.invoice_id.value || "--"),
      node("td", invoice.data.fields.invoice_date.value || "--"),
      node("td", `${invoice.data.fields.currency.value} ${invoice.data.fields.total_amount.value || "--"}`));
    const status = node("td");
    status.append(node("span", invoice.status === "approved" ? "Approved" : "Awaiting review", `badge ${invoice.status}`));
    const action = node("td"), button = node("button", "Review →", "secondary");
    button.onclick = () => openReview(invoice);
    action.append(button);
    row.append(status, action);
    $("invoice-list").append(row);
  }
  if (!rows.length && invoices.length) {
    const row = node("tr"), cell = node("td", "No documents match your filter.");
    cell.colSpan = 6; row.append(cell); $("invoice-list").append(row);
  }
}
function uploadDialog() {
  $("upload-error").hidden = true;
  $("upload-dialog").showModal();
}
function chooseFile(file) {
  selectedFile = file;
  $("file-label").textContent = file ? file.name : "Choose a file or drop it here";
}
function setBusy(value) {
  busy = value;
  for (const id of ["extract-button", "save-button", "approve-button", "close-upload", "close-review"]) $(id).disabled = value;
}
async function extract() {
  $("upload-error").hidden = true;
  if (!selectedFile) return showError("upload-error", new Error("Choose an invoice first."));
  const engine = document.querySelector('input[name="engine"]:checked').value;
  if ((engine === "google" || engine === "all") && !$("consent").checked) return showError("upload-error", new Error("Confirm consent to Google Cloud processing."));
  if (selectedFile.size > 20 * 1024 * 1024) return showError("upload-error", new Error("Maximum upload size is 20 MB."));
  if (engine !== "google") return startComparison(engine, selectedFile);
  const body = new FormData(); body.append("file", selectedFile);
  setBusy(true); $("extract-button").textContent = "Extracting with Document AI...";
  try {
    const invoice = await api("/api/invoices", { method: "POST", body });
    $("upload-dialog").close();
    chooseFile(null); $("file").value = ""; $("camera").value = ""; $("consent").checked = false;
    await refresh(); openReview(invoice);
    notify("Extraction complete. Review every field against the original before approving.");
  } catch (error) { showError("upload-error", error); }
  finally { setBusy(false); $("extract-button").textContent = "Process invoice"; }
}
function confidence(field) {
  return field.confidence === null ? (field.value ? "No confidence available" : "Not extracted") :
    `${Math.round(field.confidence * 100)}% ${current?.source === "demo" ? "sample" : "AI"}`;
}
function inputFor(field) {
  const input = node("input");
  input.value = field.value;
  input.maxLength = 10000;
  input.className = field.confidence !== null && field.confidence < 0.85 ? "low" : "";
  input.addEventListener("input", markDirty);
  return input;
}
function markDirty() {
  dirty = true;
  $("export-json").hidden = true; $("export-csv").hidden = true;
  $("save-status").textContent = "Unsaved changes - save or approve to keep them.";
  $("review-issues").textContent = "Changes pending. Save or approve to revalidate the invoice.";
  $("review-issues").className = "validation";
}
function addLine(item = null) {
  const row = node("tr");
  for (const name of ["description", "quantity", "unit_price", "amount", "hsn"]) {
    const cell = node("td"), field = item?.[name] || { value: "", confidence: null }, input = inputFor(field);
    input.dataset.field = name;
    input.dataset.confidence = field.confidence === null ? "" : String(field.confidence);
    input.setAttribute("aria-label", `Line ${$("line-items").children.length + 1} ${name}`);
    cell.append(input); row.append(cell);
  }
  const cell = node("td"), remove = node("button", "×", "icon-button");
  remove.setAttribute("aria-label", "Remove line item");
  remove.onclick = () => { row.remove(); markDirty(); };
  cell.append(remove); row.append(cell); $("line-items").append(row);
}
function openReview(invoice) {
  current = structuredClone(invoice); dirty = false;
  $("review-title").textContent = invoice.data.fields.invoice_id.value || invoice.filename;
  $("review-source").textContent = invoice.source === "demo"
    ? "DEMO: synthetic sample data. No invoice was sent to Google or extracted by AI."
    : `Extracted with ${invoice.source === "document_ai" ? "Google Document AI" : invoice.source}. Results may be incomplete or incorrect; your approval is required.`;
  $("review-source").className = invoice.source === "demo" ? "banner warning" : "banner";
  $("tax-mode").value = invoice.data.tax_mode;
  $("fields").replaceChildren();
  for (const [name, label] of Object.entries(labels)) {
    const field = invoice.data.fields[name], container = node("div", undefined, "field");
    const caption = node("label", label);
    caption.htmlFor = `field-${name}`;
    caption.append(node("span", confidence(field), `confidence ${field.confidence !== null && field.confidence < 0.85 ? "low" : ""}`));
    const input = inputFor(field); input.id = `field-${name}`;
    if (name.endsWith("_date")) input.placeholder = "YYYY-MM-DD";
    if (name === "currency") input.placeholder = "INR / USD / EUR";
    container.append(caption, input); $("fields").append(container);
  }
  $("line-items").replaceChildren(); invoice.data.line_items.forEach(addLine);
  const url = `/api/invoices/${invoice.id}/document`;
  $("original-link").href = url; $("document-preview").replaceChildren();
  if (invoice.mime === "application/pdf") {
    const frame = node("iframe"); frame.src = url; frame.title = "Original invoice PDF"; $("document-preview").append(frame);
  } else {
    const image = node("img"); image.src = url; image.alt = "Original invoice"; $("document-preview").append(image);
  }
  $("review-error").hidden = true;
  updateReviewState(invoice);
  updateTaxVisibility();
  if (!$("review-dialog").open) $("review-dialog").showModal();
}
function updateTaxVisibility() {
  for (const name of ["cgst", "sgst", "igst"]) $(`field-${name}`).parentElement.hidden = $("tax-mode").value !== "gst";
}
function updateReviewState(invoice) {
  const box = $("review-issues"); box.replaceChildren();
  box.className = invoice.issues.length ? "validation" : "validation good";
  if (invoice.issues.length) {
    box.append(node("strong", "Needs your attention"));
    const list = node("ul"); invoice.issues.forEach((issue) => list.append(node("li", issue))); box.append(list);
  } else box.textContent = "Required fields and available totals pass validation. Compare all details with the original.";
  const approved = invoice.status === "approved";
  $("save-status").textContent = approved ? "Approved · saved locally" : "Draft · saved locally";
  for (const format of ["json", "csv"]) {
    $(`export-${format}`).hidden = !approved;
    $(`export-${format}`).href = `/api/invoices/${invoice.id}/export?format=${format}`;
    $(`export-${format}`).setAttribute("download", "");
  }
}
function collect() {
  const data = structuredClone(current.data);
  for (const name of Object.keys(labels)) data.fields[name].value = $(`field-${name}`).value.trim();
  data.tax_mode = $("tax-mode").value;
  data.line_items = Array.from($("line-items").children).map((row) => {
    const item = {};
    row.querySelectorAll("input").forEach((input) => {
      item[input.dataset.field] = { value: input.value.trim(), confidence: input.dataset.confidence === "" ? null : Number(input.dataset.confidence) };
    });
    return item;
  });
  return data;
}
async function save(approve) {
  $("review-error").hidden = true; setBusy(true);
  try {
    const invoice = await api(`/api/invoices/${current.id}`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ data: collect(), approve }),
    });
    current = invoice; dirty = false; updateReviewState(invoice); await refresh();
    notify(approve ? "Invoice approved. JSON and CSV exports are ready." : "Draft saved. Review it again whenever you're ready.");
  } catch (error) { showError("review-error", error); }
  finally { setBusy(false); }
}
function closeReview() {
  if (!busy && (!dirty || confirm("Discard unsaved changes?"))) $("review-dialog").close();
}
$("upload-button").onclick = uploadDialog; $("empty-upload").onclick = uploadDialog;
$("close-upload").onclick = () => { if (!busy) $("upload-dialog").close(); };
$("file").onchange = (event) => chooseFile(event.target.files[0]);
$("camera").onchange = (event) => chooseFile(event.target.files[0]);
$("extract-button").onclick = extract;
$("drop-zone").ondragover = (event) => { event.preventDefault(); $("drop-zone").classList.add("dragover"); };
$("drop-zone").ondragleave = () => $("drop-zone").classList.remove("dragover");
$("drop-zone").ondrop = (event) => { event.preventDefault(); $("drop-zone").classList.remove("dragover"); chooseFile(event.dataTransfer.files[0]); };
$("close-review").onclick = closeReview;
$("review-dialog").addEventListener("cancel", (event) => { event.preventDefault(); closeReview(); });
$("upload-dialog").addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
$("save-button").onclick = () => save(false); $("approve-button").onclick = () => save(true);
$("add-line").onclick = () => { addLine(); markDirty(); };
$("tax-mode").onchange = () => { updateTaxVisibility(); markDirty(); };
$("search").oninput = renderList;
document.querySelectorAll("[data-filter]").forEach((button) => {
  button.onclick = () => {
    filter = button.dataset.filter;
    document.querySelectorAll("[data-filter]").forEach((b) => b.classList.toggle("selected", b === button));
    renderList();
  };
});
$("all-documents").onclick = () => { $("search").value = ""; document.querySelector('[data-filter="all"]').click(); };
document.addEventListener("keydown", (event) => {
  if (event.ctrlKey && event.key === "s" && $("review-dialog").open) { event.preventDefault(); if (!busy) save(false); }
});
async function init() {
  try {
    const config = await api("/api/config");
    $("config-banner").textContent = config.configured
      ? "Google Document AI configured. Credentials and processor access are checked on your first upload."
      : "Cloud setup needed for Google Document AI. Local OCR engines can be configured separately.";
    $("config-banner").classList.toggle("warning", !config.configured);
    await refresh();
  } catch (error) { showError("message", error); $("message").className = "error"; }
}
init();
