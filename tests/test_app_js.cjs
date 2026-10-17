const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor() {
    this.dataset = {};
    this.children = [];
    this.attributes = new Set();
    this.classList = { add() {}, remove() {}, toggle() {} };
    this.style = {};
    this.textContent = "";
    this.listeners = {};
  }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; }
  setAttribute(name) { this.attributes.add(name); }
  hasAttribute(name) { return this.attributes.has(name); }
  addEventListener(name, callback) { this.listeners[name] = callback; }
  insertAdjacentElement(position, element) { this.nextElementSibling = element; }
  closest() { return this.container; }
}

const context = vm.createContext({
  document: {
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    createElement: () => new Element(),
  },
  window: { confirm: () => true, location: { href: "http://test/", reload() {} } },
  setTimeout,
  clearTimeout,
  URLSearchParams,
  fetch: async () => { throw new Error("Connection interrupted"); },
});
vm.runInContext(fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8"), context);

function panel() {
  const nodes = {};
  for (const name of ["start", "state", "summary", "current", "progress-fill", "log",
                       "error", "error-message", "issues", "issue-count", "issue-list"]) {
    nodes[`[data-reindex-${name}]`] = new Element();
  }
  nodes[".reindex-progress-track"] = new Element();
  nodes["[data-reindex-start]"].textContent = "Run reindexing";
  return { nodes, dataset: {}, querySelector: (selector) => nodes[selector] };
}

(async () => {
  await assert.rejects(
    context.parseJsonResponse({ status: 200, ok: true, json: async () => { throw new Error(); } }),
    /unreadable response/,
  );
  await assert.rejects(
    context.parseJsonResponse({ status: 200, ok: true, json: async () => null }),
    /invalid response/,
  );
  context.fetch = async () => ({ status: 200, ok: true, json: async () => ({}) });
  await assert.rejects(context.pollDownloadJob("broken", "Download"), /status could not be read/);
  await assert.rejects(context.pollReindexJob(panel(), "broken"), /status could not be read/);
  context.fetch = async () => { throw new Error("Connection interrupted"); };

  const completed = panel();
  context.renderReindexJob(completed, {
    status: "completed", issue_count: 1,
    issues: [{ path: "<unsafe>.info.json", message: "Invalid JSON", action: "Fix and retry", retained: true }],
  });
  assert.equal(completed.nodes["[data-reindex-state]"].textContent, "completed with issues");
  assert.equal(completed.nodes["[data-reindex-issues]"].hidden, false);
  assert.equal(completed.nodes["[data-reindex-issue-list]"].children[0].children[0].textContent, "<unsafe>.info.json");
  assert.equal(completed.nodes["[data-reindex-start]"].disabled, false);

  const reconnect = panel();
  reconnect.dataset.reindexJobId = "active";
  reconnect.nodes["[data-reindex-start]"].disabled = true;
  context.initReindexPanel(reconnect);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(reconnect.nodes["[data-reindex-start]"].disabled, false);
  assert.equal(reconnect.nodes["[data-reindex-error]"].hidden, false);
  assert.match(reconnect.nodes["[data-reindex-error-message]"].textContent, /interrupted/);

  const retry = panel();
  context.initReindexPanel(retry);
  await retry.nodes["[data-reindex-start]"].listeners.click();
  assert.equal(retry.nodes["[data-reindex-start]"].disabled, false);
  assert.equal(retry.nodes["[data-reindex-error]"].hidden, false);

  const button = new Element();
  button.container = new Element();
  context.showTaskFeedback(button, "A download failed", [{ video_id: 7, title: "Video", detail: "Disk full" }]);
  const feedback = button.container.nextElementSibling;
  assert.equal(feedback.children[0].textContent, "A download failed");
  assert.equal(feedback.children[1].children[0].children[1].href, "/watch/7");
  context.showTaskFeedback(button, "Try again");
  assert.equal(button.container.nextElementSibling, feedback);
  assert.equal(feedback.children.length, 1);

  let reloaded = false;
  context.window.location.reload = () => { reloaded = true; };
  context.fetch = async () => ({ status: 200, ok: true, json: async () => ({ job_id: "bulk", total: 2 }) });
  context.pollDownloadJob = async () => ({ total: 2, ok: 1, failed: 1, results: [{ video_id: 7, ok: false, detail: "Failed" }] });
  button.getAttribute = () => "";
  await context.startBulkRetry(button);
  assert.equal(reloaded, false);
  assert.match(button.container.nextElementSibling.children[0].textContent, /1 failed/);
  assert.equal(button.disabled, false);

  console.log("JavaScript checks passed: invalid responses, issue rendering, reconnect/retry, persistent download failures, partial batches.");
})().catch((error) => { console.error(error); process.exitCode = 1; });
