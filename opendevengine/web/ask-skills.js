import { button, el } from "./ui.js";

const ITEMS = "/api/customizations/items";
const MAX_SKILLS = 4;
const enc = encodeURIComponent;
const pin = ({ id, revision, digest }) => ({ id, revision, digest });
const shareKey = ({ version_id, host }) => JSON.stringify([version_id, host]);

export function createAskSkillPicker(request) {
  const root = el("section", undefined, "ask-skills");
  root.setAttribute("aria-label", "Skills for this message");
  const panel = el("div", undefined, "ask-skills-panel");
  panel.hidden = true;
  const selectedList = el("div");
  const destinations = el("fieldset");
  destinations.hidden = true;
  const catalog = el("div", undefined, "ask-skills-list");
  const preview = el("div");
  const status = el("p", "", "detail-muted");
  status.setAttribute("role", "status");
  const selected = new Map();
  const approved = new Set();
  let roles = {};
  let locked = false;
  let cursor = null;
  let loading = false;
  let previewSequence = 0;

  const toggle = button(root, "Skills", async () => {
    panel.hidden = !panel.hidden;
    toggle.setAttribute("aria-expanded", String(!panel.hidden));
    if (!panel.hidden) await loadCatalog();
  }, { variant: "ghost" });
  toggle.setAttribute("aria-expanded", "false");
  const count = el("span", "", "detail-muted");
  const more = button(null, "Load more skills", () => loadCatalog(true));
  more.hidden = true;
  panel.append(catalog, more, preview, status);
  root.append(count, selectedList, destinations, panel);

  function remoteDestinations() {
    const unique = new Map();
    for (const role of [roles.ask, roles.planning]) {
      if (role?.destination?.kind !== "remote" || !role.version_id || !role.destination.host) continue;
      const share = { version_id: role.version_id, host: role.destination.host };
      unique.set(shareKey(share), { share, model: role.model });
    }
    return unique;
  }

  function renderDestinations() {
    const remotes = remoteDestinations();
    destinations.hidden = locked || !selected.size || remotes.size === 0;
    destinations.replaceChildren(el("legend", "Share selected skills for this send"));
    for (const [key, { share, model }] of remotes) {
      const label = el("label");
      const checkbox = el("input");
      checkbox.type = "checkbox";
      checkbox.checked = approved.has(key);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) approved.add(key);
        else approved.delete(key);
      });
      label.append(checkbox, document.createTextNode(`Share with ${share.host}${model ? ` (${model})` : ""}`));
      destinations.append(label);
    }
  }

  function renderSelected() {
    count.textContent = selected.size ? ` ${selected.size} selected` : "";
    selectedList.replaceChildren();
    for (const item of selected.values()) {
      const row = el("details");
      row.append(el("summary", `${item.title} · revision ${item.revision}`), el("pre", item.text));
      const remove = button(row, "Remove skill", () => {
        selected.delete(item.id);
        approved.clear();
        renderSelected();
      });
      remove.setAttribute("aria-label", `Remove skill ${item.title}`);
      remove.disabled = locked;
      selectedList.append(row);
    }
    renderDestinations();
  }

  async function loadCatalog(append = false) {
    if (loading) return;
    loading = true;
    more.disabled = true;
    status.textContent = "Loading skills…";
    try {
      const page = await request(`${ITEMS}?limit=25${append ? `&cursor=${enc(cursor)}` : ""}`);
      if (!append) {
        catalog.replaceChildren();
        preview.replaceChildren();
        ++previewSequence;
      }
      for (const item of page.items) {
        button(catalog, item.title, () => showPreview(item.id, item.revision), { variant: "ghost" });
      }
      cursor = page.next_cursor;
      more.hidden = !cursor;
      status.textContent = !append && !page.items.length ? "No saved skills. Create one in Settings → Customizations." : "";
    } catch {
      status.textContent = "Skills could not be loaded. Close and reopen Skills to try again.";
    } finally {
      loading = false;
      more.disabled = false;
    }
  }

  async function showPreview(id, revision) {
    const sequence = ++previewSequence;
    preview.replaceChildren();
    status.textContent = "Loading revision…";
    try {
      const item = await request(`${ITEMS}/${enc(id)}?revision=${revision}`);
      if (sequence !== previewSequence || locked) return;
      preview.append(el("strong", `${item.title} · revision ${item.revision}`), el("pre", item.text));
      if (item.revision > 1) button(preview, "Previous revision", () => showPreview(id, item.revision - 1));
      const attach = button(preview, "Attach this revision", () => {
        if (locked) return;
        if (selected.size >= MAX_SKILLS && !selected.has(item.id)) {
          status.textContent = "Choose up to four skills for a message.";
          return;
        }
        selected.set(item.id, item);
        approved.clear();
        renderSelected();
        preview.replaceChildren();
        status.textContent = "";
        panel.hidden = true;
        toggle.setAttribute("aria-expanded", "false");
        toggle.focus();
      }, { variant: "primary" });
      attach.focus();
      status.textContent = "";
    } catch {
      if (sequence === previewSequence) status.textContent = "This skill revision is unavailable.";
    }
  }

  return {
    root,
    setRoles(settings) {
      roles = settings?.roles ?? {};
      renderDestinations();
    },
    setLocked(value) {
      if (locked === value) return;
      locked = value;
      toggle.disabled = value;
      if (value) {
        panel.hidden = true;
        toggle.setAttribute("aria-expanded", "false");
      }
      renderSelected();
    },
    async restore(selection) {
      if (!Array.isArray(selection?.skill_pins)) return;
      if (Array.isArray(selection.skill_shares)) {
        for (const share of selection.skill_shares) if (share?.version_id && share.host) approved.add(shareKey(share));
      }
      for (const ref of selection.skill_pins) {
        if (ref?.id && ref.revision && ref.digest) selected.set(ref.id, { ...ref, title: ref.id, text: "" });
      }
      renderSelected();
      await Promise.all(Array.from(selected.values(), async (ref) => {
        try {
          const item = await request(`${ITEMS}/${enc(ref.id)}?revision=${ref.revision}`);
          if (item.digest === ref.digest && selected.get(ref.id) === ref) selected.set(ref.id, item);
        } catch { /* Preserve the saved pin so the server can report a stale selection. */ }
      }));
      renderSelected();
    },
    selection() {
      if (!selected.size) return {};
      return {
        skill_pins: Array.from(selected.values(), pin),
        skill_shares: Array.from(remoteDestinations()).filter(([key]) => approved.has(key)).map(([, { share }]) => share),
      };
    },
  };
}
