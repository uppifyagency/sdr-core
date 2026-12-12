"use strict";
const $ = selector => document.querySelector(selector);
const dialog = $("dialog");
const form = $("form");
let snapshot, draft, db, workspace;
const key = history.state?.draft || crypto.randomUUID();
history.replaceState({draft: key}, "");

function render() {
  const query = $("#search").value.trim().toLowerCase();
  const rows = $("#rows");
  rows.replaceChildren();
  const prospects = Object.values(snapshot.crm.prospects);
  for (const p of prospects) {
    if ($("#stage").value && $("#stage").value !== p.stage) continue;
    const values = [p.name, p.segment, p.country, p.website, ...p.contacts.flatMap(Object.values)];
    if (!values.join(" ").toLowerCase().includes(query)) continue;
    const row = rows.insertRow();
    const company = document.createElement("button");
    company.textContent = p.name;
    company.onclick = () => openEditor({revision: snapshot.revision, payload: p});
    const country = document.createElement("small");
    country.textContent = p.country;
    row.insertCell().append(company, country);
    const contact = row.insertCell();
    for (const person of p.contacts) {
      const email = document.createElement("small");
      email.textContent = person.email;
      contact.append(person.name || "", email);
    }
    row.insertCell().textContent = p.segment || "—";
    const stage = document.createElement("span");
    stage.className = p.stage;
    stage.textContent = p.stage.replaceAll("_", " ");
    row.insertCell().append(stage);
  }
  $("#count").textContent = rows.rows.length + " of " + prospects.length;
  $("#empty").hidden = !!rows.rows.length;
  $("#empty").textContent = prospects.length ? "No matching prospects." : "Create your first prospect or import a JSON file.";
}

async function refresh(message = "") {
  $("main").inert = $("#refresh").disabled = true;
  try {
    const response = await fetch("/api/state", {signal: AbortSignal.timeout(15000)});
    if (!response.ok) throw Error();
    const current = response.headers.get("X-SDR-Workspace");
    if (workspace && workspace !== current) {
      location.reload();
      return;
    }
    workspace = current;
    snapshot = await response.json();
    $("#revision").textContent = "Local · Revision " + snapshot.revision;
    $("#new").disabled = $("#import").disabled = $("#export").disabled = false;
    $("#status").textContent = message;
    render();
  } catch {
    snapshot = null;
    $("#revision").textContent = "Unavailable";
    $("#status").textContent = message + " Could not load the latest data. Try Refresh.";
    $("#new").disabled = $("#import").disabled = $("#export").disabled = true;
    $("#rows").replaceChildren();
    $("#empty").hidden = true;
    $("#count").textContent = "";
  } finally {
    $("main").inert = $("#refresh").disabled = false;
  }
}

// A history entry owns its draft. Recovery keeps the original revision, even after a reload.
function remember() {
  if (!db) return;
  const tx = db.transaction("drafts", "readwrite");
  const store = tx.objectStore("drafts");
  if (draft) store.put(draft, [workspace, key]);
  else store.delete([workspace, key]);
  tx.onabort = () => { $("#error").textContent = "Draft storage unavailable."; };
}

// Single-line controls strip newlines. Keep untouched imported fields verbatim.
const originals = new WeakMap();
function populate(group, record) {
  for (const input of group.querySelectorAll("input")) {
    const raw = record[input.name] ?? null;
    input.value = raw ?? "";
    originals.set(input, {raw, displayed: input.value});
  }
}

function addContact(person = {}) {
  const row = $("#contact").content.firstElementChild.cloneNode(true);
  populate(row, person);
  row.querySelector("button").onclick = () => {
    row.remove();
    capture();
  };
  $("#contacts").append(row);
}

function capture(persist = true) {
  const fields = group => Object.fromEntries([...group.querySelectorAll("input")].map(
    input => {
      const {raw, displayed} = originals.get(input);
      return [input.name, input.value === displayed ? raw : input.value || null];
    }
  ));
  const contacts = [...$("#contacts").children];
  for (const row of contacts) row.querySelector("button").disabled = contacts.length === 1;
  draft.payload = {...fields($("#company")), contacts: contacts.map(fields)};
  if (draft.id) draft.payload.prospectId = draft.id;
  draft.commandId = crypto.randomUUID();
  if (persist) remember();
}

function openEditor(record) {
  const p = record.payload;
  draft = {...record, id: record.id || p.id};
  $("#title").textContent = draft.id ? "Edit prospect" : "New prospect";
  $("#save").textContent = draft.id ? "Save changes" : "Save prospect";
  populate($("#company"), p);
  $("#contacts").replaceChildren();
  p.contacts.forEach(addContact);
  $("#contacts button").disabled = p.contacts.length === 1;
  $("#error").textContent = db ? "" : "Local draft recovery unavailable.";
  if (!record.commandId) capture(false);
  else $("#error").textContent = record.revision === snapshot.revision
    ? "Recovered local draft." : "Conflict: recovered an older draft. Copy your changes before reloading.";
  $("#latest").hidden = record.revision === snapshot.revision;
  dialog.showModal();
}

function closeEditor() {
  draft = null;
  remember();
  dialog.close();
}

async function post({revision, payload, commandId}) {
  const command = {type: payload.prospectId ? "edit_prospect" : "add_prospect",
    commandId, at: new Date().toISOString(), payload};
  const response = await fetch("/api/commands", {
    method: "POST", signal: AbortSignal.timeout(15000),
    headers: {"Content-Type": "application/json", "X-SDR-Workspace": workspace},
    body: JSON.stringify({revision, command})
  });
  const result = await response.json();
  if (response.headers.get("X-SDR-Workspace") !== workspace)
    throw Error("Workspace changed. Copy your draft and reload this page.");
  if (response.status === 409) throw Error("Conflict: another writer changed the CRM." +
    (draft ? " Reload latest to discard this draft." : ""));
  if (!response.ok) throw Error(result.error);
  return result.revision;
}

form.oninput = () => capture();
form.onsubmit = async event => {
  event.preventDefault();
  form.inert = true;
  try {
    await post(draft);
    closeEditor();
    $("#search").value = $("#stage").value = "";
    await refresh("Prospect saved.");
  } catch (error) {
    $("#error").textContent = error.message;
    $("#latest").hidden = false;
  } finally {
    form.inert = false;
  }
};
dialog.oncancel = event => {
  event.preventDefault();
  if (!form.inert) closeEditor();
};
$("#cancel").onclick = closeEditor;
$("#latest").onclick = () => {
  if (confirm("Discard your draft and load the latest data?")) {
    closeEditor();
    refresh();
  }
};
$("#new").onclick = () => openEditor({revision: snapshot.revision, payload: {contacts: [{}]}});
$("#add").onclick = () => { addContact(); capture(); $("#contacts").lastChild.querySelector("input").focus(); };
$("#refresh").onclick = () => refresh();
$("#stage").onchange = $("#search").oninput = () => { if (snapshot) render(); };

$("#export").onclick = () => {
  const records = Object.values(snapshot.crm.prospects).map(({name, website, country, segment, contacts}) =>
    ({name, website, country, segment, contacts}));
  const link = document.createElement("a");
  link.download = "prospects.json";
  link.href = URL.createObjectURL(new Blob([JSON.stringify(records, null, 2)], {type: "application/json"}));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 1000);
};
$("#import").onclick = () => $("#file").click();
$("#file").onchange = async event => {
  const file = event.target.files[0];
  if (!file) return;
  event.target.value = "";
  $("main").inert = $("#refresh").disabled = true;
  let revision = snapshot.revision;
  let count = 0;
  let message = "";
  try {
    const records = JSON.parse(await file.text());
    if (!Array.isArray(records) || records.some(p => !p || typeof p !== "object" || "prospectId" in p))
      throw Error("Expected an array of new prospects in export format.");
    if (!confirm("Add " + records.length + " new prospects? Import stops at the first error. Earlier additions are kept.")) return;
    for (const payload of records) {
      revision = await post({revision, payload, commandId: crypto.randomUUID()});
      count++;
    }
  } catch (error) {
    message = " Stopped: " + error.message;
  } finally {
    await refresh("Imported " + count + " prospects." + message);
  }
};

async function start() {
  document.body.inert = true;
  try {
    db = await new Promise((resolve, reject) => {
      const request = indexedDB.open("sdr-core", 1);
      request.onupgradeneeded = () => request.result.createObjectStore("drafts");
      request.onsuccess = () => resolve(request.result);
      request.onerror = reject;
    });
  } catch {
    db = null;
  }
  await refresh();
  if (db && snapshot) {
    const read = db.transaction("drafts").objectStore("drafts").get([workspace, key]);
    read.onsuccess = () => {
      document.body.inert = false;
      if (read.result) openEditor(read.result);
    };
    read.onerror = () => { document.body.inert = false; };
  } else {
    document.body.inert = false;
  }
}
start();
