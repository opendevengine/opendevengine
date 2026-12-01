// Settings: section navigation, one-click GitHub setup via the App Manifest flow, privacy switch.
import assert from "node:assert/strict";
import { test } from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";
import { createBrowser, install, settle, visibleText } from "./dom.mjs";

const url = pathToFileURL(fileURLToPath(new URL("../../opendevengine/web/settings.js", import.meta.url))).href;
let loads = 0;

async function setup({ connections = [], localOnly = true, failLocal = false, onPrivacyChange, customizations } = {}) {
  const b = createBrowser("<!doctype html><html><body><main id=host></main></body></html>", { respond: () => ({ status: 404, body: {} }) });
  install(b);
  loads += 1;
  const mod = await import(`${url}?s=${loads}`);
  const calls = [];
  const request = async (path, method = "GET", body) => {
    calls.push([method, path, body]);
    if (path === "/api/github/connections") return { connections, summary: { status: connections.length ? "connected" : "disconnected" } };
    if (path === "/api/github/manifest/start") return { action: body.organization ? `https://github.com/organizations/${body.organization}/settings/apps/new` : "https://github.com/settings/apps/new",
      state: "STATE123", expires_at: 1, manifest: { name: "opendevengine-abc123", setup_url: "http://127.0.0.1:8765/api/github/callback" } };
    if (path === "/api/settings/model-roles" && method === "GET") return { roles: {}, settings: { local_only: localOnly } };
    if (path === "/api/settings/model-roles" && method === "PATCH") { if (failLocal) throw Object.assign(new Error("http_500. Check configuration."), { status: 500 }); return { settings: body }; }
    if (path.startsWith("/api/customizations/items")) return customizations(path, method, body);
    return {};
  };
  const sections = { github: b.document.createElement("section"), models: b.document.createElement("section"), agent: null, health: b.document.createElement("section") };
  sections.github.append("Existing GitHub controls");
  sections.health.append("Health cards");
  const submitted = [];
  const page = mod.createSettingsPage({ host: b.document.getElementById("host"), request, sections, submitForm: (form) => submitted.push(form), onPrivacyChange });
  return { b, mod, page, calls, submitted, host: b.document.getElementById("host") };
}

test("section navigation shows one section at a time", async () => {
  const { page, host } = await setup();
  const nav = host.querySelector("nav");
  assert.deepEqual(nav.querySelectorAll("a").map((a) => [a.textContent, a.getAttribute("href")]),
    [["GitHub", "#/settings/github"], ["AI providers", "#/settings/providers"], ["Customizations", "#/settings/customizations"], ["Privacy", "#/settings/privacy"], ["System health", "#/settings/health"]]);
  await page.show("health");
  assert.equal(nav.querySelector('a[aria-current="page"]').textContent, "System health");
  assert.match(visibleText(host), /Health cards/);
  assert.doesNotMatch(visibleText(host), /Existing GitHub controls/);
  await page.show("providers");
  assert.match(visibleText(host), /AI provider settings aren't available in this build\./);
  await page.show("models");  // old links land on AI providers
  assert.equal(nav.querySelector('a[aria-current="page"]').textContent, "AI providers");
});

test("Customizations saves, previews and deletes local skills with inert text", async () => {
  const itemsPath = "/api/customizations/items";
  const itemPath = itemsPath + "/skill_example";
  const revisions = [];
  const { b, page, host, calls } = await setup({
    customizations(path, method, body) {
      if (path === itemsPath + "?limit=25") return { items: revisions.slice(-1), next_cursor: null };
      if (method === "POST" || method === "PATCH") {
        const item = { id: "skill_example", revision: revisions.length + 1, title: body.title, text: body.text };
        revisions.push(item);
        return item;
      }
      if (path === itemPath + "?revision=1") return revisions[0];
      if (method === "GET" && path === itemPath) return revisions.at(-1);
      if (method === "DELETE") {
        revisions.length = 0;
        return { deleted: true };
      }
      assert.fail(`Unexpected request ${method} ${path}`);
    },
  });
  b.window.confirm = () => true;
  const findButton = (label) => host.querySelectorAll("button").find((item) => item.textContent === label);
  await page.show("customizations");
  await settle();
  assert.match(visibleText(host), /No skills saved/);
  const title = host.querySelector("input");
  const text = host.querySelector("textarea");
  const literalTitle = "<img src=x onerror=alert(1)>";
  const literalText = "</textarea><script>alert(1)</script>";
  title.value = literalTitle;
  text.value = literalText;
  await page.show("customizations");
  assert.equal(host.querySelector("textarea").value, literalText);
  findButton("Save skill").click();
  await settle();
  assert.deepEqual(calls.find(([method]) => method === "POST"), ["POST", itemsPath, { title: literalTitle, text: literalText }]);
  assert.ok(findButton(literalTitle));
  assert.equal(host.querySelector("img"), null);
  assert.equal(host.querySelector("script"), null);

  text.value = "Updated";
  findButton("Save new revision").click();
  await settle();
  assert.deepEqual(calls.find(([method]) => method === "PATCH"), ["PATCH", itemPath, { expected_revision: 1, title: literalTitle, text: "Updated" }]);
  findButton("Previous revision").click();
  await settle();
  assert.equal(text.readOnly, true);
  assert.equal(text.value, literalText);
  assert.equal(findButton("Save new revision").hidden, true);
  findButton("Load latest revision").click();
  await settle();
  assert.equal(text.readOnly, false);
  assert.equal(text.value, "Updated");
  findButton("Delete skill").click();
  await settle();
  assert.deepEqual(calls.find(([method]) => method === "DELETE"), ["DELETE", itemPath, { expected_revision: 2 }]);
  assert.match(visibleText(host), /No skills saved/);
});

test("Customizations keeps unsaved text when a revision changes elsewhere", async () => {
  const item = { id: "skill_example", revision: 1, title: "Review", text: "Original" };
  const { page, host } = await setup({
    customizations(path, method) {
      if (method === "PATCH") throw Object.assign(new Error("conflict"), { code: "conflict" });
      if (path.endsWith("?limit=25")) return { items: [item], next_cursor: null };
      return item;
    },
  });
  const click = (label) => host.querySelectorAll("button").find((element) => element.textContent === label).click();
  await page.show("customizations");
  await settle();
  click("Review");
  await settle();
  host.querySelector("textarea").value = "Draft update";
  click("Save new revision");
  await settle();
  assert.equal(host.querySelector("textarea").value, "Draft update");
  assert.match(visibleText(host), /This skill changed/);
});

test("GitHub callback status does not leak into other settings sections", async () => {
  const { page, host } = await setup();
  await page.show("github", { code: "connected" });
  assert.match(visibleText(host), /GitHub connected\./);
  await page.show("privacy", { code: "connected" });
  await settle();
  assert.doesNotMatch(visibleText(host), /GitHub connected\./);
});

test("Connect GitHub posts the manifest form to GitHub with the state", async () => {
  const { page, host, submitted, calls } = await setup();
  await page.show("github");
  await settle();
  assert.match(visibleText(host), /Existing GitHub controls/);
  assert.ok(host.querySelector(".existing-app").classList.contains("settings-flat-section"), "legacy controls use the flat settings section presentation");
  host.querySelectorAll("button").find((x) => x.textContent === "Connect GitHub").click();
  await settle();
  assert.deepEqual(calls.find(([, p]) => p === "/api/github/manifest/start"), ["POST", "/api/github/manifest/start", {}]);
  const form = submitted[0];
  assert.equal(form.getAttribute("method"), "post");
  assert.equal(form.getAttribute("action"), "https://github.com/settings/apps/new?state=STATE123");
  const field = form.querySelector('input[name="manifest"]');
  assert.equal(field.type, "hidden");
  assert.equal(JSON.parse(field.value).setup_url, "http://127.0.0.1:8765/api/github/callback");
});

test("Create under an organization sends the organization name", async () => {
  const { page, host, submitted, calls } = await setup();
  await page.show("github");
  await settle();
  host.querySelectorAll("button").find((x) => x.textContent === "Create under an organization").click();
  const org = host.querySelectorAll("input").find((x) => x.getAttribute("aria-label") === "Organization name");
  org.value = "acme-co";
  host.querySelectorAll("button").find((x) => x.textContent === "Connect GitHub").click();
  await settle();
  assert.deepEqual(calls.find(([, p]) => p === "/api/github/manifest/start")[2], { organization: "acme-co" });
  assert.equal(submitted[0].getAttribute("action"), "https://github.com/organizations/acme-co/settings/apps/new?state=STATE123");
});

test("a connected account hides Connect GitHub", async () => {
  const { page, host } = await setup({ connections: [{ id: "ghc", status: "connected", slug: "opendevengine-local" }] });
  await page.show("github");
  await settle();
  assert.equal(host.querySelectorAll("button").find((x) => x.textContent === "Connect GitHub"), undefined);
});

test("setup result codes become plain status lines", async () => {
  const { mod } = await setup();
  assert.equal(mod.githubStatusText("connected"), "GitHub connected.");
  assert.equal(mod.githubStatusText("manifest_created"), "App created. Now install it on your repositories.");
  assert.equal(mod.githubStatusText("manifest_state_invalid"), "GitHub setup failed: manifest state invalid. Try again.");
  assert.equal(mod.githubStatusText(""), null);
});

test("the privacy switch saves local-only immediately and reverts on failure", async () => {
  const ok = await setup();
  await ok.page.show("privacy");
  await settle();
  const control = ok.host.querySelector('[role="switch"]');
  assert.equal(control.getAttribute("aria-checked"), "true");
  control.click();
  await settle();
  assert.deepEqual(ok.calls.find(([m]) => m === "PATCH"), ["PATCH", "/api/settings/model-roles", { local_only: false }]);
  const bad = await setup({ failLocal: true });
  await bad.page.show("privacy");
  await settle();
  const failing = bad.host.querySelector('[role="switch"]');
  failing.click();
  await settle();
  assert.equal(failing.getAttribute("aria-checked"), "true");
  assert.match(visibleText(bad.host), /http_500/);
});

test("a created but not installed app offers Install on your repositories", async () => {
  const b = createBrowser("<!doctype html><html><body><main id=host></main></body></html>", { respond: () => ({ status: 404, body: {} }) });
  install(b);
  const mod = await import(`${url}?s=install`);
  const calls = [];
  const request = async (path, method = "GET", body) => {
    calls.push([method, path, body]);
    if (path === "/api/github/connections") return { connections: [{ id: "ghc_1", status: "configured", slug: "opendevengine-99fc7a" }] };
    if (path === "/api/github/connect") return { install_url: "https://github.com/apps/opendevengine-99fc7a/installations/new?state=abc", expires_at: 1 };
    return {};
  };
  const opened = [];
  const page = mod.createSettingsPage({ host: b.document.getElementById("host"), request, sections: { github: null }, navigate: (href) => opened.push(href) });
  await page.show("github", { code: "manifest_created" });
  await settle();
  const host = b.document.getElementById("host");
  assert.equal(host.querySelectorAll("button").find((x) => x.textContent === "Connect GitHub"), undefined);
  host.querySelectorAll("button").find((x) => x.textContent === "Install on your repositories").click();
  await settle();
  assert.deepEqual(calls.find(([, p]) => p === "/api/github/connect"), ["POST", "/api/github/connect", { connection_id: "ghc_1" }]);
  assert.deepEqual(opened, ["https://github.com/apps/opendevengine-99fc7a/installations/new?state=abc"]);
});

test("an install link that is not on github.com is refused", async () => {
  const b = createBrowser("<!doctype html><html><body><main id=host></main></body></html>", { respond: () => ({ status: 404, body: {} }) });
  install(b);
  const mod = await import(`${url}?s=badinstall`);
  const request = async (path) => path === "/api/github/connections" ? { connections: [{ id: "ghc_1", status: "configured" }] } : { install_url: "https://evil.example/apps/x", expires_at: 1 };
  const opened = [];
  const page = mod.createSettingsPage({ host: b.document.getElementById("host"), request, sections: { github: null }, navigate: (href) => opened.push(href) });
  await page.show("github");
  await settle();
  const host = b.document.getElementById("host");
  host.querySelectorAll("button").find((x) => x.textContent === "Install on your repositories").click();
  await settle();
  assert.deepEqual(opened, []);
  assert.match(visibleText(host), /Invalid installation destination/);
});

test("without key storage there is no Connect button, only the reason", async () => {
  const b = createBrowser("<!doctype html><html><body><main id=host></main></body></html>", { respond: () => ({ status: 404, body: {} }) });
  install(b);
  const mod = await import(`${url}?s=nostorage`);
  const request = async (path) => path === "/api/github/connections" ? { connections: [], can_configure: false } : {};
  const page = mod.createSettingsPage({ host: b.document.getElementById("host"), request, sections: { github: null } });
  await page.show("github");
  await settle();
  const host = b.document.getElementById("host");
  assert.equal(host.querySelectorAll("button").find((x) => x.textContent === "Connect GitHub"), undefined);
  assert.match(visibleText(host), /GitHub setup needs saved storage and an unlocked secure key store\. Start OpenDevEngine with --data-dir and unlock your keychain\./);
  assert.match(mod.githubStatusText("manifest_key_not_saved"), /The App was created on GitHub but its key wasn't saved/);
});

test("a saved privacy change tells the page so the coding agent can re-read the policy; a failed one does not", async () => {
  const changes = [];
  const ok = await setup({ onPrivacyChange: (next) => changes.push(next) });
  await ok.page.show("privacy");
  await settle();
  ok.host.querySelector('[role="switch"]').click();
  await settle();
  assert.deepEqual(changes, [false]);
  const failed = [];
  const bad = await setup({ failLocal: true, onPrivacyChange: (next) => failed.push(next) });
  await bad.page.show("privacy");
  await settle();
  bad.host.querySelector('[role="switch"]').click();
  await settle();
  assert.deepEqual(failed, []);
});
