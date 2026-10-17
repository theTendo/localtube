const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const listeners = {};
const minimum = { value: "60" };
const maximum = { value: "20", setCustomValidity(message) { this.error = message; } };
const form = {
  querySelectorAll: () => [{ querySelectorAll: () => [minimum, maximum] }],
  addEventListener: (name, listener) => { listeners[name] = listener; },
  reportValidity: () => !maximum.error,
};
const context = vm.createContext({
  document: {
    querySelector: () => null,
    querySelectorAll: (selector) => selector === "[data-video-filters]" ? [form] : [],
    addEventListener() {},
  },
  URLSearchParams, setTimeout, clearTimeout,
});
vm.runInContext(fs.readFileSync(path.join(__dirname, "../static/app.js"), "utf8"), context);

const attributes = {
  "data-q": "space & stars", "data-source": "channels", "data-collection-name": "Music & science",
  "data-filter-query": "duration_min=20&duration_max=60&year_min=2020&resolution_min=1080&size_max=2048&language=en-us&subtitles=yes",
};
const target = { getAttribute: (name) => attributes[name] || "" };
const url = new URL(context.buildBulkRetryUrl(target), "http://test");
assert.equal(url.pathname, "/api/download/missing/all");
assert.equal(url.searchParams.get("q"), "space & stars");
assert.equal(url.searchParams.get("collection_name"), "Music & science");
for (const [name, value] of new URLSearchParams(attributes["data-filter-query"])) {
  assert.equal(url.searchParams.get(name), value);
}

let prevented = false;
listeners.submit({ preventDefault() { prevented = true; } });
assert.equal(prevented, true);
assert.match(maximum.error, /maximum/);
minimum.value = "20";
listeners.input();
assert.equal(maximum.error, "");
maximum.value = "";
listeners.input();
assert.equal(maximum.error, "");
minimum.value = "0";
maximum.value = "0";
prevented = false;
listeners.submit({ preventDefault() { prevented = true; } });
assert.equal(prevented, false);
console.log("Video filter checks passed: bulk parameters, reversed ranges, open bounds and inclusive zero.");
