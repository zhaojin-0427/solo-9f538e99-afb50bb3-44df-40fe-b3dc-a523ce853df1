(function () {
  "use strict";

  const form = document.getElementById("config-form");
  const statusEl = document.getElementById("form-status");
  const previewImg = document.getElementById("preview-img");
  const previewEmpty = document.getElementById("preview-empty");
  const previewDims = document.getElementById("preview-dims");
  const previewUnlit = document.getElementById("preview-unlit");
  const btnPreview = document.getElementById("btn-preview");
  const btnDraft = document.getElementById("btn-save-draft");
  const btnIssue = document.getElementById("btn-issue");
  const issueResult = document.getElementById("issue-result");
  const probeOut = document.getElementById("probe-out");
  const probeX = document.getElementById("probe-x");
  const probeY = document.getElementById("probe-y");
  const btnProbe = document.getElementById("btn-probe");

  let lastDigest = null;
  let lastStats = null;
  let busy = false;

  function setStatus(text, kind) {
    statusEl.textContent = text || "";
    statusEl.className = "status" + (kind ? " " + kind : "");
  }

  function updateIssueEnabled() {
    btnIssue.disabled = busy || !lastDigest;
  }

  function readNumber(name) {
    const el = form.elements.namedItem(name);
    return el ? el.value.trim() : "";
  }

  function collect() {
    const payload = {};
    const numeric = [
      "screen_w", "screen_h",
      "left_x", "left_y", "left_w", "left_h",
      "right_x", "right_y", "right_w", "right_h",
      "left_mask_x", "left_mask_y", "left_mask_w", "left_mask_h",
      "right_mask_x", "right_mask_y", "right_mask_w", "right_mask_h",
    ];
    for (const key of numeric) payload[key] = readNumber(key);
    const lm = form.elements.namedItem("left_mask_enabled");
    const rm = form.elements.namedItem("right_mask_enabled");
    payload.left_mask_enabled = !!(lm && lm.checked);
    payload.right_mask_enabled = !!(rm && rm.checked);
    payload.title = readNumber("title");
    return payload;
  }

  function applyForm(values) {
    if (!values) return;
    for (const [key, value] of Object.entries(values)) {
      const el = form.elements.namedItem(key);
      if (!el) continue;
      if (el.type === "checkbox") el.checked = !!value;
      else if (typeof value === "boolean") el.checked = value;
      else if (value !== null && value !== undefined) el.value = value;
    }
    syncMaskFields();
  }

  function syncMaskFields() {
    for (const side of ["left", "right"]) {
      const checkbox = form.elements.namedItem(side + "_mask_enabled");
      const fields = document.querySelector(`[data-mask-fields="${side}"]`);
      if (!fields) continue;
      const on = !!(checkbox && checkbox.checked);
      fields.classList.toggle("on", on);
      fields.querySelectorAll("input").forEach((input) => {
        input.disabled = !on;
      });
    }
  }

  function invalidatePreview(message) {
    lastDigest = null;
    updateIssueEnabled();
    if (message) setStatus(message, "error");
  }

  form.addEventListener("input", () => {
    invalidatePreview("配置已修改，请重新预览");
    issueResult.hidden = true;
  });
  form.addEventListener("change", (event) => {
    if (event.target.matches("[data-mask]")) syncMaskFields();
    invalidatePreview("配置已修改，请重新预览");
    issueResult.hidden = true;
  });
  form.addEventListener("submit", (e) => e.preventDefault());

  async function postJSON(url, body, method) {
    const response = await fetch(url, {
      method: method || "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    let data = null;
    try { data = await response.json(); } catch (_) { data = null; }
    if (!response.ok || !data || data.ok === false) {
      const message = (data && data.error) || `请求失败 (${response.status})`;
      throw new Error(message);
    }
    return data;
  }

  async function doPreview(options) {
    if (busy) return;
    busy = true;
    btnPreview.disabled = true;
    btnIssue.disabled = true;
    setStatus("正在渲染预览…");
    try {
      const data = await postJSON("/api/preview", { form: collect() });
      previewImg.src = data.image;
      previewImg.hidden = false;
      previewEmpty.hidden = true;
      lastDigest = data.digest;
      lastStats = data.stats;
      previewDims.textContent = `${data.form.screen_w} × ${data.form.screen_h} px`;
      previewUnlit.textContent = `未覆盖 ${data.stats.unlit_pixels.toLocaleString()} px`;
      probeX.max = String(data.form.screen_w - 1);
      probeY.max = String(data.form.screen_h - 1);
      setStatus("预览已更新，可以签发", "ok");
      if (options && options.scrollIntoView) {
        previewImg.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }
    } catch (err) {
      setStatus(err.message, "error");
    } finally {
      busy = false;
      btnPreview.disabled = false;
      updateIssueEnabled();
    }
  }

  btnPreview.addEventListener("click", () => doPreview({ scrollIntoView: false }));

  btnDraft.addEventListener("click", async () => {
    try {
      await postJSON("/api/draft", { form: collect() }, "PUT");
      setStatus("草稿已保存", "ok");
    } catch (err) {
      setStatus(err.message, "error");
    }
  });

  btnIssue.addEventListener("click", async () => {
    if (!lastDigest || busy) return;
    busy = true;
    updateIssueEnabled();
    setStatus("正在签发并写入数据库…");
    try {
      const data = await postJSON("/api/jobs", {
        form: collect(),
        preview_digest: lastDigest,
      });
      setStatus(`已签发 ${data.order_no}`, "ok");
      document.getElementById("issue-order").textContent = data.order_no;
      document.getElementById("issue-rev").textContent = data.revision;
      const link = document.getElementById("issue-link");
      link.href = data.claim_url;
      issueResult.hidden = false;
      issueResult.scrollIntoView({ block: "nearest", behavior: "smooth" });
    } catch (err) {
      setStatus(err.message, "error");
      lastDigest = null;
    } finally {
      busy = false;
      updateIssueEnabled();
    }
  });

  async function probe(x, y) {
    if (!Number.isInteger(x) || !Number.isInteger(y)) return;
    probeX.value = String(x);
    probeY.value = String(y);
    try {
      const data = await postJSON("/api/sample", { form: collect(), x, y });
      const cls = (v) => (v === 0 ? "lv-zero" : v === 255 ? "" : "");
      let text = `(${data.x}, ${data.y}) `;
      if (!data.on_screen) {
        text += "在幕面之外";
      } else {
        text += `左机 <b class="${cls(data.left)}">${data.left}</b>`;
        text += ` · 右机 <b class="${cls(data.right)}">${data.right}</b>`;
        text += ` · 合计 ${data.left + data.right}`;
        if (!data.lit) text += " · 两机都不亮";
      }
      probeOut.innerHTML = text;
    } catch (err) {
      probeOut.textContent = err.message;
    }
  }

  btnProbe.addEventListener("click", () => {
    probe(parseInt(probeX.value, 10), parseInt(probeY.value, 10));
  });

  previewImg.addEventListener("click", (event) => {
    const rect = previewImg.getBoundingClientRect();
    const fx = (event.clientX - rect.left) / rect.width;
    const fy = (event.clientY - rect.top) / rect.height;
    const width = previewImg.naturalWidth;
    const height = previewImg.naturalHeight;
    const x = Math.min(width - 1, Math.max(0, Math.floor(fx * width)));
    const y = Math.min(height - 1, Math.max(0, Math.floor(fy * height)));
    probe(x, y);
  });

  // Restore saved draft on load.
  const draft = window.__DRAFT__ || {};
  if (Object.keys(draft).length) {
    applyForm(draft);
    setStatus("已载入上次保存的草稿，预览后可签发");
    doPreview({ scrollIntoView: false });
  } else {
    syncMaskFields();
  }
})();
