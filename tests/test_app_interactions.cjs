const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8");

class Element {
  constructor(attributes = {}) {
    this.attributes = new Map(Object.entries(attributes));
    this.dataset = {};
    this.listeners = {};
    this.children = [];
    this.disabled = false;
    this.textContent = "Try download";
    this.classList = { add() {}, remove() {}, toggle() {} };
  }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  setAttribute(name, value) { this.attributes.set(name, value); }
  hasAttribute(name) { return this.attributes.has(name); }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  closest() { return this.container; }
  insertAdjacentElement(position, element) { this.nextElementSibling = element; }
  focus() { this.focused = true; }
  select() { this.selected = true; }
  blur() { this.focused = false; }
}

function harness() {
  const search = new Element();
  const listeners = {};
  const selectors = { "#global-search": search };
  const navigation = [];
  const document = {
    activeElement: null,
    querySelector: (selector) => selectors[selector] ?? null,
    querySelectorAll: () => [],
    addEventListener: (name, callback) => { listeners[name] = callback; },
    createElement: () => new Element(),
  };
  const context = vm.createContext({
    document, URLSearchParams,
    window: {
      confirm: () => true,
      location: {
        href: "http://localtube.test/missing-media",
        assign: (url) => navigation.push(url),
        reload: () => navigation.push("reload"),
      },
    },
    setTimeout: (callback) => { queueMicrotask(callback); return 1; },
    clearTimeout() {},
    fetch: async () => { throw new Error("Unexpected network request"); },
  });
  vm.runInContext(source, context);
  return { context, document, listeners, selectors, navigation, search };
}

function keyEvent(key, overrides = {}) {
  return {
    key, ctrlKey: false, metaKey: false, altKey: false, shiftKey: false,
    prevented: false,
    preventDefault() { this.prevented = true; },
    ...overrides,
  };
}

function button(attributes = {}) {
  const element = new Element(attributes);
  element.container = new Element();
  return element;
}

function jsonResponse(data, status = 200) {
  return { status, ok: status >= 200 && status < 300, json: async () => data };
}

test("search shortcuts focus the input and Escape releases it", () => {
  const { listeners, search } = harness();
  for (const event of [keyEvent("/"), keyEvent("k", { ctrlKey: true }), keyEvent("K", { metaKey: true })]) {
    listeners.keydown(event);
    assert.equal(event.prevented, true);
    assert.equal(search.focused, true);
    assert.equal(search.selected, true);
  }
  search.listeners.keydown(keyEvent("Escape"));
  assert.equal(search.focused, false);
});

test("typing in controls does not trigger search or pagination shortcuts", () => {
  const { document, listeners, search, selectors, navigation } = harness();
  selectors["#next-page"] = { href: "/?page=2" };
  for (const active of [{ tagName: "INPUT" }, { tagName: "TEXTAREA" },
                        { tagName: "SELECT" }, { isContentEditable: true }]) {
    document.activeElement = active;
    for (const key of ["/", "]"]) {
      const event = keyEvent(key);
      listeners.keydown(event);
      assert.equal(event.prevented, false);
    }
  }
  assert.equal(search.focused, undefined);
  assert.deepEqual(navigation, []);
});

test("pagination shortcuts follow the available page links", () => {
  const { listeners, selectors, navigation } = harness();
  selectors["#prev-page"] = { href: "/?q=orbit&page=1" };
  selectors["#next-page"] = { href: "/?q=orbit&page=3" };
  listeners.keydown(keyEvent("["));
  listeners.keydown(keyEvent("]"));
  delete selectors["#next-page"];
  listeners.keydown(keyEvent("]"));
  assert.deepEqual(navigation, ["/?q=orbit&page=1", "/?q=orbit&page=3"]);
});

test("bulk retry preserves and encodes search and collection names", () => {
  const { context } = harness();
  const target = button({
    "data-q": "space & stars", "data-source": "playlists",
    "data-collection-name": "Canal & música",
  });
  const url = new URL(context.buildBulkRetryUrl(target), "http://localtube.test");
  assert.equal(url.pathname, "/api/download/missing/all");
  assert.equal(url.searchParams.get("q"), "space & stars");
  assert.equal(url.searchParams.get("collection_name"), "Canal & música");
  assert.equal(url.searchParams.get("source"), "playlists");
  assert.equal(context.buildBulkRetryUrl(button()), "/api/download/missing/all");
});

test("cancelling a bulk retry sends no request and leaves its button usable", async () => {
  const { context } = harness();
  const target = button();
  let requests = 0;
  context.window.confirm = () => false;
  context.fetch = async () => { requests += 1; };
  await context.startBulkRetry(target);
  assert.equal(requests, 0);
  assert.equal(target.disabled, false);
  assert.equal(target.container.nextElementSibling, undefined);
});

test("server errors retain their actionable message", async () => {
  const { context } = harness();
  await assert.rejects(context.parseJsonResponse(jsonResponse({ detail: "Media disk is unavailable" }, 503)),
                       /Media disk is unavailable/);
  await assert.rejects(context.parseJsonResponse(jsonResponse({}, 404)), /Request failed \(404\)/);
});

test("a successful single retry posts, polls its job, and refreshes the library", async () => {
  const { context, navigation } = harness();
  const target = button({ "data-video-id": "17" });
  const requests = [];
  context.fetch = async (url, options = {}) => {
    requests.push([url, options.method || "GET"]);
    return url === "/api/download/missing/17"
      ? jsonResponse({ job_id: "job-17" })
      : jsonResponse({ status: "completed", total: 1, done: 1, ok: 1, failed: 0 });
  };
  await context.startSingleRetry(target);
  assert.deepEqual(requests, [["/api/download/missing/17", "POST"], ["/api/download/jobs/job-17", "GET"]]);
  assert.deepEqual(navigation, ["reload"]);
  assert.equal(target.disabled, false);
  assert.equal(target.textContent, "Try download");
});

test("a failed single download keeps its details visible without refreshing", async () => {
  const { context, navigation } = harness();
  const target = button({ "data-video-id": "17" });
  context.fetch = async (url) => url.includes("/jobs/")
    ? jsonResponse({ status: "completed", total: 1, ok: 0, failed: 1, results: [{ detail: "Video unavailable" }] })
    : jsonResponse({ job_id: "failed-download" });
  await context.startSingleRetry(target);
  assert.match(target.container.nextElementSibling.children[0].textContent, /Video unavailable/);
  assert.equal(target.disabled, false);
  assert.deepEqual(navigation, []);
});

test("connection errors restore the download button and offer a retry", async () => {
  const { context } = harness();
  const target = button({ "data-video-id": "17" });
  context.fetch = async () => { throw new Error("Connection interrupted"); };
  await context.startSingleRetry(target);
  assert.equal(target.disabled, false);
  assert.equal(target.textContent, "Try download");
  assert.match(target.container.nextElementSibling.children[0].textContent, /Connection interrupted.*retry/);
});

test("polling a failed download job exposes its error", async () => {
  const { context } = harness();
  context.fetch = async () => jsonResponse({ status: "failed", error: "Download worker stopped" });
  await assert.rejects(context.pollDownloadJob("failed-job", "Retrying"), /Download worker stopped/);
});
