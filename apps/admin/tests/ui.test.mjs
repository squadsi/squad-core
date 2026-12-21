import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { fmtUsd, fmtPct, fmtAge, toneFor, isStale, secondsSince } from "../src/ui/format.ts";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");

test("vendored src/ui is identical to packages/ui (run node scripts/sync-ui.mjs)", () => {
  execFileSync(process.execPath, [path.join(root, "scripts/sync-ui.mjs"), "--check"], { stdio: "pipe" });
});

test("money / percent / age formats (DESIGN-SYSTEM patterns)", () => {
  assert.equal(fmtUsd(1443.4), "$1,443");
  assert.equal(fmtUsd(11.4), "$11.40");
  assert.equal(fmtUsd(-5), "−$5.00");
  assert.equal(fmtUsd(null), "—");
  assert.equal(fmtPct(4.25), "4.3%");
  assert.equal(fmtPct(42.4), "42%");
  assert.equal(fmtPct(null), "—");
  assert.equal(fmtAge(38), "38s");
  assert.equal(fmtAge(720), "12m");
  assert.equal(fmtAge(null), "—");
});

test("status tones are fixed semantics", () => {
  assert.equal(toneFor("failed"), "danger");
  assert.equal(toneFor("no_reply"), "danger");
  assert.equal(toneFor("pending_approval"), "purple");
  assert.equal(toneFor("executing"), "info");
  assert.equal(toneFor("completed"), "ok");
});

test("staleness = older than 2x the refresh interval", () => {
  assert.equal(isStale(31_000, 15_000), true);
  assert.equal(isStale(29_000, 15_000), false);
  assert.equal(secondsSince("not a date"), null);
});
