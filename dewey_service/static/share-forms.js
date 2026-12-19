(() => {
  "use strict";
  const encode = encodeURIComponent;
  const requests = new WeakMap();

  async function api(path, body, key) {
    const options = {credentials: "same-origin", redirect: "error"};
    if (body !== undefined) {
      options.method = "POST";
      options.headers = {"Content-Type": "application/json"};
      if (key) options.headers["Idempotency-Key"] = key;
      options.body = JSON.stringify(body);
    }
    const response = await fetch("/api/v1/" + path, options);
    const data = await response.json();
    if (!response.ok) throw Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail));
    return data;
  }

  function node(tag, text) {
    const element = document.createElement(tag);
    element.textContent = text;
    return element;
  }

  function link(path, text) {
    const item = node("a", text);
    item.href = path;
    return item;
  }

  // Retry with the original absolute expiry and key for each selection.
  // Keep successful members visible if a later member fails.
  async function create(form, path, body, hours) {
    const signature = JSON.stringify([path, body, hours]);
    if (!requests.has(form)) requests.set(form, new Map());
    const pending = requests.get(form);
    if (!pending.has(signature)) {
      if (hours !== undefined) body.expires_at = new Date(Date.now() + 3600000 * hours).toISOString();
      pending.set(signature, {body, key: crypto.randomUUID()});
    }
    const request = pending.get(signature);
    if (!request.receipt) request.receipt = await api(path, request.body, request.key);
    return request.receipt;
  }

  const split = value => value.split(",").map(item => item.trim()).filter(Boolean);
  const sharePath = id => "shares/" + encode(id);
  const access = id => api(sharePath(id) + "/access-package", {delivery_mode: "gateway"});
  const revoke = (id, revision) => api(sharePath(id) + "/revoke", {policy_revision: revision});

  function showShare(result, share) {
    const row = node("p", "Created ");
    row.append(link(share.web_path, share.share_euid), " · ", link(share.fetch_path, "Open files"));
    result.append(row);
  }

  function addRoot(root) {
    const label = root.root_uri + " · " + root.share_root_euid;
    document.querySelector("#share-roots").append(node("li", label));
    document.querySelector('[name="root"]').add(new Option(label, root.share_root_euid));
  }

  async function submit(form, action, email, result) {
    const fields = new FormData(form);
    const data = Object.fromEntries(fields);
    if (action === "root") {
      const root = await create(form, "share-roots", {
        root_uri: data.root_uri.trim(), name: data.name, purpose: data.purpose,
        owner_email: data.owner_email || null, allowed_delivery_modes: ["gateway"]
      });
      addRoot(root);
      result.textContent = "Registered " + root.share_root_euid;
    } else if (action === "create") {
      const mixed = data.target_kind === "mixed_set";
      const body = {
        name: data.name, purpose: data.purpose, target_kind: data.target_kind,
        allowed_users: split(data.allowed_users), allowed_domains: split(data.allowed_domains),
        delivery_modes: ["gateway"], read_mode: data.read_mode
      };
      if (data.expires_at) body.expires_at = new Date(data.expires_at).toISOString();
      if (mixed) body.targets = JSON.parse(data.targets);
      else body.target_euid = data.target_euid.trim();
      const path = mixed && data.root ? "share-roots/" + encode(data.root) + "/subsets" : "shares";
      showShare(result, await create(form, path, body));
    } else {
      const isSet = action === "personal-set";
      const ids = action === "download" ? [form.dataset.target] :
        fields.getAll(isSet ? "selected_artifact_set_euid" : "artifact_euids");
      const hours = action === "personal" ? Number(data.share_ttl_hours) : Number(data.share_duration_days) * 24;
      if (!ids.length) throw Error("Select at least one registered target.");
      if (!email || !hours) throw Error("Personal links require a verified email and a duration.");
      for (const id of new Set(ids)) {
        const share = await create(form, "shares", {
          target_euid: id, target_kind: isSet ? "artifact_set" : "artifact_object",
          name: "Download " + id, purpose: "download", allowed_users: [email], delivery_modes: ["gateway"]
        }, hours);
        showShare(result, share);
        if (action === "download") location.assign((await access(share.share_euid)).browser_path);
      }
    }
    requests.delete(form);
  }

  document.addEventListener("submit", async event => {
    const form = event.target;
    const button = event.submitter;
    const direct = button?.hasAttribute("data-create-links");
    const action = direct ? "personal" : form.dataset.shareForm;
    if (!action || event.defaultPrevented) return;
    event.preventDefault();
    if (form.dataset.submitting) return;
    form.dataset.submitting = "true";
    let result = form.nextElementSibling;
    if (!result?.hasAttribute("data-share-result")) {
      result = document.createElement("div");
      result.dataset.shareResult = "";
      result.setAttribute("role", "status");
      form.after(result);
    }
    result.replaceChildren();
    try {
      await submit(form, action, direct ? button.dataset.email : form.dataset.email, result);
    } catch (error) {
      result.append(node("p", error.message));
    } finally {
      delete form.dataset.submitting;
    }
  });

  const fileShares = document.querySelector("#file-shares");
  if (fileShares) {
    api("records/" + encode(fileShares.dataset.file) + "/shares?limit=20").then(data => {
      fileShares.replaceChildren(...data.items.map(shareRow));
      if (!data.items.length) fileShares.textContent = "No shares to display.";
    }).catch(error => {fileShares.textContent = error.message;});
  }
  const list = document.querySelector("#share-list");
  if (!list) return;
  const form = document.querySelector('[data-share-form="create"]');
  function toggleTargets() {
    const mixed = form.elements.target_kind.value === "mixed_set";
    form.querySelector("[data-single]").hidden = mixed;
    for (const field of form.querySelectorAll("[data-mixed]")) field.hidden = !mixed;
    form.elements.target_euid.required = !mixed;
    form.elements.targets.required = mixed;
  }
  form.elements.target_kind.onchange = toggleTargets;
  toggleTargets();
  api("share-roots?limit=500").then(data => data.items.forEach(addRoot))
    .catch(error => {document.querySelector("#root-status").textContent = error.message;});

  function shareRow(share) {
    const row = document.createElement("section");
    const heading = node("h3", share.name + " · ");
    heading.append(link(share.web_path, share.share_euid));
    const status = node("p", share.status + " · policy " + share.policy_revision);
    const result = node("pre", "");
    result.className = "json-pre";
    result.setAttribute("role", "status");
    row.append(heading, status);
    function action(label, operation) {
      const button = node("button", label);
      button.className = "button";
      button.onclick = async () => {
        button.disabled = true;
        try { await operation(); }
        catch (error) { result.textContent = error.message; }
        finally { button.disabled = false; }
      };
      row.append(button);
      return button;
    }
    action("Access package", async () => {
      const data = await access(share.share_euid);
      result.replaceChildren(link(data.browser_path, "Browse"), " · ",
        link(data.manifest_path, "Manifest"), " · ", link(data.archive_path, "Archive"));
    });
    if (share.can_manage) {
      action("Audit", async () => {
        result.textContent = JSON.stringify(await api(sharePath(share.share_euid) + "/audit"), null, 2);
      });
      if (share.status === "active") {
        const button = action("Revoke", async () => {
          if (!confirm("Revoke " + share.share_euid + "?")) return;
          const receipt = await revoke(share.share_euid, share.policy_revision);
          status.textContent = receipt.status + " · policy " + receipt.policy_revision;
          result.replaceChildren();
          button.remove();
        });
      }
    }
    row.append(result);
    return row;
  }

  const previous = document.querySelector("#previous-shares");
  const next = document.querySelector("#next-shares");
  async function showPage(page) {
    previous.disabled = next.disabled = true;
    try {
      const data = await api("registry/shares?page=" + page + "&page_size=25");
      list.replaceChildren(...data.items.map(shareRow));
      if (!data.items.length) list.textContent = "No shares to display.";
      previous.disabled = page === 1;
      next.disabled = !data.has_more;
      previous.onclick = () => showPage(page - 1);
      next.onclick = () => showPage(page + 1);
    } catch (error) {
      list.textContent = error.message;
    }
  }
  showPage(1);
})();
