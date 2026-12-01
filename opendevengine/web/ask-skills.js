import { button, el } from "./ui.js";

const ITEMS = "/api/customizations/items";
const MAX_SKILLS = 4;
const enc = encodeURIComponent;
const pin = ({ id, revision, digest }) => ({ id, revision, digest });
const shareKey = ({ version_id, host }) => JSON.stringify([version_id, host]);

export function createAskSkillPicker(request, { conversationId = null } = {}) {
  const noun = conversationId ? "note" : "skill";
  const plural = noun + "s";
  const label = conversationId ? "Memory notes" : "Skills";
  const pinKey = noun + "_pins";
  const shareField = noun + "_shares";
  const catalogScope = conversationId ? `&kind=note&conversation_id=${enc(conversationId)}` : "";
  const previewScope = conversationId ? `&conversation_id=${enc(conversationId)}` : "";
  const root = el("section", undefined, "ask-skills");
  root.setAttribute("aria-label", `${label} for this message`);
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

  const toggle = button(root, label, async () => {
    panel.hidden = !panel.hidden;
    toggle.setAttribute("aria-expanded", String(!panel.hidden));
    if (!panel.hidden) await loadCatalog();
  }, { variant: "ghost" });
  toggle.setAttribute("aria-expanded", "false");
  const count = el("span", "", "detail-muted");
  const more = button(null, `Load more ${plural}`, () => loadCatalog(true));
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
    destinations.replaceChildren(el("legend", `Share selected ${plural} for this send`));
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
      const remove = button(row, `Remove ${noun}`, () => {
        selected.delete(item.id);
        approved.clear();
        renderSelected();
      });
      remove.setAttribute("aria-label", `Remove ${noun} ${item.title}`);
      remove.disabled = locked;
      selectedList.append(row);
    }
    renderDestinations();
  }

  async function loadCatalog(append = false) {
    if (loading) return;
    loading = true;
    more.disabled = true;
    status.textContent = `Loading ${plural}…`;
    try {
      const page = await request(`${ITEMS}?limit=25${catalogScope}${append ? `&cursor=${enc(cursor)}` : ""}`);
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
      status.textContent = !append && !page.items.length
        ? conversationId ? "No current notes for this scope." : "No saved skills. Create one in Settings → Customizations." : "";
    } catch {
      status.textContent = `${label} could not be loaded. Close and reopen to try again.`;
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
      const item = await request(`${ITEMS}/${enc(id)}?revision=${revision}${previewScope}`);
      if (sequence !== previewSequence || locked) return;
      preview.append(el("strong", `${item.title} · revision ${item.revision}`), el("pre", item.text));
      if (conversationId) {
        const scope = item.scope_kind === "conversation" ? "This conversation" : item.scope_id;
        const expiry = item.expires_at ? ` · Expires ${new Date(item.expires_at).toLocaleString()}` : "";
        preview.append(el("p", `${scope} · Saved ${new Date(item.updated_at).toLocaleString()}${expiry}`, "detail-muted"));
      }
      if (item.revision > 1) button(preview, "Previous revision", () => showPreview(id, item.revision - 1));
      const attach = button(preview, "Attach this revision", () => {
        if (locked) return;
        if (selected.size >= MAX_SKILLS && !selected.has(item.id)) {
          status.textContent = `Choose up to four ${plural} for a message.`;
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
      if (sequence === previewSequence) status.textContent = `This ${noun} revision is unavailable.`;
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
      if (!Array.isArray(selection?.[pinKey])) return;
      if (Array.isArray(selection[shareField])) {
        for (const share of selection[shareField]) if (share?.version_id && share.host) approved.add(shareKey(share));
      }
      for (const ref of selection[pinKey]) {
        if (ref?.id && ref.revision && ref.digest) selected.set(ref.id, { ...ref, title: ref.id, text: "" });
      }
      renderSelected();
      await Promise.all(Array.from(selected.values(), async (ref) => {
        try {
          const item = await request(`${ITEMS}/${enc(ref.id)}?revision=${ref.revision}${previewScope}`);
          if (item.digest === ref.digest && selected.get(ref.id) === ref) selected.set(ref.id, item);
        } catch { /* Preserve the saved pin so the server can report a stale selection. */ }
      }));
      renderSelected();
    },
    selection() {
      if (!selected.size) return {};
      return {
        [pinKey]: Array.from(selected.values(), pin),
        [shareField]: Array.from(remoteDestinations()).filter(([key]) => approved.has(key)).map(([, { share }]) => share),
      };
    },
  };
}
