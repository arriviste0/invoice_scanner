"use strict";

const localEngines = ["paddleocr", "tesseract", "easyocr", "local_vision"];
const engineLabels = {
  google: "Google Document AI", paddleocr: "PaddleOCR", tesseract: "Tesseract",
  easyocr: "EasyOCR", local_vision: "Local Vision AI",
};
const preprocessingOptions = ["deskew", "denoise", "contrast", "resize", "grayscale", "threshold"];
let comparisonResults = [], comparisonFile = null, comparisonUrl = null, evaluatedReference = null;

for (const engine of localEngines) {
  const group = node("fieldset");
  group.append(node("legend", engineLabels[engine]));
  for (const option of preprocessingOptions) {
    const label = node("label"), input = node("input");
    input.type = "checkbox"; input.dataset.engine = engine; input.value = option;
    label.append(input, document.createTextNode(` ${option} `)); group.append(label);
  }
  $("preprocessing").append(group);
}
document.querySelectorAll('input[name="engine"]').forEach((input) => {
  input.onchange = () => {
    $("consent-label").hidden = !["google", "all"].includes(input.value);
    if ($("consent-label").hidden) $("consent").checked = false;
  };
});

async function startComparison(choice, file) {
  if (choice === "all" && !confirm("Compare All will send this invoice to Google Document AI and may incur charges. Continue?")) return;
  const engines = choice === "all" ? ["google", ...localEngines] : choice === "free" ? localEngines : [choice];
  comparisonResults = []; comparisonFile = file; evaluatedReference = null;
  if (comparisonUrl) URL.revokeObjectURL(comparisonUrl);
  comparisonUrl = URL.createObjectURL(file);
  $("comparison-original").replaceChildren();
  const original = node(file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf") ? "iframe" : "img");
  original.src = comparisonUrl;
  if (original.tagName === "IMG") original.alt = "Original invoice";
  else original.title = "Original invoice";
  $("comparison-original").append(original);
  $("comparison-results").replaceChildren();
  $("reference-verified").checked = false;
  $("evaluation-error").hidden = true;
  $("upload-dialog").close(); $("comparison-dialog").showModal(); setBusy(true);
  try {
    for (const engine of engines) {
      $("comparison-progress").textContent = `Processing ${engineLabels[engine]} (${comparisonResults.length + 1}/${engines.length})...`;
      const options = Array.from(document.querySelectorAll(`#preprocessing input[data-engine="${engine}"]:checked`), (input) => input.value);
      const body = new FormData();
      body.append("file", file); body.append("engine", engine); body.append("options", JSON.stringify(options));
      body.append("allow_google", engine === "google" ? "true" : "false");
      try {
        comparisonResults.push(await api("/api/ocr/compare", { method: "POST", body }));
      } catch (error) {
        comparisonResults.push({ engine, status: "error", error: error.message, processing_time_ms: 0, raw_text: "", text_blocks: [], pages: [], parsed: null });
      }
      renderComparison();
    }
    $("comparison-progress").textContent = "Comparison complete. No invoice or business record has been changed.";
  } finally { setBusy(false); }
}

function details(title, value) {
  const section = node("details"), summary = node("summary", title), pre = node("pre");
  pre.textContent = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  section.append(summary, pre); return section;
}

function renderComparison() {
  $("comparison-results").replaceChildren();
  for (const result of comparisonResults) {
    const card = node("section", undefined, "comparison-card");
    card.append(node("h3", engineLabels[result.engine]), node("p", `${result.status} · ${result.processing_time_ms} ms`),
      node("p", result.engine === "google" ? "Paid estimate: $0.10 per document up to 10 pages; not actual billing." : "No per-page API fee; local computing costs apply.", "muted small"));
    if (result.error) card.append(node("p", result.error, "error"));
    if (result.parsed) {
      const missing = Object.entries(result.parsed.data.fields).filter(([, value]) => !value.value).map(([name]) => name);
      const conflicts = Object.entries(result.parsed.data.fields).filter(([name, value]) => value.value && comparisonResults.some((other) =>
        other !== result && other.parsed?.data.fields[name]?.value && other.parsed.data.fields[name].value !== value.value)).map(([name]) => name);
      card.append(node("p", `Missing: ${missing.join(", ") || "none"}`, "muted small"),
        node("p", `Conflicting: ${conflicts.join(", ") || "none detected"}`, "muted small"),
        details("Page breakdown", result.pages.map(({page, width, height}) => ({page, width, height}))),
        details("Common parsed invoice", result.parsed), details("Raw text", result.raw_text),
        details("Text blocks and boxes (per page)", result.text_blocks),
        details("Native output", result.native_fields ?? "Not available"),
        details("Accuracy", result.metrics ?? "Accuracy not measured: verified reference data required."));
      for (const page of result.pages) {
        if (page.processed_preview) {
          const section = node("details"); section.append(node("summary", `Processed preview: page ${page.page}`));
          const image = node("img"); image.alt = `Processed page ${page.page}`;
          image.src = `data:image/png;base64,${page.processed_preview}`; section.append(image); card.append(section);
        }
      }
      const use = node("button", "Create draft from this result", "secondary");
      use.onclick = () => createComparisonDraft(result);
      card.append(use);
    }
    $("comparison-results").append(card);
  }
}

async function createComparisonDraft(result) {
  const body = new FormData(); body.append("file", comparisonFile); body.append("engine", result.engine);
  body.append("data", JSON.stringify(result.parsed.data));
  body.append("raw", JSON.stringify(result.engine === "google" ? result.native_fields :
    { engine: result.engine, raw_text: result.raw_text, native_fields: result.native_fields }));
  setBusy(true);
  try {
    const invoice = await api("/api/ocr/draft", { method: "POST", body });
    $("comparison-dialog").close();
    await refresh(); openReview(invoice);
    notify("Draft created. Review and correct every field before approval.");
  } catch (error) { $("comparison-progress").textContent = error.message; }
  finally { setBusy(false); }
}

$("evaluate-comparison").onclick = async () => {
  $("evaluation-error").hidden = true;
  try {
    const reference = JSON.parse($("reference").value);
    reference.verified = $("reference-verified").checked;
    const results = comparisonResults.map(({ raw_text, parsed }) => ({ raw_text, parsed }));
    const metrics = await api("/api/ocr/evaluate", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ results, reference }),
    });
    metrics.forEach((value, index) => { comparisonResults[index].metrics = value; });
    evaluatedReference = reference.verified ? reference : null;
    renderComparison();
  } catch (error) { showError("evaluation-error", error); }
};
function comparisonPayload() {
  const results = comparisonResults.map((result) => ({ ...result, pages: result.pages.map(({ processed_preview, ...page }) => page) }));
  return { timestamp: new Date().toISOString(), results, verified_reference: evaluatedReference };
}
function clearEvaluation() {
  evaluatedReference = null;
  comparisonResults.forEach((result) => { delete result.metrics; });
  renderComparison();
}
$("reference").addEventListener("input", clearEvaluation);
$("reference-verified").addEventListener("change", clearEvaluation);
$("download-comparison").onclick = () => {
  const blob = new Blob([JSON.stringify(comparisonPayload(), null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob), link = node("a");
  link.href = url; link.download = "ocr-comparison.json"; link.click(); URL.revokeObjectURL(url);
};
$("save-comparison").onclick = async () => {
  try {
    const saved = await api("/api/ocr/comparisons", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(comparisonPayload()),
    });
    $("comparison-progress").textContent = `Saved ${saved.filename} in ${saved.directory}. This contains sensitive invoice data.`;
  } catch (error) { $("comparison-progress").textContent = error.message; }
};
$("close-comparison").onclick = () => { if (!busy) $("comparison-dialog").close(); };
$("comparison-dialog").addEventListener("cancel", (event) => { if (busy) event.preventDefault(); });
