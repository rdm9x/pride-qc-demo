"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const html = fs.readFileSync(path.join(__dirname, "..", "pridecoin", "index.html"), "utf8");
const script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const elements = Object.fromEntries(["status", "people", "operations"].map(id => [id, { innerHTML: "", textContent: id === "status" ? "загрузка" : "" }]));
const state = {
  employees: [{ id: 1, name: "Demo User", dept: "Demo" }],
  operations: [{ employeeId: 1, type: "late", amount: 100, reason: "Demo", ts: 1 }],
};
const context = {
  document: { getElementById: id => elements[id] },
  fetch: async () => ({ ok: true, json: async () => state }),
  setInterval: () => 0,
  console,
};

vm.runInNewContext(script, context);
setImmediate(() => {
  assert.equal(elements.status.textContent, "demo online");
  assert.match(elements.people.innerHTML, /Demo User/);
  assert.match(elements.operations.innerHTML, /−100/);
  console.log("pridecoin-ui-tests: 3/3 passed");
});
