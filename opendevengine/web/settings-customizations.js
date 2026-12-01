import { button, el } from "./ui.js";

const ITEMS = "/api/customizations/items";
const TITLE_BYTES = 120;
const TEXT_BYTES = 8192;

function field(label, control) {
  const wrapper = el("label", label, "setting-field");
  wrapper.append(control);
  return wrapper;
}

export function createCustomizationsSection(request) {
  const section = el("section", undefined, "setting-card skill-library");
  const list = el("ul", undefined, "skill-list");
  const listStatus = el("p", "", "detail-muted");
  listStatus.setAttribute("role", "status");
  const editor = el("form", undefined, "skill-editor");
  const heading = el("h3", "New skill");
  const title = el("input");
  const text = el("textarea");
  title.required = true;
  text.required = true;
  text.rows = 8;
  const revision = el("p", "", "detail-muted");
  const status = el("p", "", "detail-muted");
  status.setAttribute("role", "status");
  const actions = el("div", undefined, "form-actions");
  const save = el("button", "Save skill", "btn btn-primary");
  save.type = "submit";
  actions.append(save);
  const previous = button(actions, "Previous revision", () => open(skill.id, skill.revision - 1));
  const latest = button(actions, "Load latest revision", () => open(skill.id));
  const remove = button(actions, "Delete skill", deleteSkill);
  editor.append(heading, field("Title", title), field("Instructions", text), revision, actions, status);

  let cursor = null;
  let skill = null;
  let viewingHistory = false;
  let busy = false;
  let listRequest = 0;
  const add = button(null, "New skill", () => choose(() => { show(null); title.focus(); }));
  const more = button(null, "Load more skills", () => loadList(true));
  const refresh = button(null, "Refresh skills", () => loadList());
  more.hidden = true;
  refresh.hidden = true;
  section.append(el("h2", "Customizations"),
    el("p", "Save reusable instructions in this workspace. Keep credentials out of skill text.", "detail-muted"),
    add, listStatus, list, more, refresh, editor);

  function syncControls() {
    const readOnly = busy || viewingHistory;
    title.readOnly = readOnly;
    text.readOnly = readOnly;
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
    viewingHistory = history;
    heading.textContent = !item ? "New skill" : history ? "Preview skill" : "Edit skill";
    title.value = item?.title ?? "";
    text.value = item?.text ?? "";
    revision.textContent = item ? `Revision ${item.revision}` : "";
    save.textContent = item ? "Save new revision" : "Save skill";
    status.textContent = "";
    syncControls();
  }

  function choose(action) {
    if (busy) return;
    const dirty = title.value !== (skill?.title ?? "") || text.value !== (skill?.text ?? "");
    if (!dirty || window.confirm("Discard unsaved skill edits?")) return action();
  }

  async function perform(action, failure) {
    busy = true;
    status.textContent = "";
    syncControls();
    try {
      await action();
    } catch (error) {
      status.textContent = error.code === "conflict"
        ? "This skill changed. Copy any edits you want to keep, then load the latest revision."
        : error.code === "skill_contains_credential" ? "Remove the credential from the skill and try again."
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
    listStatus.textContent = "Loading skills…";
    try {
      const query = append ? `?limit=25&cursor=${encodeURIComponent(cursor)}` : "?limit=25";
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
      listStatus.textContent = !append && !page.items.length ? "No skills saved." : "";
    } catch {
      if (sequence === listRequest) {
        listStatus.textContent = "Skills could not be loaded.";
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
    }, "This skill revision could not be loaded."));
  }

  function deleteSkill() {
    if (busy || !window.confirm("Delete this skill and all its revisions? Workspace backups require separate handling.")) return;
    return perform(async () => {
      await request(`${ITEMS}/${encodeURIComponent(skill.id)}`, "DELETE", { expected_revision: skill.revision });
      show(null);
      status.textContent = "Skill deleted.";
      await loadList();
    }, "The skill could not be deleted. Refresh to check saved state.");
  }

  editor.addEventListener("submit", (event) => {
    event.preventDefault();
    if (busy || viewingHistory) return;
    const payload = { title: title.value, text: text.value };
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
      status.textContent = "Skill saved.";
      await loadList();
    }, "The skill could not be saved. Refresh to check saved state.");
  });

  show(null);
  loadList();
  return section;
}
