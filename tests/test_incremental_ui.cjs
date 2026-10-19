const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() {
    this.dataset = {};
    this.style = {};
    this.value = "";
    this.checked = false;
    this.textContent = "";
    this.listeners = {};
    this.classList = { add() {}, remove() {}, toggle() {} };
  }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  setAttribute() {}
  replaceChildren() {}
}

function panel() {
  const nodes = {};
  for (const name of ["start", "state", "summary", "current", "progress-fill", "log",
                       "error", "error-message", "issues", "issue-count", "issue-list",
                       "collection", "full"]) {
    nodes[`[data-reindex-${name}]`] = new Element();
  }
  nodes[".reindex-progress-track"] = new Element();
  nodes["[data-reindex-start]"].textContent = "Run reindexing";
  return { nodes, dataset: {}, querySelector: (selector) => nodes[selector] };
}

const context = vm.createContext({
  document: {
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
  },
  window: { confirm: () => true, location: { reload() {} } },
  URLSearchParams,
  setTimeout: () => 0,
  clearTimeout() {},
});
vm.runInContext(fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8"), context);

(async () => {
  const controls = panel();
  assert.equal(context.buildReindexUrl(controls), "/api/reindex/start");
  assert.equal(context.buildReindexUrl({ querySelector: () => null }), "/api/reindex/start");

  controls.nodes["[data-reindex-full]"].checked = true;
  assert.equal(context.buildReindexUrl(controls), "/api/reindex/start?full=true");

  controls.nodes["[data-reindex-collection]"].value = "channels/Música & science/Part 1";
  const target = new URL(context.buildReindexUrl(controls), "http://test");
  assert.equal(target.searchParams.get("source"), "channels");
  assert.equal(target.searchParams.get("collection_name"), "Música & science/Part 1");
  assert.equal(target.searchParams.get("full"), "true");
  assert.equal([...target.searchParams].length, 3);

  context.renderReindexJob(controls, {
    status: "completed", collections_done: 1, collections_total: 1,
    total_items: 12, total_media: 10, total_info: 12,
    files_read: 0, files_reused: 12, files_removed: 2,
  });
  assert.match(controls.nodes["[data-reindex-summary]"].textContent,
    /0 metadata read • 12 metadata reused • 2 metadata removed$/);

  context.renderReindexJob(controls, { status: "completed", files_read: 4 });
  assert.match(controls.nodes["[data-reindex-summary]"].textContent, /4 metadata read$/);
  assert.doesNotMatch(controls.nodes["[data-reindex-summary]"].textContent, /metadata reused|undefined|NaN/);
  context.renderReindexJob(controls, { status: "completed" });
  assert.doesNotMatch(controls.nodes["[data-reindex-summary]"].textContent, /metadata read|metadata reused|metadata removed/);

  const calls = [];
  context.fetch = async (url, options) => {
    calls.push({ url, options });
    const payload = options?.method === "POST"
      ? { job_id: "scoped scan" }
      : { id: "scoped scan", status: "completed", files_read: 2, files_reused: 10, files_removed: 1 };
    return { ok: true, status: 200, json: async () => payload };
  };
  context.initReindexPanel(controls);
  await controls.nodes["[data-reindex-start]"].listeners.click();
  assert.equal(calls[0].url, target.pathname + target.search);
  assert.equal(calls[0].options.method, "POST");
  assert.equal(calls[1].url, "/api/reindex/jobs/scoped%20scan");
  assert.equal(controls.nodes["[data-reindex-start]"].disabled, false);
  assert.match(controls.nodes["[data-reindex-summary]"].textContent, /2 metadata read • 10 metadata reused • 1 metadata removed$/);

  context.fetch = async () => { throw new Error("Connection interrupted"); };
  await controls.nodes["[data-reindex-start]"].listeners.click();
  assert.equal(controls.nodes["[data-reindex-start]"].disabled, false);
  assert.equal(controls.nodes["[data-reindex-error]"].hidden, false);
  assert.match(controls.nodes["[data-reindex-error-message]"].textContent, /interrupted/);
  assert.equal(controls.nodes["[data-reindex-collection]"].value, "channels/Música & science/Part 1");
  assert.equal(controls.nodes["[data-reindex-full]"].checked, true);

  console.log("Incremental reindex interface checks passed: default and scoped requests, full read, counters, polling and retry.");
})().catch((error) => { console.error(error); process.exitCode = 1; });
