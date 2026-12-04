"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const appPath = path.join(__dirname, "..", "frontend", "app.js");
const source = fs.readFileSync(appPath, "utf8");
const match = source.match(/function initialTabFromLocation[\s\S]*?\n}/);

assert.ok(match, "initialTabFromLocation must exist");
const initialTabFromLocation = Function(`${match[0]}; return initialTabFromLocation;`)();

assert.equal(initialTabFromLocation("?tab=stats"), "stats");
assert.equal(initialTabFromLocation("?tab=round"), "round");
assert.equal(initialTabFromLocation("?tab=unknown"), "round");
assert.equal(initialTabFromLocation(""), "round");

console.log("deep-link-tests: 4/4 passed");
