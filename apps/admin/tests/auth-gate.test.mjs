import { test } from "node:test";
import assert from "node:assert/strict";
import { needsLogin, isPublicPath, hasAuthCookie } from "../src/lib/auth-gate.ts";

test("no cookie on an ops page → login", () => {
  assert.equal(needsLogin("/", []), true);
  assert.equal(needsLogin("/work/spec_1", ["theme"]), true);
});

test("login and static assets never redirect", () => {
  for (const p of ["/login", "/_next/static/x.js", "/favicon.ico", "/api/admin/x"]) {
    assert.equal(isPublicPath(p), true, p);
    assert.equal(needsLogin(p, []), false, p);
  }
  assert.equal(isPublicPath("/loginx"), true); // prefix match is fine: no such page
  assert.equal(isPublicPath("/work"), false);
});

test("either admin cookie passes the edge gate", () => {
  assert.equal(needsLogin("/", ["admin_token"]), false);
  assert.equal(needsLogin("/", ["session"]), false);
});

test("an empty cookie value does not count", () => {
  assert.equal(hasAuthCookie(["session"], () => ""), false);
  assert.equal(hasAuthCookie(["session"], () => "abc"), true);
});
