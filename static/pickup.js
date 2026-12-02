(function () {
  "use strict";

  const form = document.getElementById("claim-form");
  const orderInput = document.getElementById("claim-order");
  const nameInput = document.getElementById("claim-name");
  const statusEl = document.getElementById("claim-status");
  const result = document.getElementById("claim-result");
  const hint = document.getElementById("claim-hint");

  function setStatus(text, kind) {
    statusEl.textContent = text || "";
    statusEl.className = "status" + (kind ? " " + kind : "");
  }

  function showClaim(data) {
    document.getElementById("cr-side").textContent = data.side_label;
    document.getElementById("cr-name").textContent = data.claimed_by;
    document.getElementById("cr-order").textContent = data.order_no;
    document.getElementById("cr-size").textContent = `${data.size.w} × ${data.size.h} px`;
    const download = document.getElementById("cr-download");
    const view = document.getElementById("cr-view");
    const tokenField = document.getElementById("cr-token");
    const absolute = new URL(data.download_url, window.location.origin).toString();
    download.href = data.download_url;
    view.href = data.download_url.replace(/\/download\.png/, "/view.png");
    tokenField.value = absolute;
    document.getElementById("cr-thumb").src = view.href;
    result.hidden = false;
    hint.hidden = true;
    setStatus(data.reused ? "已恢复此前的领取" : "领取成功", "ok");
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const orderNo = orderInput.value.trim().toUpperCase();
    const name = nameInput.value.trim();
    const sideEl = form.querySelector('input[name="side"]:checked');
    const side = sideEl ? sideEl.value : "";
    if (!orderNo || !name || !side) {
      setStatus("请填写单号、领取人并选择机位", "error");
      return;
    }
    setStatus("正在领取…");
    try {
      const body = new URLSearchParams({ order_no: orderNo, side, name });
      const response = await fetch("/pickup/claim", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body,
      });
      const data = await response.json();
      if (!response.ok || data.ok === false) {
        throw new Error(data.error || `领取失败 (${response.status})`);
      }
      showClaim(data);
    } catch (err) {
      setStatus(err.message, "error");
    }
  });

  document.querySelectorAll(".pick-order").forEach((button) => {
    button.addEventListener("click", () => {
      orderInput.value = button.dataset.order;
      orderInput.focus();
      setStatus("已填入单号，选择机位后领取");
    });
  });

  const preset = window.__PRESET_ORDER__;
  if (preset) {
    orderInput.value = preset;
    nameInput.focus();
  }
})();
