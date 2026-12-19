"use strict";
const message = document.getElementById("message");
async function accountRequest(path, options = {}) {
  const response = await fetch(path, {credentials: "same-origin", ...options});
  const body = await response.json();
  if (!response.ok) throw new Error(body.detail || `Request failed (${response.status})`);
  return body;
}
async function loadTokens() {
  const rows = await accountRequest("/api/v2/recipient/tokens");
  const target = document.getElementById("tokens");
  target.replaceChildren();
  for (const item of rows) {
    const row = document.createElement("tr");
    for (const value of [item.name, item.expires_at, item.status]) {
      const cell = document.createElement("td"); cell.textContent = value; row.append(cell);
    }
    const cell = document.createElement("td");
    if (item.status === "active") {
      const button = document.createElement("button"); button.textContent = "Revoke";
      button.onclick = async () => {
        button.disabled = true;
        try { await accountRequest(`/api/v2/recipient/tokens/${encodeURIComponent(item.euid)}/revoke`, {method: "POST"}); await loadTokens(); }
        catch (error) { message.textContent = error.message; button.disabled = false; }
      };
      cell.append(button);
    }
    row.append(cell); target.append(row);
  }
}
document.getElementById("token-form").onsubmit = async (event) => {
  event.preventDefault();
  const form = event.currentTarget, button = form.querySelector("button"); button.disabled = true;
  const output = document.getElementById("new-token"); output.textContent = ""; output.hidden = true;
  try {
    const data = new FormData(form);
    const result = await accountRequest("/api/v2/recipient/tokens", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({name: data.get("name"), lifetime_days: Number(data.get("lifetime_days"))})});
    output.textContent = result.token; output.hidden = false;
    message.textContent = `Save this credential now. It expires ${result.expires_at}.`;
    await loadTokens();
  } catch (error) { message.textContent = error.message; }
  finally { button.disabled = false; }
};
loadTokens().catch(error => { message.textContent = error.message; });

const fontControls = document.getElementById("text-size");
const fontStatus = document.getElementById("font-message");
let fontOffset;
function showTextSize(preference) {
  fontOffset = preference.font_size_offset_px;
  document.getElementById("font-offset").textContent = (fontOffset > 0 ? "+" : "") + fontOffset + " px";
  document.documentElement.style.setProperty("--dayhoff-font-offset", fontOffset + "px");
}
fontControls.addEventListener("click", async event => {
  const button = event.target.closest("[data-step]");
  if (!button) return;
  fontControls.disabled = true;
  const next = button.dataset.step === "reset" ? 0 : fontOffset + Number(button.dataset.step);
  try {
    const preference = await accountRequest("/recipient/account", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({font_size_offset_px: next})
    });
    showTextSize(preference);
    fontStatus.textContent = "Text size saved.";
  } catch (error) {
    fontStatus.textContent = error.message;
  } finally {
    fontControls.disabled = false;
    button.focus();
  }
});
accountRequest("/recipient/account?view=appearance").then(preference => {
  showTextSize(preference);
  fontControls.disabled = false;
}).catch(error => { fontStatus.textContent = error.message; });
