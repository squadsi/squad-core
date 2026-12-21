import { test } from "node:test";
import assert from "node:assert/strict";
import { missingArabic, translate, dirFor, langFrom } from "../src/v2/i18n.ts";

test("every UI string has an Arabic translation", () => {
  assert.deepEqual(missingArabic(), []);
});

test("locale + direction", () => {
  assert.equal(langFrom("ar"), "ar");
  assert.equal(langFrom("xx"), "en");
  assert.equal(dirFor("ar"), "rtl");
  assert.equal(translate("ar", "nav.today"), "اليوم");
  assert.equal(translate("en", "nav.today"), "Today");
});
