import { button, createModal, el } from "./ui.js";

const ITEMS = "/api/customizations/items";
const TITLE_BYTES = 120;
const TEXT_BYTES = 8192;

function field(label, control) {
  const wrapper = el("label", label, "setting-field");
  wrapper.append(control);
  return wrapper;
}

export function createCustomizationsSection(request) {
  const root = createLibrarySection(request, "skill");
  let notes;
  button(root, "Memory notes", () => {
    if (!notes) {
      notes = createLibrarySection(request, "note");
      root.append(notes);
    } else {
      notes.hidden = !notes.hidden;
    }
  });
  return root;
}

function expiryInput() {
  const input = el("input");
  input.type = "datetime-local";
  return input;
}

function expiryValue(input) {
  return input.value ? new Date(input.value).getTime() : null;
}

function expiryDisplay(expiresAt) {
  if (expiresAt == null) return "";
  const date = new Date(expiresAt);
  return new Date(expiresAt - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

export function openMemoryNoteEditor(request, scopes, trigger) {
  const modal = createModal({ title: "Save note" });
  const title = el("input");
  const text = el("textarea");
  const expiry = expiryInput();
  const choice = el("select");
  const status = el("p", "", "detail-muted");
  status.setAttribute("role", "status");
  for (const [index, scope] of scopes.entries()) {
    const option = el("option", scope.label);
    option.value = String(index);
    choice.append(option);
  }
  choice.value = "0";
  modal.body.append(field("Title", title), field("Note", text), field("Scope", choice),
    field("Expires (optional)", expiry), status);
  let saving = false;
  button(modal.footer, "Cancel", () => modal.close(null));
  button(modal.footer, "Save note", async (_event, control) => {
    if (saving) return;
    if (!title.value.trim() || !text.value.trim()) {
      status.textContent = "Enter a title and note.";
      return;
    }
    const {label, ...scope} = scopes[Number(choice.value)];
    saving = control.disabled = true;
    try {
      await request(ITEMS, "POST", {kind: "note", title: title.value, text: text.value,
        expires_at: expiryValue(expiry), ...scope});
      modal.close(true);
    } catch (error) {
      status.textContent = error.code === "conflict"
        ? "The conversation scope changed. Reopen this editor to review it."
        : "Could not save note. Check its scope, length and expiry.";
    } finally {
      saving = control.disabled = false;
    }
  }, { variant: "primary" });
  modal.open(trigger);
  return modal.closed;
}

function createLibrarySection(request, kind) {
  const note = kind === "note";
  const word = note ? "Note" : "Skill";
  const plural = kind + "s";
  const section = el("section", undefined, "setting-card skill-library");
  const list = el("ul", undefined, "skill-list");
  const listStatus = el("p", "", "detail-muted");
  listStatus.setAttribute("role", "status");
  const editor = el("form", undefined, "skill-editor");
  const heading = el("h3", `New ${kind}`);
  const title = el("input");
  const text = el("textarea");
  title.required = true;
  text.required = true;
  text.rows = 8;
  const revision = el("p", "", "detail-muted");
  const expiry = expiryInput();
  const status = el("p", "", "detail-muted");
  status.setAttribute("role", "status");
  const actions = el("div", undefined, "form-actions");
  const save = el("button", "Save skill", "btn btn-primary");
  save.type = "submit";
  actions.append(save);
  const previous = button(actions, "Previous revision", () => open(skill.id, skill.revision - 1));
  const latest = button(actions, "Load latest revision", () => open(skill.id));
  const remove = button(actions, `Delete ${kind}`, deleteSkill);
  editor.append(heading, field("Title", title), field(note ? "Note" : "Instructions", text), revision);
  if (note) editor.append(field("Expires (optional)", expiry));
  editor.append(actions, status);

  let cursor = null;
  let skill = null;
  let viewingHistory = false;
  let busy = false;
  let listRequest = 0;
  const add = button(null, "New skill", () => choose(() => { show(null); title.focus(); }));
  const more = button(null, `Load more ${plural}`, () => loadList(true));
  const refresh = button(null, `Refresh ${plural}`, () => loadList());
  more.hidden = true;
  refresh.hidden = true;
  section.append(el("h2", note ? "Memory notes" : "Customizations"),
    el("p", note ? "To create a scoped note, open a saved Ask conversation and choose Save note."
      : "Save reusable instructions in this workspace. Keep credentials out of skill text.", "detail-muted"));
  if (!note) section.append(add);
  section.append(listStatus, list, more, refresh, editor);

  function syncControls() {
    const readOnly = busy || viewingHistory;
    title.readOnly = readOnly;
    text.readOnly = readOnly;
    expiry.disabled = readOnly;
    save.disabled = readOnly;
    save.hidden = viewingHistory;
    add.disabled = busy;
    previous.disabled = busy;
    latest.disabled = busy;
    remove.disabled = busy;
    previous.hidden = !skill || skill.revision <= 1;
    latest.hidden = !skill;
    remove.hidden = !skill || viewingHistory;
  }

  function show(item, history = false) {
    skill = item;
    editor.hidden = note && !item;
    viewingHistory = history;
    heading.textContent = !item ? `New ${kind}` : history ? `Preview ${kind}` : `Edit ${kind}`;
    title.value = item?.title ?? "";
    text.value = item?.text ?? "";
    expiry.value = expiryDisplay(item?.expires_at);
    revision.textContent = item ? `Revision ${item.revision}${note ? ` · ${item.scope_kind} · ${item.scope_id}` : ""}` : "";
    save.textContent = item ? "Save new revision" : "Save skill";
    status.textContent = "";
    syncControls();
  }

  function choose(action) {
    if (busy) return;
    const dirty = title.value !== (skill?.title ?? "") || text.value !== (skill?.text ?? "")
      || (note && expiry.value !== expiryDisplay(skill?.expires_at));
    if (!dirty || window.confirm(`Discard unsaved ${kind} edits?`)) return action();
  }

  async function perform(action, failure) {
    busy = true;
    status.textContent = "";
    syncControls();
    try {
      await action();
    } catch (error) {
      status.textContent = error.code === "conflict"
        ? `This ${kind} changed. Copy any edits you want to keep, then load the latest revision.`
        : error.code === "skill_contains_credential" ? `Remove the credential from the ${kind} and try again.`
        : failure;
    } finally {
      busy = false;
      syncControls();
    }
  }

  async function loadList(append = false) {
    const sequence = ++listRequest;
    more.disabled = true;
    refresh.hidden = true;
    listStatus.textContent = `Loading ${plural}…`;
    try {
      const query = `?limit=25${note ? "&kind=note" : ""}${append ? `&cursor=${encodeURIComponent(cursor)}` : ""}`;
      const page = await request(ITEMS + query);
      if (sequence !== listRequest) return;
      if (!append) list.replaceChildren();
      for (const item of page.items) {
        const row = el("li");
        button(row, item.title, () => open(item.id), { variant: "ghost" });
        list.append(row);
      }
      cursor = page.next_cursor;
      more.hidden = !cursor;
      listStatus.textContent = !append && !page.items.length ? `No ${plural} saved.` : "";
    } catch {
      if (sequence === listRequest) {
        listStatus.textContent = `${word}s could not be loaded.`;
        refresh.hidden = false;
      }
    } finally {
      if (sequence === listRequest) more.disabled = false;
    }
  }

  function open(id, version = null) {
    return choose(() => perform(async () => {
      const path = `${ITEMS}/${encodeURIComponent(id)}`;
      const item = await request(version === null ? path : `${path}?revision=${version}`);
      show(item, version !== null);
    }, `This ${kind} revision could not be loaded.`));
  }

  function deleteSkill() {
    if (busy || !window.confirm(`Delete this ${kind} and all its revisions? Workspace backups require separate handling.`)) return;
    return perform(async () => {
      await request(`${ITEMS}/${encodeURIComponent(skill.id)}`, "DELETE", { expected_revision: skill.revision });
      show(null);
      await loadList();
      (note ? listStatus : status).textContent = `${word} deleted.`;
    }, `The ${kind} could not be deleted. Refresh to check saved state.`);
  }

  editor.addEventListener("submit", (event) => {
    event.preventDefault();
    if (busy || viewingHistory || (note && !skill)) return;
    const payload = { title: title.value, text: text.value };
    if (note && expiry.value !== expiryDisplay(skill?.expires_at)) payload.expires_at = expiryValue(expiry);
    const utf8 = new TextEncoder();
    if (!payload.title.trim() || !payload.text.trim() || utf8.encode(payload.title).length > TITLE_BYTES
        || utf8.encode(payload.text).length > TEXT_BYTES) {
      status.textContent = "Enter a title of up to 120 UTF-8 bytes and instructions of up to 8 KiB.";
      return;
    }
    perform(async () => {
      const item = skill
        ? await request(`${ITEMS}/${encodeURIComponent(skill.id)}`, "PATCH", { ...payload, expected_revision: skill.revision })
        : await request(ITEMS, "POST", payload);
      show(item);
      status.textContent = `${word} saved.`;
      await loadList();
    }, `The ${kind} could not be saved. Refresh to check saved state.`);
  });

  show(null);
  loadList();
  return section;
}
