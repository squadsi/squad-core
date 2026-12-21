import { test } from "node:test";
import assert from "node:assert/strict";
import { flagText, flagValue } from "../src/v2/flags.ts";

test("jsonb flag values render without quotes", () => {
  assert.equal(flagText('"on"'), "on");
  assert.equal(flagText("true"), "true");
  assert.equal(flagText("5"), "5");
  assert.equal(flagText("not json"), "not json");
});

test("typed flag values keep their JSON type", () => {
  assert.equal(flagValue("on"), "on");
  assert.equal(flagValue(" true "), true);
  assert.equal(flagValue("12"), 12);
  assert.equal(flagValue("null"), null);
  assert.equal(flagValue("shadow"), "shadow");
});
