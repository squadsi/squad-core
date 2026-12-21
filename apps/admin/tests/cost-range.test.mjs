import { test } from "node:test";
import assert from "node:assert/strict";
import { addDays, costQuery, filterKeyFor, localDate, presetRange, tzList } from "../src/v2/costRange.ts";

const NOW = Date.parse("2026-11-12T22:30:00Z"); // 01:30 on 11-13 in GMT+3

test("local date follows the timezone (day boundary)", () => {
  assert.equal(localDate(NOW, 0), "2026-11-12");
  assert.equal(localDate(NOW, 180), "2026-11-13");
  assert.equal(addDays("2026-11-01", -1), "2026-10-31");
});

test("presets", () => {
  assert.deepEqual(presetRange("today", 180, NOW), { from: "2026-11-13", to: "2026-11-13" });
  assert.deepEqual(presetRange("yesterday", 0, NOW), { from: "2026-11-11", to: "2026-11-11" });
  assert.deepEqual(presetRange("7d", 0, NOW), { from: "2026-11-06", to: "2026-11-12" });
  assert.deepEqual(presetRange("30d", 0, NOW), { from: "2026-10-14", to: "2026-11-12" });
  assert.deepEqual(presetRange("day", 0, NOW, "2026-11-09"), { from: "2026-11-09", to: "2026-11-09" });
  assert.deepEqual(presetRange("custom", 0, NOW, undefined, "2026-11-11", "2026-11-09"), { from: "2026-11-09", to: "2026-11-11" });
});

test("query string drops empty filters, keeps order", () => {
  const q = costQuery({ from: "2026-11-09", to: "2026-11-09" }, "+03:00", { stage: "ask", tenant_id: "", model: "m" }, { limit: 50 });
  assert.equal(q, "from=2026-11-09&to=2026-11-09&tz=%2B03%3A00&model=m&stage=ask&limit=50");
  assert.equal(filterKeyFor("spec"), "spec_id");
  assert.equal(filterKeyFor("feature"), null);
});

test("time zones: UTC first, plus the browser offset when it differs", () => {
  assert.deepEqual(tzList(0).map((z) => z.key), ["UTC"]);
  assert.deepEqual(tzList(180).map((z) => z.key), ["UTC", "+03:00"]);
  assert.deepEqual(tzList(-330).map((z) => [z.key, z.offsetMin]), [["UTC", 0], ["-05:30", -330]]);
  assert.deepEqual(tzList(9999).map((z) => z.key), ["UTC"]);
});
