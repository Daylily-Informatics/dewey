/* Progressive, same-origin client for the public Dewey EUID API. */
"use strict";
(() => {
  const $ = (s, root = document) => root.querySelector(s);
  const content = $("#content"), dialog = $("#editor"), editor = $("#editor-body");
  const section = document.body.dataset.section, euid = document.body.dataset.euid;
  const admin = document.body.dataset.admin === "true", writable = document.body.dataset.writable === "true";
  const internal = document.body.dataset.internal === "true";
  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const enc = encodeURIComponent, json = value => esc(JSON.stringify(value, null, 2));
  const params = () => new URLSearchParams(location.search);
  const split = value => value.split(/[\n,]/).map(v => v.trim()).filter(Boolean);
  let selected = new Set(), storageSelected = new Map(), current = null, listing = [];
  let generation = 0, refreshNext = false, libraryQuery = null, loadedStorage = null, storageLoading = false;
  const readControllers = new Set(), inFlightReads = new Map();
  let noticeTimer;
  function notice(message, error = false) { clearTimeout(noticeTimer); const n = $("#notice"); n.hidden = false; n.className = error ? "error" : ""; n.textContent = message; if (!error) noticeTimer = setTimeout(() => { n.hidden = true; }, 10000); }
  async function api(path, method = "GET", body, headers = {}) {
    const read = method === "GET" || (method === "POST" && ["/api/v1/registry/search", "/api/v1/registry/search/counts", "/api/v1/literature/search"].includes(path));
    const startedGeneration = generation, key = JSON.stringify([generation, path, method, body]);
    if (read && inFlightReads.has(key)) return inFlightReads.get(key);
    const controller = read ? new AbortController() : null;
    if (controller) readControllers.add(controller);
    const pending = (async () => {
      const options = {method, credentials: "same-origin", redirect: "error", headers: {...headers}};
      if (controller) options.signal = controller.signal;
      if (body !== undefined) { options.body = JSON.stringify(body); options.headers["Content-Type"] = "application/json"; }
      if (["POST", "DELETE"].includes(method) && !read && !options.headers["Idempotency-Key"]) options.headers["Idempotency-Key"] = crypto.randomUUID();
      const response = await fetch(path, options);
      const data = await response.json().catch(() => ({detail: `Dewey returned HTTP ${response.status}`}));
      if (read && startedGeneration !== generation) throw new DOMException("Superseded navigation", "AbortError");
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail || data));
      return data;
    })();
    if (read) inFlightReads.set(key, pending);
    try { return await pending; } finally { readControllers.delete(controller); if (read) inFlightReads.delete(key); }
  }
  function action(label, name, value = "", cls = "") { return `<button type="button" class="${cls}" data-action="${name}" data-value="${esc(value)}">${esc(label)}</button>`; }
  const badge = value => `<span class="badge">${esc(value)}</span>`;
  const bytes = value => value == null ? "—" : new Intl.NumberFormat(undefined, {notation:"compact",maximumFractionDigits:1}).format(value) + " B";
  const date = value => value ? new Date(value).toLocaleDateString() : "—";
  let storageSort = {key: null, direction: "ascending"}, storageFilter = "";
  let fieldSequence = 0;
  function field(name, label, value = "", type = "text", hint = "") { const id = `f-${name}-${++fieldSequence}`; return `<div class="field"><label for="${id}">${label}</label><input id="${id}" name="${name}" type="${type}" value="${esc(value)}">${hint ? `<small>${hint}</small>` : ""}</div>`; }
  function area(name, label, value = "", hint = "") { const id = `f-${name}-${++fieldSequence}`; return `<div class="field"><label for="${id}">${label}</label><textarea id="${id}" name="${name}">${esc(value)}</textarea>${hint ? `<small>${hint}</small>` : ""}</div>`; }
  const values = form => Object.fromEntries(new FormData(form));
  function modal(html) { editor.innerHTML = html; if (!dialog.open) dialog.showModal(); }
  function navigate(changes) { const p = params(); for (const [key, value] of Object.entries(changes)) { if (value == null || value === "") p.delete(key); else p.set(key, value); } history.pushState({}, "", `${location.pathname}?${p}`); return render(); }
  function table(rows, headings) { return `<div class="panel table-panel"><table><thead><tr>${headings.map(h => `<th>${h}</th>`).join("")}</tr></thead><tbody>${rows || `<tr><td colspan="${headings.length}" class="empty">No matching items.</td></tr>`}</tbody></table></div>`; }
  const fsxLabels = {
    immediate: "Immediate access required",
    restore_allowed: "Restore delay acceptable",
    unreviewed: "Unreviewed",
  };
  function fsxOptions(selected, emptyLabel, allowUnreviewed) {
    const options = [["", emptyLabel], ...Object.entries(fsxLabels)];
    return options.filter(([value]) => allowUnreviewed || value !== "unreviewed")
      .map(([value, label]) => `<option value="${value}" ${value === selected ? "selected" : ""}>${esc(label)}</option>`)
      .join("");
  }
  function recordRows(items, select = true, showRun = false, showFsx = false) { return items.map(item => {
    const id = item.euid || item.artifact_euid || item.artifact_set_euid, kind = item.kind || item.storage_kind || "set";
    const path = item.record_type === "share" ? "/shares/" : "/records/";
    if(kind === "share") {
      const status=item.status === "active" && item.expires_at && new Date(item.expires_at) <= new Date() ? "expired" : item.status;
      const recipients=[...(item.allowed_users||[]),...(item.allowed_domains||[]),...(item.allowed_groups||[])];
      return `<tr><td><a class="name" href="${path}${enc(id)}">${esc(item.name||id)}</a><span class="sub mono">${esc(id)}</span></td><td>${esc(item.audience||"—")}<span class="sub">${esc(recipients.join(", "))}</span></td><td>${badge(status)}</td><td>${date(item.expires_at)}</td><td>${esc(item.owner_email||"—")}</td><td>${date(item.last_accessed_at)}</td></tr>`;
    }
    if(section === "Sets") return `<tr><td><a class="name" href="${path}${enc(id)}">${esc(item.name||item.label||id)}</a><span class="sub mono">${esc(id)}</span></td><td>${esc(item.member_count)}</td><td>${date(item.created_at)}</td></tr>`;
    const run = showRun ? `<td>${esc(item.run_started_at || "—")}<span class="sub">${esc(item.run_finished_at || "—")}</span></td>` : "";
    const fsx = showFsx ? `<td>${esc(fsxLabels[item.fsx_access?.effective] || "—")}</td>` : "";
    return `<tr>${select ? `<td><input type="checkbox" aria-label="Select ${esc(id)}" data-select="${esc(id)}" ${selected.has(id) ? "checked" : ""} ${kind==="set"?"disabled":""}></td>` : ""}<td><a class="name" href="${path}${enc(id)}">${esc(item.name || item.original_filename || item.label || id)}</a><span class="sub mono">${esc(id)}</span></td><td>${badge(kind)}</td><td>${esc(item.producer_system || item.owner_email || "—")}</td>${run}${fsx}<td>${date(item.created_at)}</td></tr>`;
  }).join(""); }
  const experimentFields = [
    ["experiment_id", "Study / experiment ID"], ["sample_id", "Sample ID"],
    ["assay", "Assay"], ["assay_version", "Assay version"],
    ["series", "Analysis series", ["linear", "pangenome"]],
    ["controller_role", "Controller role", ["variant-calling", "input-preparation", "small-variant-concordance", "sv-concordance"]],
    ["benchmark_footprints", "Benchmark footprint", ["giab-small-v4.2.1", "giab-small-v5.0q", "nist-sv-v5.0q-refined"]],
    ["controller_id", "Controller ID"], ["tags", "Tags (comma-separated)"],
  ];
  const operationsFields = [
    ["budget_name", "AWS budget name"], ["cost_center", "Cost center"], ["cluster", "Cluster"],
    ["genome_build", "Genome build"], ["dayoa_release", "DayOA release"],
    ["comparison_role", "Comparison role"], ["platform_arm", "Platform arm", ["hybrid", "illumina-only", "ont-only", "mixed"]],
    ["analysis_units", "Analysis unit"], ["producer_system", "Producer system"],
    ["artifact_type", "Artifact type"], ["run_status", "Controller run status"],
  ];
  const runBounds = [
    ["run_started_from", "Started on or after", "run_started_at", "gte"],
    ["run_started_to", "Started on or before", "run_started_at", "lte"],
    ["run_finished_from", "Finished on or after", "run_finished_at", "gte"],
    ["run_finished_to", "Finished on or before", "run_finished_at", "lte"],
  ];
  const namedFields = [...experimentFields, ...operationsFields];
  const studyKeys = [...namedFields, ...runBounds].map(([key]) => key).concat("condition_key");
  const conditionPattern = /^ILMN-(0|[1-9]\d*)x_ONT-(0|[1-9]\d*)x$/;
  const utcSeconds = /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/;
  function studyRules(p) {
    const rules = [];
    for (const [key] of namedFields) {
      const value = p.get(key);
      if (!value) continue;
      const path = ["producer_system", "artifact_type"].includes(key) ? key : "metadata." + key;
      for (const term of key === "tags" ? split(value) : [value]) rules.push({path, op:"eq", value:term});
    }
    const pair = p.get("condition_key");
    if (pair) {
      if (!conditionPattern.test(pair)) throw Error("Use a paired condition such as ILMN-30x_ONT-0x.");
      rules.push({path:"metadata.condition_keys", op:"eq", value:pair});
    }
    for (const [key, , property, op] of runBounds) {
      const value = p.get(key);
      if (value) {
        if (!utcSeconds.test(value)) throw Error("Use a UTC run timestamp in YYYY-MM-DDThh:mm:ssZ format.");
        rules.push({path:"metadata." + property, op, value});
      }
    }
    return rules;
  }
  function studyPanel(p) {
    const active = studyKeys.filter(key => p.get(key)).length;
    const pair = conditionPattern.exec(p.get("condition_key") || "");
    function controls(definitions) {
      return definitions.map(([key, label, choices]) => {
        const id = "study-" + key;
        return `<label for="${id}">${esc(label)}<input id="${id}" name="${key}" type="text"
          value="${esc(p.get(key))}" ${choices ? `list="${id}-choices"` : ""}></label>` +
          (choices ? `<datalist id="${id}-choices">${choices.map(v => `<option value="${esc(v)}"></option>`).join("")}</datalist>` : "");
      }).join("");
    }
    const depths = [["ilmn_x", "Illumina depth (×)"], ["ont_x", "ONT depth (×)"]].map(([key, label], i) =>
      `<label>${label}<input name="${key}" type="number" min="0" step="1" value="${pair ? pair[i+1] : ""}"></label>`).join("");
    const dates = runBounds.map(([key, label]) => `<label>${label} (UTC)<input name="${key}" type="datetime-local"
      step="1" value="${esc((p.get(key) || "").replace(/Z$/, ""))}"></label>`).join("");
    const opsActive = operationsFields.some(([key]) => p.get(key));
    return `<details class="study-panel" ${active ? "open" : ""}><summary>Experiment filters${active ? ` · ${active} active` : ""}</summary>
      <form id="study-form"><div class="study-grid">${controls(experimentFields)}</div>
        <fieldset><legend>Paired sequencing condition</legend><div class="study-grid">${depths}</div></fieldset>
        <details ${opsActive ? "open" : ""}><summary>Budget and controller details</summary><div class="study-grid">${controls(operationsFields)}</div></details>
        <fieldset><legend>Controller run time (UTC)</legend><div class="study-grid">${dates}</div></fieldset>
        <div class="actions"><button class="primary">Apply experiment filters</button><button type="button" id="clear-study">Clear experiment filters</button></div>
      </form></details>`;
  }
  function bindStudyForm() {
    const form = $("#study-form");
    $("#clear-study").onclick = () => safe(() => navigate({...Object.fromEntries(studyKeys.map(k => [k, ""])), page:1}));
    form.onsubmit = event => {
      event.preventDefault();
      safe(() => {
        const data = values(form), changes = {page:1};
        for (const [key] of namedFields) changes[key] = data[key].trim();
        if ((data.ilmn_x === "") !== (data.ont_x === ""))
          throw Error("Enter both Illumina and ONT depths. Enter 0 for an unused platform.");
        for (const depth of [data.ilmn_x, data.ont_x]) {
          if (depth && !/^(0|[1-9]\d*)$/.test(depth)) throw Error("Enter each depth as a nonnegative whole number.");
        }
        changes.condition_key = data.ilmn_x === "" ? "" : `ILMN-${data.ilmn_x}x_ONT-${data.ont_x}x`;
        for (const [key] of runBounds) {
          changes[key] = data[key] ? new Date(data[key] + "Z").toISOString().replace(/\.000Z$/, "Z") : "";
        }
        for (const band of ["run_started", "run_finished"]) {
          if (changes[band + "_from"] && changes[band + "_to"] && changes[band + "_from"] > changes[band + "_to"])
            throw Error("The end of each UTC range must be on or after its start.");
        }
        return navigate(changes);
      });
    };
  }
  async function library() {
    if(section==="Sharing") return shareIndex();
    const p = params(), page = Number(p.get("page") || 1), q = p.get("q") || "";
    const study = section === "Library" ? studyRules(p) : [];
    const controllerQuery = study.some(({path}) => ["metadata.controller_id", "metadata.controller_role", "metadata.condition_keys",
      "metadata.run_started_at", "metadata.run_finished_at", "metadata.run_status", "metadata.analysis_units"].includes(path));
    const scopes = section === "Sets" ? ["artifact_set"] : controllerQuery ? ["artifact"] : ["artifact", "artifact_set"];
    const filters = p.get("filters") ? JSON.parse(p.get("filters")) : [];
    filters.push(...study);
    if (section === "Library" && p.get("kind")) filters.push({path:"storage_kind",op:"eq",value:p.get("kind")});
    if (section === "Library" && p.get("fsx_access")) {
      filters.push({path:"fsx_access.effective", op:"eq", value:p.get("fsx_access")});
    }
    const showFsx = filters.some(rule => ["fsx_access.explicit", "fsx_access.effective"].includes(rule.path));
    const query = {q, page, page_size:25, scopes, projection:"summary", include_totals:false, property_filters:filters, sort_field:p.get("sort") || "created_at", sort_dir:p.get("sort") === "name" ? "asc" : "desc"};
    const result = await api("/api/v1/registry/search", "POST", query); libraryQuery = query;
    content.innerHTML = `<div class="toolbar"><form id="search-form"><input type="search" name="q" value="${esc(q)}" aria-label="Search library" placeholder="Search names, EUIDs, metadata, identifiers…">${section === "Library" ? `<select name="kind" aria-label="Kind"><option value="">All kinds</option><option value="object" ${p.get("kind")==="object"?"selected":""}>Objects</option><option value="prefix" ${p.get("kind")==="prefix"?"selected":""}>Prefixes</option></select>` : ""}<select name="sort" aria-label="Sort"><option value="created_at">Newest first</option><option value="name" ${p.get("sort")==="name"?"selected":""}>Name</option></select><button class="primary">Search</button></form>${action("Filters", "filters")}</div>${section === "Library" ? studyPanel(p) : ""}<div class="toolbar"><span class="muted">${result.items.length} accessible ${section === "Sharing" ? "shares" : "records"} on this page <span id="exact-total">${action("Show exact total", "counts")}</span> ${action("Refresh", "refresh")}</span><div class="actions">${writable && section === "Library" ? action("Create set from selection", "selection-set") : ""}${writable && section !== "Sharing"?'<a class="button" href="/add?kind=set">New set</a>':""}</div></div>${table(recordRows(result.items, section==="Library", study.length > 0, showFsx), section==="Sharing"?["Name / EUID","Audience / recipients","Status","Expires","Owner","Last access"]:section==="Sets"?["Name / EUID","Visible members","Created"]:["","Name / EUID","Kind","Producer",...(study.length ? ["Run start / finish (UTC)"] : []),...(showFsx ? ["FSx access"] : []),"Created"])}<div class="pagination"><span>Page ${page} · ${result.page_size} per page</span><div class="actions">${page>1?action("Previous","page",page-1):""}${result.has_more?action("Next","page",page+1):""}</div></div>`;
    $("#search-form").onsubmit = event => { event.preventDefault(); const form = values(event.target); safe(() => navigate({...form,page:1})); };
    if (section === "Library") {
      $("#search-form [name=kind]").insertAdjacentHTML("afterend",
        `<select name="fsx_access" aria-label="Effective FSx access">${fsxOptions(p.get("fsx_access") || "", "All FSx access requirements", true)}</select>`);
    }
    if (section === "Library") { bindStudyForm(); await homeShares(); }
  }
  async function homeShares() {
    content.insertAdjacentHTML("beforeend", `<section class="home-shares" aria-labelledby="home-shares-title"><div class="home-shares-heading"><div><p class="eyebrow">SHARING / AUTHORIZED ACCESS</p><h2 id="home-shares-title">Shares</h2><p class="muted">Open shared content or manage the shares available to your account.</p></div><a class="button" href="/shares">Manage all shares</a></div><div class="toolbar"><label class="home-shares-toggle"><input id="home-shares-expired" type="checkbox"> Show expired and inactive shares</label><button id="home-shares-refresh" type="button">Refresh shares</button></div><div id="home-shares-list" aria-live="polite">Loading shares…</div></section>`);
    const panel = $("#home-shares-list"), toggle = $("#home-shares-expired"), refresh = $("#home-shares-refresh");
    let page = 1;
    async function load(nextPage) {
      toggle.disabled = true; refresh.disabled = true; panel.setAttribute("aria-busy", "true");
      try {
        const result = await api("/api/v1/registry/shares?" + new URLSearchParams({page: String(nextPage), page_size: "25", sort: "created_at", include_expired: String(toggle.checked)}));
        page = result.page;
        const rows = result.items.map(item => {
          const status = item.status === "active" && item.expires_at !== null && new Date(item.expires_at) <= new Date() ? "expired" : item.status;
          return `<tr><td><a class="mono" href="/shares/${enc(item.euid)}">${esc(item.euid)}</a></td><td><a class="name" href="/shares/${enc(item.euid)}">${esc(item.name)}</a><span class="sub">${esc(item.content_mode)} · ${esc(item.audience)}</span></td><td title="${esc(item.created_at)}">${date(item.created_at)}</td><td title="${esc(item.expires_at)}">${item.expires_at === null ? "No expiration" : new Date(item.expires_at).toLocaleString()}</td><td><span class="badge share-state-${status === "active" ? "active" : "inactive"}">${esc(status)}</span></td><td><a class="button" href="/shares/${enc(item.euid)}">${item.can_manage ? "Manage" : "Open"}</a></td></tr>`;
        }).join("");
        panel.innerHTML = table(rows, ["Share EUID", "Name", "Date shared", "Expires", "Status", ""]) + `<div class="pagination"><span>Page ${page} · ${result.items.length} authorized shares shown</span><div class="actions">${page > 1 ? '<button id="home-shares-previous" type="button">Previous</button>' : ""}${result.has_more ? '<button id="home-shares-next" type="button">Next</button>' : ""}</div></div>`;
        const previous = $("#home-shares-previous"), next = $("#home-shares-next");
        if (previous) previous.onclick = () => load(page - 1);
        if (next) next.onclick = () => load(page + 1);
      } catch (error) {
        if (error.name !== "AbortError") panel.textContent = `Shares unavailable: ${error.message}`;
      } finally { toggle.disabled = false; refresh.disabled = false; panel.setAttribute("aria-busy", "false"); }
    }
    toggle.onchange = () => load(1); refresh.onclick = () => load(page);
    await load(1);
  }
  async function shareIndex() {
    const p=params(),page=Number(p.get("page")||1),q=p.get("q")||"",sort=p.get("sort")||"created_at";
    const result=await api("/api/v1/registry/shares?"+new URLSearchParams({q,page:String(page),page_size:"25",sort}));
    const rows=result.items.map(item=>{const status=item.status==="active"&&item.expires_at!==null&&new Date(item.expires_at)<=new Date()?"expired":item.status;return `<tr><td><a class="name" href="/shares/${enc(item.euid)}">${esc(item.name)}</a><span class="sub mono">${esc(item.euid)}</span></td><td>${badge(status)}</td><td>${item.expires_at===null?"No expiry":date(item.expires_at)}</td><td>${esc(item.content_mode||"download")} · ${esc(item.audience)}</td></tr>`;}).join("");
    content.innerHTML=`<div class="toolbar"><form id="share-search-form"><input type="search" name="q" value="${esc(q)}" aria-label="Search accessible shares" placeholder="Share name or EUID"><select name="sort" aria-label="Sort"><option value="created_at">Newest first</option><option value="name" ${sort==="name"?"selected":""}>Name</option></select><button class="primary">Search</button></form></div><div class="toolbar"><span class="muted">${result.items.length} authorized shares on this page${result.incomplete?" · Incomplete bounded search; further shares may be available.":""}</span>${action("Refresh","refresh")}</div>${table(rows,["Name / EUID","Status","Expires","Delivery"])}<div class="pagination"><span>Page ${result.page} · ${result.page_size} per page</span><div class="actions">${page>1?action("Previous","page",page-1):""}${result.has_more?action("Next","page",page+1):""}</div></div>`;
    $("#share-search-form").parentElement.insertAdjacentHTML("beforeend",action("Sharing audit report","sharing-audit"));
    $("#share-search-form").onsubmit=event=>{event.preventDefault();safe(()=>navigate({...values(event.target),page:1}));};
  }
  function metadataForm(data = {}) {
    return `<details><summary>Metadata</summary><p class="muted">Add arbitrary metadata. Nested objects and arrays are supported in the JSON editor.</p><div id="kv-fields">${Object.entries(data).filter(([,v]) => v === null || typeof v !== "object").map(([k,v]) => `<div class="kv-row"><input aria-label="Metadata key" value="${esc(k)}"><input aria-label="Metadata value" value="${esc(typeof v === "string" ? v : JSON.stringify(v))}"></div>`).join("")}</div>${action("Add field", "kv-add")}${action("Apply fields to JSON", "kv-apply")}<div class="field"><label for="metadata-json">Advanced JSON</label><textarea class="mono" id="metadata-json" name="metadata">${json(data)}</textarea></div></details>`;
  }
  async function add() {
    const p = params(), kind = p.get("kind") || "object";
    content.innerHTML = `<div class="grid"><form class="panel" id="add-form"><h2>Register an artifact</h2><div class="field"><label for="kind">What are you adding?</label><select name="kind" id="kind"><option value="object" ${kind==="object"?"selected":""}>Object · one file or URL</option><option value="prefix" ${kind==="prefix"?"selected":""}>Prefix · one S3 folder or bucket</option><option value="set" ${kind==="set"?"selected":""}>Set · selected Object and Prefix EUIDs</option><option value="upload">Upload · add a new file to S3</option></select></div><div id="location-fields">${kind==="set"?area("member_euids","Member EUIDs",p.get("members")||"","One EUID per line. Members keep their identities and permissions."):field("uri","S3 URI or HTTP(S) URL",p.get("uri")||"","text","S3 keys are preserved exactly. A prefix receives one EUID; its children are not registered.")}</div>${field("name","Name")}<label><input type="checkbox" name="multiqc" value="true"> MultiQC HTML report (including renamed reports)</label>${area("description","Description")}${metadataForm()}<div class="actions" style="margin-top:20px"><button class="primary">Register</button></div></form><aside class="panel"><h2>One stable reference</h2><p>Store the Dewey EUID in your other tools. Dewey resolves the location, metadata, contents, and authorized access.</p><p class="hint">New registrations are visible and downloadable by internal DAYLILY users. You can change metadata and download permissions independently.</p></aside></div>`;
    if (kind === "object") {
      $("#location-fields").insertAdjacentHTML("beforeend",
        field("version_id", "S3 VersionId", "", "text", "Register this exact file version. Leave blank for an unversioned reference.") +
        '<details><summary>Request AWS Object Lock</summary>' +
        '<p>Optional. Applies only to the specified S3 version. New uploads can still use the key.</p>' +
        '<label>Retention mode <select name="retention_mode"><option value="">No retention request</option>' +
        '<option>GOVERNANCE</option><option>COMPLIANCE</option></select></label>' +
        field("retain_until", "Retain until (local time)", "", "datetime-local") + "</details>");
    }
    $("#kind").onchange = event => { if(event.target.value==="upload") uploadDialog(p.get("uri")||""); else safe(()=>navigate({kind:event.target.value})); };
    $("#add-form").onsubmit = event => {event.preventDefault();safe(async()=>{const d=values(event.target);
      if (!d.version_id) delete d.version_id;
      if (d.retention_mode) {
        if (!d.version_id || !d.retain_until) throw Error("Select an exact S3 version and a future expiry.");
        d.retention = {mode:d.retention_mode, retain_until:new Date(d.retain_until).toISOString()};
      }
      delete d.retention_mode;
      delete d.retain_until;
      d.metadata=JSON.parse(d.metadata);if(d.multiqc){if(d.kind!=="object")throw Error("Select an S3 HTML object for MultiQC registration.");d.artifact_type="multiqc";}delete d.multiqc;if(d.kind==="set")d.member_euids=split(d.member_euids); const result=await api("/api/v1/records","POST",d);
      if(result.retention && result.retention.status!=="protected"){
        modal("<h2>Registered. Retention needs attention.</h2><a href='/records/"+enc(result.euid)+"'>Open version history</a><pre>"+json(result.retention)+"</pre>");return;
      }
      location.assign(`/records/${enc(result.euid)}`);});};
  }
  async function showEvidenceHighlight() {
    const pointer = new URLSearchParams(location.hash.slice(1));
    if (!pointer.has("ocr-grant")) return;
    const page = Number(pointer.get("ocr-page")), word = Number(pointer.get("ocr-word"));
    if (!pointer.has("ocr-word") || !Number.isInteger(word) || word < 0 || !Number.isInteger(page) || page < 1) return;
    const panel = document.createElement("section");
    panel.className = "panel";
    const heading = document.createElement("h2"), status = document.createElement("p");
    heading.textContent = "Source evidence · page " + page;
    status.textContent = "Loading highlighted page…";
    panel.append(heading, status);
    $("#contents").prepend(panel);
    try {
      const response = await fetch("/api/v1/records/" + enc(euid) + "/ocr-highlight", {
        method: "POST", credentials: "same-origin", redirect: "error", headers: {"Content-Type":"application/json"},
        body: JSON.stringify({grant: pointer.get("ocr-grant"), receipt_euid: pointer.get("ocr-receipt"), page, word})
      });
      if (!response.ok) throw new Error((await response.json()).detail || "Dewey could not open the highlighted page");
      const url = URL.createObjectURL(await response.blob());
      const image = document.createElement("img");
      image.src = url;
      image.style.maxWidth = "100%";
      image.alt = "Source page " + page + " with the selected OCR word highlighted";
      image.addEventListener("load", () => URL.revokeObjectURL(url), {once:true});
      status.replaceWith(image);
    } catch (error) { status.textContent = error.message; }
  }

  function showFsxAccess(record) {
    const node = $("#fsx-access-panel"), choice = record.fsx_access;
    let source = "No decision has been recorded for this registration or an enclosing prefix.";
    if (choice.source === "record") source = "Set on this registration.";
    if (choice.source === "prefix") {
      source = choice.source_euid
        ? `Inherited from <a href="/records/${enc(choice.source_euid)}">${esc(choice.source_uri)}</a>.`
        : "Inherited from an enclosing prefix.";
    }
    if (choice.source === "conflicting_prefixes") source = "Registrations for the enclosing prefix have conflicting decisions.";
    node.innerHTML = `<h2>FSx access requirement</h2><p><strong>${esc(fsxLabels[choice.effective])}</strong></p><p>${source}</p>`;
    if (!record.capabilities.edit) return;
    node.insertAdjacentHTML("beforeend", `<form id="fsx-access-form"><div class="field">
      <label for="fsx-requirement">This registration</label>
      <select name="requirement" id="fsx-requirement">${fsxOptions(choice.explicit || "", "No explicit decision", false)}</select>
      </div><button type="submit">Save requirement</button></form>`);
    $("#fsx-access-form").onsubmit = event => {
      event.preventDefault();
      const form = event.currentTarget;
      const requirement = values(form).requirement || null;
      const button = form.querySelector("button");
      safe(async () => {
        button.disabled = true;
        try {
          const updated = await api(`/api/v1/records/${enc(record.euid)}/fsx-access`, "PATCH", {requirement});
          if (current !== record) return;
          record.fsx_access = updated.fsx_access;
          showFsxAccess(record);
          notice("FSx access requirement saved.");
        } finally {
          button.disabled = false;
        }
      });
    };
  }

  async function record() {
    const value = await api(`/api/v1/records/${enc(euid)}?projection=summary`); current = value; $("#title").textContent = value.name;
    const sessionRecord = value.custody_policy === "dewey.atlas-session-record/1";
    content.innerHTML = `<div class="toolbar"><div>${badge(value.kind)} <code>${esc(euid)}</code></div><div class="actions">${value.capabilities.download?action(value.kind==="object"?"Download / open":"Access manifest","access-euid",euid,"primary"):""}${value.capabilities.download&&value.storage_backend==="s3"&&/\.html?$/i.test(value.key||"")?action("Preview report","preview",euid):""}${value.capabilities.share?action("Share","share",euid):""}${value.capabilities.edit?action("Edit metadata","edit",euid):""}</div></div><div class="grid"><div><div id="contents"></div><details class="panel" data-lazy="metadata"><summary>Metadata</summary>${value.description?`<p>${esc(value.description)}</p>`:""}<div data-section-body="metadata"></div></details></div><aside><section class="panel"><h2>Details</h2><dl class="definition"><dt>EUID</dt><dd class="mono">${esc(euid)}</dd><dt>Owner</dt><dd>${esc(value.owner)}</dd><dt>Created</dt><dd>${date(value.created_at)}</dd><dt>Producer</dt><dd>${esc(value.producer_system||"—")}</dd><dt>Location</dt><dd class="mono">${esc(value.storage_uri||"Explicit set membership")}</dd></dl>${!sessionRecord && value.storage_backend==="s3"?`<a class="button" href="/storage?uri=${enc(value.storage_kind==="prefix"?value.storage_uri:value.storage_uri.slice(0,value.storage_uri.lastIndexOf("/")+1))}">Open S3 Browser</a>`:""}</section><section class="panel"><h2>Access</h2><p class="muted">${sessionRecord ? "Restricted Atlas session record. Access requires current Login HIPAA permission. Sharing is disabled." : "Metadata visibility and download access are managed independently."}</p>${value.capabilities.share?action("Manage permissions","permissions",euid):""}${value.capabilities.owner?action("Transfer ownership","owner",euid):""}</section><details class="panel" data-lazy="activity"><summary>Recent activity</summary><div data-section-body="activity"></div></details><details class="panel"><summary>Record summary</summary><pre>${json(value)}</pre></details></aside></div>`;
    if(!sessionRecord && value.storage_backend==="s3" && value.kind==="object"){
      const actions = $(".toolbar .actions", content);
      if(value.version_id) actions.insertAdjacentHTML("beforeend",action("Version history","version-history",euid));
      if(value.capabilities.download) actions.insertAdjacentHTML("beforeend",
        '<label>Read mode <select id="read-mode">' +
        '<option value="">Registered reference</option><option value="follow">Follow · current version</option>' +
        '<option value="warn">Warn · report changes</option><option value="locked">Locked · exact content</option></select></label>');
    }
    if(value.storage_backend==="s3"&&!value.version_id&&value.capabilities.edit) $(".toolbar .actions",content).insertAdjacentHTML("beforeend",action("Rebind location","location-rebind",euid));
    if (value.fsx_access) {
      $("aside", content).insertAdjacentHTML("afterbegin", '<section class="panel" id="fsx-access-panel"></section>');
      showFsxAccess(value);
    }
    if (value.kind === "object" && value.storage_class) {
      $("dl.definition", content).insertAdjacentHTML("beforeend",
        `<dt>Recorded S3 storage class</dt><dd>${esc(value.storage_class)}</dd>`);
    }
    if(value.kind==="set") {
      $("#contents").innerHTML=`<details class="panel" data-lazy="members"><summary>Set members</summary>${value.capabilities.edit?action("Add member EUID","member-add",euid):""}<div data-section-body="members"></div><p class="muted">Only accessible members are shown. Set membership does not grant access.</p></details>`;
    } else if(value.kind==="prefix") {
      const p=params(); const result=await api(`/api/v1/records/${enc(euid)}/contents?relative_prefix=${enc(p.get("relative")||"")}&continuation_token=${enc(p.get("token")||"")}&limit=25&refresh=${refreshNext}`);
      refreshNext=false;
      $("#contents").innerHTML=`<section class="panel"><h2>Folder contents</h2><p class="muted">Browsing does not register descendants.</p><div id="storage-list">${storageRows(result, value.storage_uri)}</div></section>`;
    } else $("#contents").innerHTML=`<section class="panel"><h2>Object</h2><p>${bytes(value.size)} · ${esc(value.content_type||value.artifact_type)}</p></section>`;
    if (value.kind === "prefix") {
      for (const [sectionName, label] of [["sequencing-inputs", "Raw sequencing inputs"], ["analysis-controllers", "Analyses using this run"]]) {
        $("#contents").insertAdjacentHTML("beforeend", `<details class="panel" data-lazy="${sectionName}">
          <summary>${label}</summary><div data-section-body="${sectionName}"></div></details>`);
      }
    }
    if (value.kind === "object" && value.capabilities.download) await showEvidenceHighlight();
  }
  const storageColumns = [
    ["kind", "Kind"], ["name", "Name"], ["size", "Size"],
    ["modified", "Last modified (UTC)"], ["storage_class", "Storage class"],
    ["etag", "ETag"], ["euid", "Registration"], ["uri", "S3 URI"]
  ];
  const storageModified = item => item.kind === "prefix" ? item.marker_last_modified : item.last_modified;
  function storageDate(item) {
    const value = storageModified(item);
    if (!value) return "Unknown";
    const timestamp = new Date(value).toISOString().replace("T", " ").replace(/\.\d{3}Z$/, " UTC");
    return item.kind === "prefix" ? `(${timestamp})` : timestamp;
  }
  function storageView() {
    const query = storageFilter.toLowerCase();
    const rows = listing.map((item, index) => ({item, index})).filter(({item}) => item.name.toLowerCase().includes(query));
    if (storageSort.key) rows.sort((a, b) => {
      const value = item => storageSort.key === "modified"
        ? (storageModified(item) ? Date.parse(storageModified(item)) : null)
        : item[storageSort.key];
      const left = value(a.item), right = value(b.item);
      // Unknown values stay last in either direction; equal values retain listing order.
      if (left == null || right == null) return left == null ? (right == null ? a.index - b.index : 1) : -1;
      const compared = typeof left === "number" ? left - right : String(left).localeCompare(String(right));
      return compared * (storageSort.direction === "ascending" ? 1 : -1) || a.index - b.index;
    });
    return rows;
  }
  function storageTable() {
    const root = loadedStorage.root, rows = storageView();
    const headers = storageColumns.map(([key, label]) => {
      const active = storageSort.key === key, next = active && storageSort.direction === "ascending" ? "descending" : "ascending";
      return `<th scope="col" aria-sort="${active ? storageSort.direction : "none"}"><button type="button" class="storage-sort" data-action="storage-sort" data-value="${key}" data-storage-sort-focus="${key}" aria-label="Sort by ${esc(label)}, ${next}">${esc(label)} <span aria-hidden="true">${active ? (storageSort.direction === "ascending" ? "↑" : "↓") : "↕"}</span></button></th>`;
    }).join("");
    const body = rows.map(({item, index}) => {
      const modified = storageModified(item), stamp = storageDate(item);
      const timestamp = modified ? `<time datetime="${esc(modified)}"${item.kind === "prefix" ? ' title="Directory marker timestamp only; not recursive or latest child"' : ""}>${esc(stamp)}</time>` : "Unknown";
      return `<tr data-storage-index="${index}"><td data-label="Kind">${writable ? `<input type="checkbox" data-storage-select="${index}" aria-label="Select ${esc(item.name)}" ${storageSelected.has(item.uri) ? "checked" : ""}>` : ""}${badge(item.kind)}</td><td data-label="Name">${item.kind === "prefix" ? `<a class="name" href="${root ? `/records/${enc(euid)}?relative=${enc(item.uri.slice(root.length))}` : `/storage?uri=${enc(item.uri)}`}">${esc(item.name)}</a>` : `<button data-action="object" data-value="${index}">${esc(item.name)}</button>`}</td><td data-label="Size" class="nowrap"${item.size != null ? ` title="${esc(item.size)} bytes"` : ""}>${bytes(item.size)}</td><td data-label="Last modified (UTC)" class="nowrap">${timestamp}</td><td data-label="Storage class">${esc(item.storage_class || "—")}</td><td data-label="ETag" class="mono storage-etag" title="ETag is not necessarily an MD5 checksum">${esc(item.etag || "—")}</td><td data-label="Registration">${item.euid ? `<a class="mono" href="/records/${enc(item.euid)}">${esc(item.euid)}</a>` : writable ? `<a href="/add?uri=${enc(item.uri)}&kind=${item.kind}">Register</a>` : ""}</td><td data-label="S3 URI"><button type="button" class="storage-copy" data-action="storage-copy" data-value="${index}" aria-label="Copy S3 URI for ${esc(item.name)}" title="Copy ${esc(item.uri)}"><svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V4H4v12h4"/></svg></button></td></tr>`;
    }).join("");
    return `<p class="muted" role="status">Showing ${rows.length} of ${listing.length} loaded rows.${loadedStorage.result.next_continuation_token ? " More pages available." : ""} Sorting and TSV export use only the loaded, filtered rows.</p><div class="panel table-panel"><table class="storage-browser-table" role="table" aria-label="S3 objects and prefixes"><thead><tr>${headers}</tr></thead><tbody>${body || '<tr><td colspan="8" class="empty">No matching items.</td></tr>'}</tbody></table></div>`;
  }
  function exportStorageView() {
    const cell = value => {
      const text = String(value ?? "");
      return /[\t\r\n"]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
    };
    const rows = [["Kind", "Name", "Size (bytes)", "Last modified (UTC)", "Storage class", "ETag", "Registration", "S3 URI", "Timestamp meaning"]];
    for (const {item} of storageView()) rows.push([
      item.kind, item.name, item.size, storageDate(item), item.storage_class, item.etag, item.euid, item.uri,
      item.kind === "prefix" ? "Directory marker only; not recursive or latest child" : "S3 object last modified"
    ]);
    const blob = new Blob([rows.map(row => row.map(cell).join("\t")).join("\r\n") + "\r\n"], {type:"text/tab-separated-values;charset=utf-8"});
    const link = document.createElement("a"), url = URL.createObjectURL(blob);
    link.href = url; link.download = "dewey-s3-view.tsv";
    document.body.appendChild(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
    notice(`Exported ${rows.length - 1} loaded, filtered rows.`);
  }
  function storageRows(result, root="") {
    listing=result.items; loadedStorage={result,root}; const crumbs=result.breadcrumbs.filter(c=>!root||c.uri.startsWith(root));
    return `<div class="breadcrumbs">${crumbs.map(c=>`<a href="${root?`/records/${enc(euid)}?relative=${enc(c.uri.slice(root.length))}`:`/storage?uri=${enc(c.uri)}`}">${esc(c.label)}</a>`).join("")}</div><div class="toolbar"><input id="storage-name-filter" type="search" value="${esc(storageFilter)}" placeholder="Filter loaded names" aria-label="Filter loaded names"><div class="actions">${action("Export view TSV", "storage-export", "", "storage-export")}${writable?action("Register selection as a set","storage-set"):""}</div></div><p class="muted">Parenthesized dates are directory marker timestamps, not recursive or latest-child dates. Unknown means no marker date was returned. ETag is not necessarily an MD5 checksum.</p><div id="storage-table">${storageTable()}</div>${action("Refresh", "refresh")}${result.next_continuation_token?action("Load more","storage-next",result.next_continuation_token):""}`;
  }
  async function storage() {
    const p=params(), uri=p.get("uri");
    let html=`<form id="uri-form" class="toolbar"><input class="storage-uri mono" name="uri" value="${esc(uri||"")}" placeholder="s3://bucket/exact/prefix/" aria-label="S3 URI" required><button class="primary">Go</button><a class="button" href="/storage">All buckets</a></form>`;
    if(!uri){const result=await api(`/api/v1/storage/buckets?continuation_token=${enc(p.get("token")||"")}&locations_page=${enc(p.get("locations_page")||1)}&refresh=${refreshNext}`);html+=`<section class="panel"><h2>Buckets</h2>${action("Refresh", "refresh")}<p class="muted">Available through Dewey's configured server credentials.</p>${table(result.items.map(item=>`<tr><td><a class="name" href="/storage?uri=${enc(`s3://${item.name}/`)}">${esc(item.name)}</a></td><td>${esc(item.region||"—")}</td></tr>`).join(""),["Bucket","Region"])}${result.next_continuation_token?action("Next page","storage-next",result.next_continuation_token):""}</section><section class="panel"><h2>Registered locations</h2><p class="muted">Includes explicitly registered external buckets and shared folders.</p>${result.registered_locations.map(item=>`<p><a href="/storage?uri=${enc(item.uri)}">${esc(item.name)}</a> <a class="mono" href="/records/${enc(item.euid)}">${esc(item.euid)}</a></p>`).join("")||"<p>No registered locations available.</p>"}${result.next_locations_page?action("More locations","locations-next",result.next_locations_page):""}</section>`;
    }else{const result=await api(`/api/v1/storage/browse?root_uri=${enc(uri)}&continuation_token=${enc(p.get("token")||"")}&limit=25&refresh=${refreshNext}`);html+=`<div class="toolbar"><span class="mono">${esc(result.root_uri)}</span><div class="actions">${internal&&writable?action("Upload files","upload",result.root_uri):""}${writable?`<a class="button" href="/add?kind=prefix&uri=${enc(result.root_uri)}">Register this folder</a>`:""}</div></div><div id="storage-list">${storageRows(result)}</div>`;}
    refreshNext=false; content.innerHTML=html;$("#uri-form").onsubmit=event=>{event.preventDefault();safe(()=>navigate({uri:values(event.target).uri,token:null}));};
  }
  async function loadSection(name, page = 1) {
    const node = $(`[data-section-body="${name}"]`);
    if (!node || node.dataset.loading === "true") return;
    node.dataset.loading = "true";
    try {
      const result = await api(`/api/v1/records/${enc(euid)}/${name}?page=${page}&limit=25`);
      if (name === "metadata") { current.metadata = result.metadata; node.innerHTML = `<pre>${json(result.metadata)}</pre>`; }
      else {
        const previous = page === 1 ? [] : (node.loadedItems || []);
        node.loadedItems = previous.concat(result.items);
        if (name === "sequencing-inputs" || name === "analysis-controllers") {
          const rows = node.loadedItems.map(item => `<tr><td><a href="/records/${enc(item.euid)}">${esc(item.name)}</a>
            <span class="sub mono">${esc(item.storage_uri)}</span></td><td>${item.evidence_uris.map(uri => `<span class="sub mono">${esc(uri)}</span>`).join("")}</td></tr>`);
          node.innerHTML = table(rows.join(""), ["Registration", "Manifest or receipt"]);
        } else {
          node.innerHTML = name === "members" ? table(recordRows(node.loadedItems, false), ["Name / EUID","Kind","Producer","Created"]) : `<pre>${json(node.loadedItems)}</pre>`;
        }
        if (result.has_more) node.innerHTML += action("Load more", "section-more", JSON.stringify({name,page:page+1}));
      }
      node.dataset.loaded = "true";
    } finally { node.dataset.loading = "false"; }
  }
  document.addEventListener("toggle", event => {
    const name = event.target.dataset?.lazy;
    if (name && event.target.open && !$(`[data-section-body="${name}"]`).dataset.loaded) safe(() => loadSection(name));
  }, true);
  async function moreStorage(token) {
    if (!loadedStorage) return navigate({token});
    if (storageLoading) return;
    storageLoading = true;
    const activeGeneration = generation, previous = loadedStorage;
    document.querySelectorAll('[data-action="storage-next"]').forEach(button => button.disabled=true);
    try {
      const result = await api(`/api/v1/storage/browse?root_uri=${enc(previous.result.root_uri)}&continuation_token=${enc(token)}&limit=25`);
      const seen = new Set(previous.result.items.map(item=>item.uri));
      result.items = previous.result.items.concat(result.items.filter(item=>!seen.has(item.uri)));
      $("#storage-list").innerHTML = storageRows(result, previous.root);
    } finally {
      if (generation === activeGeneration) {
        storageLoading = false;
        document.querySelectorAll('[data-action="storage-next"]').forEach(button => button.disabled=false);
      }
    }
  }
  async function shareDialog(id) { return window.DeweySharing.editor(id); }
  async function sharePage() { return window.DeweySharing.page(euid); }
  function uploadDialog(uri) {
    modal(`<h2>Upload new files</h2><form id="upload-form">${field("uri","Destination S3 folder",uri,"text","Each filename is appended exactly. Existing objects cannot be replaced or deleted, including by administrators.")}<div class="field"><label for="files">Files</label><input id="files" type="file" multiple required></div><label><input type="checkbox" name="register" checked> Register completed uploads in Dewey</label><progress id="progress" value="0" max="100"></progress><p id="upload-status" class="muted"></p><button class="primary">Upload</button></form>`);
    $("#upload-form").onsubmit=event=>{event.preventDefault();safe(async()=>{const form=event.target,d=values(form),dest=d.uri;if(!dest.startsWith("s3://")||!dest.endsWith("/"))throw Error("Choose an explicit S3 folder ending in /.");const files=[...$("#files").files];$("button.primary",form).disabled=true;let total=files.reduce((n,f)=>n+f.size,0),done=0;for(const file of files){const target=dest+file.name;$("#upload-status").textContent=`Uploading ${file.name}`;const op=await api("/api/v1/storage/uploads","POST",{uri:target,size:file.size,content_type:file.type||"application/octet-stream"});try{for(let start=0,part=1;start<file.size||part===1;start+=op.part_size,part++){const blob=file.slice(start,start+op.part_size);const r=await fetch(`/api/v1/storage/uploads/${enc(op.operation_euid)}/parts/${part}`,{method:"PUT",credentials:"same-origin",redirect:"error",headers:{"Content-Type":"application/octet-stream"},body:blob});if(!r.ok){const error=await r.json();throw Error(error.detail||`Upload part failed: ${r.status}`);}done+=blob.size;$("#progress").value=total?done/total*100:100;}await api(`/api/v1/storage/uploads/${enc(op.operation_euid)}/complete`,"POST",{});if(d.register)await api("/api/v1/records","POST",{kind:"object",uri:target,name:file.name});}catch(error){$("#upload-status").textContent=`${file.name}: ${error.message}. Operation ${op.operation_euid}.`;throw error;}}dialog.close();notice(`${files.length} file(s) uploaded${d.register?" and registered":""}.`);await render();});};
  }
  async function multiqcBundleReview() {
    modal(`<h2>MultiQC bundle registrations</h2><p>Review declared report dependencies and existing shares. Repair preserves report/share identities, recipients and expiration. Only report-specific paths are admitted; missing assets and custom file restrictions remain blocked.</p>${area("multiqc_euids","Limit review to these HTML EUIDs (optional)","","One EUID per line. Leave blank to inventory all registered HTML.")}<button id="multiqc-review">Review registrations</button> <button id="multiqc-repair" disabled>Repair reviewed registrations and web shares</button><p id="multiqc-progress" role="status"></p><pre id="multiqc-results"></pre>`);
    let reviewed = [];
    const output=()=>{$("#multiqc-results").textContent=JSON.stringify(reviewed,null,2);};
    $("#multiqc-review").onclick=()=>safe(async()=>{
      $("#multiqc-review").disabled=true; reviewed=[];
      try {
        let page=1, more=true, candidates=split($('textarea[name="multiqc_euids"]').value).map(euid=>({euid}));
        if(!candidates.length)while(more){const result=await api(`/api/v1/registry/multiqc-candidates?page=${page}&limit=100`);candidates.push(...result.items);more=result.has_more;page++;}
        for(const item of candidates){
          $("#multiqc-progress").textContent=`Reviewing ${reviewed.length+1} of ${candidates.length}: ${item.euid}`;
          try {const plan=await api(`/api/v1/records/${enc(item.euid)}/multiqc-bundle`);reviewed.push({euid:item.euid,name:item.name,status:plan.blocked_reason?"blocked":!plan.bundle?"other_html":plan.bundle.mode==="standalone"?"standalone":"reviewed",error:plan.blocked_reason,plan});}
          catch(error){reviewed.push({euid:item.euid,name:item.name,status:"blocked",error:error.message});}
          output();
        }
        $("#multiqc-progress").textContent=`Review complete: ${reviewed.length} HTML registrations; ${reviewed.filter(item=>item.status==="reviewed").length} bundles, ${reviewed.filter(item=>item.status==="standalone").length} standalone MultiQC, ${reviewed.filter(item=>item.status==="other_html").length} other HTML, ${reviewed.filter(item=>item.status==="blocked").length} blocked. Only successfully reviewed MultiQC can be repaired.`;
        $("#multiqc-repair").disabled=!reviewed.some(item=>item.status==="reviewed"||item.status==="standalone");
      } finally {$("#multiqc-review").disabled=false;}
    });
    $("#multiqc-repair").onclick=()=>safe(async()=>{
      $("#multiqc-repair").disabled=true;$("#multiqc-review").disabled=true;
      try {for(const item of reviewed){
        if(!["reviewed","standalone"].includes(item.status))continue;
        $("#multiqc-progress").textContent=`Repairing ${item.euid}`;
        try {item.result=await api(`/api/v1/records/${enc(item.euid)}/multiqc-bundle`,"POST",{expected_bundle_digest:item.plan.bundle_digest,repair_shares:true});item.status="complete";}
        catch(error){item.status="blocked";item.error=error.message;}
        output();
      }$("#multiqc-progress").textContent="Repair pass complete. Each result identifies registration changes and repaired or blocked shares; blocked shares need review.";}
      finally {$("#multiqc-review").disabled=false;}
    });
  }
  async function account() {
    const result=await api("/api/v1/account/tokens"),items=Array.isArray(result)?result:result.items;
    const expiryFormat = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "long"});
    const tokenRows = items.map(item => {
      const expires = expiryFormat.format(new Date(item.expires_at));
      const status = item.status.charAt(0).toUpperCase() + item.status.slice(1);
      const revoke = item.status === "active" ? action("Revoke", "token-revoke", item.euid) : "";
      return `<tr><td>${esc(item.name)}</td><td>${esc(status)}</td><td><time datetime="${esc(item.expires_at)}">${esc(expires)}</time></td><td>${revoke}</td></tr>`;
    }).join("");
    const tokens = items.length
      ? `<table><thead><tr><th scope="col">Token</th><th scope="col">Status</th><th scope="col">Expires</th><th scope="col">Action</th></tr></thead><tbody>${tokenRows}</tbody></table>`
      : "<p>No personal tokens.</p>";
    content.innerHTML=`<section class="panel"><h2>CLI and API access</h2><p>Create a personal token to use the same authorized EUID operations from your terminal.</p><pre>export DEWEY_API_URL="${esc(location.origin)}"\nexport DEWEY_API_TOKEN_FILE="/absolute/private/token-file"\ndewey artifacts get &lt;EUID&gt;\ndewey artifacts contents &lt;PREFIX_EUID&gt;\ndewey artifacts access &lt;EUID&gt;</pre>${action("Create token","token-create")}</section><section class="panel"><h2>Your tokens</h2>${tokens}</section>`;
  }
  async function literature() {
    const p=params(),q=p.get("q")||"",page=Number(p.get("page")||1);
    content.innerHTML='<section class="panel"><h2>Search PubMed</h2><form id="literature-form" class="toolbar"><input type="search" name="q" class="storage-uri" aria-label="PubMed query" placeholder="Gene, author, topic, PMID, or PubMed query" value="'+esc(q)+'"><button class="primary">Search</button></form><p class="muted">Register papers as ordinary Dewey artifacts with a PMID and rich metadata.</p></section><div id="literature-results"></div>';
    $("#literature-form").onsubmit=event=>{event.preventDefault();safe(()=>navigate({q:values(event.target).q,page:1}));};
    if(!q)return;
    $("#literature-results").innerHTML='<p role="status">Searching PubMed and retrieving paper metadata…</p>';
    let result;
    try { result=await api("/api/v1/literature/search","POST",{query:q,page,page_size:20}); }
    catch(error) { if(error.name==="AbortError")return; $("#literature-results").innerHTML='<p role="alert">'+esc(error.message)+'</p>'; return; }
    $("#literature-results").innerHTML=table(result.items.map(item=>'<tr><td><span class="name">'+esc(item.title)+'</span><span class="sub">'+esc(item.journal||"")+' · '+esc(item.year||item.publication_year||"")+'</span><span class="sub">'+esc(Array.isArray(item.authors)?item.authors.join(", "):item.authors||"")+'</span></td><td class="mono">'+esc(item.pmid)+'</td><td>'+(item.artifact_euid?'<a href="/records/'+enc(item.artifact_euid)+'">Open in Dewey</a>':writable?action("Register paper","save-paper",item.pmid):"")+'</td></tr>').join(""),["Paper","PMID","Dewey"])+(result.has_more?action("Next page","page",page+1):"");
  }
  async function accessAdministration() {
    const kind=params().get('access_kind')||'users', page=Number(params().get('access_page')||1);
    const result=await api('/api/v1/registry/admin/access/'+enc(kind)+'?page='+page+'&euid='+enc(params().get('access_euid')||''));
    let headers, rows;
    if(kind==='users') {
      headers=['User','Identity','Tokens issued / recorded requests','Shares owned / audit events'];
      rows=result.items.map(item=>`<tr><td>${esc(item.email)}</td><td class="mono">${esc(item.subject)}</td><td>${esc(item.tokens_issued)} / ${esc(item.recorded_token_requests)}</td><td>${esc(item.shares_owned)} / ${esc(item.share_events)}</td></tr>`);
    } else if(kind==='tokens') {
      headers=['Token / owner','Access / status','Issued / expires','Recorded requests','Actions'];
      rows=result.items.map(item=>`<tr><td>${esc(item.name)}<br>${esc(item.email)}<br><code>${esc(item.euid)}</code></td><td>${esc((item.roles||[]).join(', '))}<br>${esc(item.status)}</td><td>${date(item.issued_at)}<br>${date(item.expires_at)}</td><td>${esc(item.request_count)}<br>Last: ${date(item.last_used_at)}</td><td>${action('Usage','admin-token-usage',item.euid)}${item.status==='active'?action('Revoke','token-revoke',item.euid):''}</td></tr>`);
    } else if(kind==='shares') {
      headers=['Share / owner','Status / expires','Audit events','Actions'];
      rows=result.items.map(item=>`<tr><td><a href="/shares/${enc(item.euid)}">${esc(item.name)}</a><br>${esc(item.owner_email)}<br><code>${esc(item.euid)}</code></td><td>${esc(item.status)}<br>${date(item.expires_at)}</td><td>${esc(item.audit_event_count)}<br>Last: ${date(item.last_event_at)}</td><td><a class="button" href="/shares/${enc(item.euid)}">Review activity and revoke</a></td></tr>`);
    } else {
      headers=['Time','Method','Route','HTTP status'];
      rows=result.items.map(item=>`<tr><td>${date(item.created_at)}</td><td>${esc(item.method)}</td><td><code>${esc(item.route)}</code></td><td>${esc(item.status_code)}</td></tr>`);
    }
    content.insertAdjacentHTML('afterbegin',`<section class="panel"><h2>Global access administration</h2><div class="actions">${action('Users','admin-access','users')}${action('Tokens','admin-access','tokens')}${action('Shares','admin-access','shares')}</div><h3>${esc(kind)}</h3><p class="hint">${esc(result.scope||'Personal-token request history starts when this release is deployed. Earlier requests cannot be attributed retroactively. Share activity retains its existing audit history.')}</p>${table(rows.join(''),headers)}<p>Page ${page}</p>${page>1?action('Previous','admin-access-page',page-1):''}${result.has_more?action('Next','admin-access-page',page+1):''}</section>`);
  }
  async function administration() {
    const result=await api("/api/v1/registry/admin");
    content.innerHTML='<div class="grid"><section class="panel"><h2>Service administration</h2><p>Dewey '+esc(result.version)+'</p><div class="actions"><a class="button" href="/health">Health</a><a class="button" href="/ui/observability">Observability</a><a class="button" href="/ui/anomalies">Anomalies</a><a class="button" href="/shares">All accessible shares</a><a class="button" href="/account">Clients and tokens</a></div><p class="hint">Shared login owns users, roles, and credentials. Dewey owns record policies, delegated access, and shares.</p><h3>Sharing defaults</h3><p>'+('No expiry only for a verified internal creator and an entirely exact internal audience; otherwise default 14 days, maximum 365 days')+' · '+esc(result.delivery_lifetime_seconds)+' seconds per delivery credential</p>'+'<h3>Listing cache</h3><p>'+esc(result.listing_cache_ttl_seconds)+' seconds globally · Refresh fetches current data</p>'+action('Edit defaults','defaults')+'</section><section class="panel"><h2>TapDB administration</h2><p>Advanced templates, object repair, relationship graphs, audit, inventory, backups, and runtime inspection.</p><a class="button" href="/tapdb/">Open TapDB</a><p class="muted">These tools require Dewey admin access. Standalone TapDB probe failures do not establish that embedded Dewey is unavailable.</p></section></div><details class="panel"><summary>Effective configuration · secrets redacted</summary>'+table(result.config.map(row=>'<tr><td class="mono">'+esc(row.path||row.key||row.name)+'</td><td class="mono">'+esc(row.value)+'</td></tr>').join(""),["Setting","Value"])+'</details><details class="panel"><summary>Release identity</summary><pre>'+json(result.git)+'</pre></details>';
    if(writable)content.insertAdjacentHTML("afterbegin",`<section class="panel"><h2>MultiQC reports</h2>${action("Review and repair MultiQC bundles","multiqc-bundles")}</section>`);
    await accessAdministration();
  }
  document.addEventListener("input",event=>{if(event.target.id==="storage-name-filter"){storageFilter=event.target.value;$("#storage-table").innerHTML=storageTable();}});
  document.addEventListener("change",event=>{if(event.target.dataset.storageSelect!==undefined){const item=listing[Number(event.target.dataset.storageSelect)];if(event.target.checked)storageSelected.set(item.uri,item);else storageSelected.delete(item.uri);}});
  async function handle(name,value) {
    if(name==='admin-access')return navigate({access_kind:value,access_page:1,access_euid:null});
    if(name==='admin-access-page')return navigate({access_page:value});
    if(name==='admin-token-usage')return navigate({access_kind:'usage',access_page:1,access_euid:value});
    if(await window.DeweySharing.handle(name,value)) return;
    if(name==="multiqc-bundles"){await multiqcBundleReview();return;}
    if(name==="save-paper"){const result=await api("/api/v1/literature/save","POST",{pmid:value,save_mode:"external_reference",visibility_scope:"all_users",allowed_users:[],allowed_groups:[]});notice("Paper registered with EUID "+result.artifact.artifact_euid);return render();}
    if(name==="page")return navigate({page:value});
    if(name==="storage-next")return moreStorage(value);
    if(name==="storage-sort"){
      if(!storageColumns.some(([key])=>key===value))return;
      storageSort={key:value,direction:storageSort.key===value&&storageSort.direction==="ascending"?"descending":"ascending"};
      $("#storage-table").innerHTML=storageTable();
      document.querySelector(`[data-storage-sort-focus="${value}"]`).focus();
      return;
    }
    if(name==="storage-export")return exportStorageView();
    if(name==="storage-copy"){
      await navigator.clipboard.writeText(listing[Number(value)].uri);
      notice("S3 URI copied.");return;
    }
    if(name==="section-more"){const next=JSON.parse(value);return loadSection(next.name,next.page);}
    if(name==="counts"){const result=await api("/api/v1/registry/search/counts","POST",libraryQuery);$("#exact-total").textContent=`${result.total.toLocaleString()} total accessible records`;return;}
    if(name==="refresh"){refreshNext=true;return navigate({token:null,page:1});}
    if(name==="locations-next")return navigate({locations_page:value});
    if(name==="selection-set"){if(!selected.size)throw Error("Select at least one Object or Prefix EUID.");location.assign(`/add?kind=set&members=${enc([...selected].join("\n"))}`);return;}
    if(name==="kv-add"){$("#kv-fields").insertAdjacentHTML("beforeend",'<div class="kv-row"><input aria-label="Metadata key"><input aria-label="Metadata value"></div>');return;}
    if(name==="kv-apply"){const data=JSON.parse($("#metadata-json").value);document.querySelectorAll(".kv-row").forEach(row=>{const inputs=row.querySelectorAll("input");if(inputs[0].value)data[inputs[0].value]=inputs[1].value;});$("#metadata-json").value=JSON.stringify(data,null,2);return;}
    if(name==="preview"){modal(`<h2>View report through a managed share</h2><p>Select an existing share to browse this report with your current grants, or create a managed share for this record. Recipients require a verified email and current share access.</p><form id="select-report-share">${field("share_euid","Existing share EUID") }<button class="primary">Open share</button></form>${current.capabilities.share?action("Create managed share","share",value):""}`);$("#select-report-share").onsubmit=event=>{event.preventDefault();const id=values(event.target).share_euid.trim();if(id)location.assign(`/shares/${enc(id)}`);};return;}
    if(name==="owner"){modal(`<h2>Transfer ownership</h2><p>The new owner can manage this record. Existing grants remain in place.</p><form id="owner-form">${field("email","New owner email","","email")}<button class="primary">Transfer ownership</button></form>`);$("#owner-form").onsubmit=event=>{event.preventDefault();safe(async()=>{await api(`/api/v1/records/${enc(value)}/owner`,"PATCH",values(event.target));dialog.close();location.assign("/ui");});};return;}
    if(name==="defaults"){const defaults=await api("/api/v1/registry/defaults");modal(`<h2>Global defaults</h2><form id="defaults-form"><p class="hint">Share expiration is scoped to the original verified creator and the whole audience. Exact internal shares default to no expiry; all others default to 14 days and must expire within 365 days. The persisted legacy lifetime is not a global no-expiry grant.</p>${field("delivery_lifetime_seconds","Delivery lifetime in seconds",defaults.delivery_lifetime_seconds,"number")}${field("listing_cache_ttl_seconds","Listing cache lifetime in seconds",defaults.listing_cache_ttl_seconds,"number","Global setting, 0–300 seconds. Zero disables caching; Refresh always fetches current data.")}<button class="primary">Save</button></form>`);$("#defaults-form").onsubmit=event=>{event.preventDefault();safe(async()=>{const data=values(event.target);for(const key of Object.keys(data))data[key]=Number(data[key]);await api("/api/v1/registry/defaults","PATCH",data);dialog.close();await render();});};return;}
    if(name==="share")return shareDialog(value);
    if(name==="upload")return uploadDialog(value);
    if(name==="storage-set"){
      const chosen=[...storageSelected.values()];if(!chosen.length)throw Error("Select one or more files or folders.");
      modal(`<h2>Register selection as a set</h2><p>Each selected location receives or reuses one EUID. Folder descendants are not registered.</p><pre>${json(chosen.map(item=>item.uri))}</pre><form id="storage-set-form">${field("name","Set name")}<button class="primary">Register selection and create set</button></form><pre id="registration-progress"></pre>`);
      $("#storage-set-form").onsubmit=event=>{event.preventDefault();safe(async()=>{const name=values(event.target).name.trim();if(!name)throw Error("Set name is required");const members=[];event.target.querySelector("button").disabled=true;for(const item of chosen){const record=await api("/api/v1/records","POST",{kind:item.kind,uri:item.uri,name:item.name});members.push(record.euid);$("#registration-progress").textContent="Registered EUIDs: "+members.join(", ");}const set=await api("/api/v1/records","POST",{kind:"set",name,member_euids:members});storageSelected.clear();location.assign("/records/"+enc(set.euid));});};return;
    }
    if(name==="share-invite"){modal(`<h2>Send login invitation</h2><p>This sends an email through shared DAYLILY login. The address must already be included in this share's audience.</p><form id="invite-form">${field("email","Recipient email","","email")}<button class="primary">Send invitation email</button></form>`);$("#invite-form").onsubmit=event=>{event.preventDefault();safe(async()=>{event.target.querySelector("button").disabled=true;const result=await api(`/api/v1/registry/shares/${enc(value)}/invite`,"POST",values(event.target));dialog.close();notice("Invitation status: "+(result.status||result.invitation_status||"recorded")+". Operation "+result.operation_euid);});};return;}
    if(name==="copy-share"){await navigator.clipboard.writeText(`${location.origin}/fetch/${enc(value)}${current.report_entrypoint?"/"+current.report_entrypoint.split("/").map(enc).join("/"):""}`);notice("Share URL copied. Recipients sign in with a verified email inside or outside DAYLILY.");return;}
    if(name==="version-history"){
      const path="/api/v1/records/"+enc(value);
      const history=await api(path+"/versions");
      const canEdit=current.capabilities.edit;
      const rows=history.versions.map(row=>
        "<p><label>"+(canEdit ? '<input name="file" type="checkbox" value="'+esc(row.euid)+'">' : "")+
        '<code>'+esc(row.version_id)+'</code> <a href="/records/'+enc(row.euid)+'">'+esc(row.euid)+'</a></label>'+
        '<br>'+esc(row.storage_uri)+'<br>Registered '+esc(date(row.created_at))+
        (row.retention_mode ? ' · '+esc(row.retention_mode)+' until '+esc(date(row.retain_until)) : "")+'</p>');
      modal('<h2>Version history</h2><form id="protection-form">'+rows.join("")+
        (canEdit ? '<p>Request AWS Object Lock for selected versions only. Compliance retention cannot be shortened.</p>'+
          '<label>Mode <select name="mode" required><option value="">Select mode</option><option>GOVERNANCE</option><option>COMPLIANCE</option></select></label>'+
          field("until","Retain until (local time)","","datetime-local")+
          '<button type="submit">Apply retention to selected versions</button>' : "")+
        '</form><pre id="retention-result"></pre>');
      if(!canEdit)return;
      const form=$("#protection-form");
      const requestKey=crypto.randomUUID();
      form.onsubmit=event=>{
        event.preventDefault();
        safe(async()=>{
          const selected=[...form.querySelectorAll("input[name=file]:checked")].map(input=>input.value);
          const fields=values(form);
          if(!fields.until||!selected.length)throw Error("Choose file versions and set an expiry.");
          const body={file_euids:selected,mode:fields.mode,retain_until:new Date(fields.until).toISOString()};
          const submit=form.querySelector("button");
          submit.disabled=true;
          try{
            const result=await api(path+"/retention","POST",body,{"Idempotency-Key":requestKey});
            $("#retention-result").textContent=JSON.stringify(result,null,2);
            if(result.status!=="protected"){submit.disabled=false;submit.textContent="Retry failed requests";}
          }catch(error){submit.disabled=false;throw error;}
        });
      };
      return;
    }
    if(name==="access-euid"){
      const mode=$("#read-mode")?.value;
      const path="/api/v1/records/"+enc(value);
      const reference=mode ? await api(path+"/read-references","POST",{read_mode:mode}) : null;
      const result=await api((reference ? "/api/v1/read-references/"+enc(reference.read_reference_euid) : path)+"/access","POST",{});
      if(result.url){
        const url=new URL(result.url);
        if(!["https:","http:"].includes(url.protocol))throw Error("Unsupported delivery URL");
        if(mode==="warn"){
          modal('<h2>Version comparison</h2><p>'+esc(result.change_status)+'</p><a class="button" href="'+esc(url.href)+'">Download current version</a>');
        }else location.assign(url.href);
      }else modal("<h2>EUID access</h2><pre>"+json(result)+"</pre>");
      return;
    }
    if(name==="object"){const item=listing[Number(value)],obj=await api(`/api/v1/storage/object?uri=${enc(item.uri)}`);modal(`<h2>${esc(item.name)}</h2><p class="mono">${esc(item.uri)}</p><div class="actions">${action("Download","storage-download",item.uri,"primary")}${writable?`<a class="button" href="/add?uri=${enc(item.uri)}&kind=object">Register</a>`:""}</div><pre>${json(obj)}</pre>`);return;}
    if(name==="storage-download"){const result=await api("/api/v1/storage/access","POST",{uri:value});location.assign(result.url);return;}
    if(name==="edit"){if(current.metadata===undefined){const result=await api(`/api/v1/records/${enc(value)}/metadata`);current.metadata=result.metadata;}modal(`<h2>Edit metadata</h2><form id="edit-form">${field("name","Name",current.name)}${area("description","Description",current.description||"")}${metadataForm(current.metadata)}<button class="primary">Save</button></form>`);$("#edit-form").onsubmit=event=>{event.preventDefault();safe(async()=>{const data=values(event.target);data.metadata=JSON.parse(data.metadata);await api(`/api/v1/records/${enc(value)}`,"PATCH",data);dialog.close();await render();notice("Metadata saved.");});};return;}
    if(name==="permissions"){modal(`<h2>Record permissions</h2><form id="permissions-form">${["metadata","download"].map(key=>`<h3>${key==="metadata"?"Metadata visibility":"Download access"}</h3><div class="field"><label>Audience</label><select name="${key}_scope">${["private","internal","recipients","authenticated"].map(scope=>`<option ${current.permissions[key].scope===scope?"selected":""}>${scope}</option>`).join("")}</select></div>${field(key+"_users","Emails",current.permissions[key].users.join(", "))}${field(key+"_domains","Domain suffixes",current.permissions[key].domains.join(", "))}`).join("")}${field("edit_users","Delegated editors",current.permissions.edit_users.join(", "))}${field("share_users","Delegated sharers",current.permissions.share_users.join(", "))}<button class="primary">Save permissions</button></form>`);$("#permissions-form").onsubmit=event=>{event.preventDefault();safe(async()=>{const form=values(event.target),data={edit_users:split(form.edit_users),share_users:split(form.share_users)};for(const key of ["metadata","download"])data[key]={scope:form[key+"_scope"],users:split(form[key+"_users"]),domains:split(form[key+"_domains"]),groups:current.permissions[key].groups};await api(`/api/v1/records/${enc(value)}/permissions`,"PATCH",data);dialog.close();await render();notice("Permissions updated.");});};return;}
    if(name==="revoke"){modal(`<h2>Revoke share</h2><p>Subsequent requests and new archive members are denied. An admitted file response may finish.</p><form id="revoke-share-form">${field("reason","Revocation reason")}<button class="danger">Revoke share</button></form>`);$("#revoke-share-form").onsubmit=event=>{event.preventDefault();safe(async()=>{await api(`/api/v1/registry/shares/${enc(value)}/revoke`,"POST",{reason:values(event.target).reason,policy_revision:current.policy_revision});dialog.close();await render();});};return;}
    if(name==="location-rebind"){if(!Number.isInteger(current.location_revision))throw Error("Current location revision is unavailable; refresh before rebinding.");const revision=current.location_revision;modal(`<h2>Rebind artifact location</h2><p>Dewey verifies equivalent content at the destination and records a location revision. Stable artifact and share identifiers remain. No objects are moved or deleted.</p><p>Reviewed location revision: ${revision}</p><form id="rebind-form">${field("storage_uri","Equivalent destination S3 URI")}${field("version_id","Destination object version ID (optional)")}${field("reason","Reason")}<button class="primary">Verify and rebind location</button></form>`);$("#rebind-form").onsubmit=event=>{event.preventDefault();safe(async()=>{event.target.querySelector("button").disabled=true;try{const data=values(event.target);data.expected_location_revision=revision;data.version_id=data.version_id||null;if(!data.reason.trim())throw Error("A rebind reason is required.");await api(`/api/v1/records/${enc(value)}/location-rebind`,"POST",data);dialog.close();await render();notice("Equivalent storage location verified and rebound.");}finally{event.target.querySelector("button").disabled=false;}});};return;}
    if(name==="token-revoke"){modal(`<h2>Confirm change</h2><p>Revoke this personal token?</p>${action("Confirm","token-revoke-confirmed",value,"danger")}`);return;}
    if(name==="token-revoke-confirmed"){await api(`/api/v1/account/tokens/${enc(value)}/revoke`,"POST",{});dialog.close();await render();return;}
    if(name==="member-add"){modal(`<h2>Add member</h2><form id="member-form">${field("euid","Existing Object or Prefix EUID")}<button class="primary">Add member</button></form>`);$("#member-form").onsubmit=event=>{event.preventDefault();safe(async()=>{await api(`/api/v1/records/${enc(value)}/members`,"POST",{artifact_euid:values(event.target).euid});dialog.close();await render();});};return;}
    if(name==="token-create"){modal(`<h2>Create personal token</h2><form id="token-form">${field("name","Token name")}<div class="field"><label>Token access</label><select name="role"><option value="READ_ONLY">Read only</option>${writable?'<option value="READ_WRITE">Read and write</option>':""}${admin?'<option value="ADMIN">Administrator</option>':""}</select></div>${field("lifetime_days","Lifetime in days (1–365)",30,"number")}<button class="primary">Create</button></form>`);$("#token-form").onsubmit=event=>{event.preventDefault();safe(async()=>{const data=values(event.target);data.lifetime_days=Number(data.lifetime_days);if(!Number.isInteger(data.lifetime_days)||data.lifetime_days<1||data.lifetime_days>365)throw Error("Token lifetime must be 1–365 days.");const result=await api("/api/v1/account/tokens","POST",data);modal(`<h2>Save your token</h2><p>This value is displayed once. Save it in a private file with mode 600.</p><textarea readonly aria-label="Personal API token">${esc(result.token)}</textarea><p>Expires ${esc(result.expires_at)}</p>`);});};return;}
    if(name==="filters"){modal(`<h2>Advanced metadata filters</h2><form id="filters-form">${area("filters","JSON filters",params().get("filters")||"[]","Use paths such as metadata.project, producer_system, or storage_kind. Operators: eq, neq, contains, in, exists, gte, lte.")}<button class="primary">Apply</button></form>`);$("#filters-form").onsubmit=event=>{event.preventDefault();safe(async()=>{const filters=JSON.parse(values(event.target).filters);if(!Array.isArray(filters))throw Error("Filters must be a JSON array");dialog.close();await navigate({filters:JSON.stringify(filters),page:1});});};return;}
    if(name==="share-edit") return window.DeweySharing.editor(current.target_euid,current);
  }
  async function render(){const activeGeneration=++generation;readControllers.forEach(controller=>controller.abort());readControllers.clear();inFlightReads.clear();loadedStorage=null;storageLoading=false;storageFilter="";content.setAttribute("aria-busy","true");try{if(["Library","Sets","Sharing"].includes(section))await library();else if(section==="Record")await record();else if(section==="S3 Browser")await storage();else if(section==="Add")await add();else if(section==="Share")await sharePage();else if(section==="Account")await account();else if(section==="Literature")await literature();else if(section==="Admin")await administration();}finally{if(activeGeneration===generation)content.setAttribute("aria-busy","false");}}
  async function safe(fn){try{await fn();}catch(error){if(error.name==="AbortError")return;notice(error.message||"Dewey could not complete this operation.",true);if(dialog.open){let n=$(".dialog-error",editor);if(!n){n=document.createElement("p");n.className="dialog-error";n.setAttribute("role","alert");editor.prepend(n);}n.textContent=error.message;}if(content.textContent.trim()==="Loading…")content.innerHTML='<section class="panel"><h2>Unable to load this view</h2><p>See the error above. You can use the navigation to return to the Library.</p></section>';}}
  document.addEventListener("click",event=>{const button=event.target.closest("[data-action]");if(button){event.preventDefault();safe(()=>handle(button.dataset.action,button.dataset.value));}});
  document.addEventListener("change",event=>{if(event.target.dataset.select){if(event.target.checked)selected.add(event.target.dataset.select);else selected.delete(event.target.dataset.select);}});
  $("#euid-lookup").onsubmit=event=>{event.preventDefault();const value=$("#lookup").value.trim();if(value)location.assign(`/records/${enc(value)}`);};
  window.addEventListener("popstate",()=>safe(render));
  window.DeweySharing.init({api, modal, safe, render, content, setCurrent:value=>{current=value;}});
  safe(render);
})();
