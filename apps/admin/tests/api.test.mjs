import { test } from "node:test";
import assert from "node:assert/strict";
import { isAuthFailure, loginPathFor, ApiError } from "../src/lib/api-status.ts";

test("401 and 403 are both auth failures (403 used to read as all-clear)", () => {
  assert.equal(isAuthFailure(401), true);
  assert.equal(isAuthFailure(403), true);
  assert.equal(isAuthFailure(404), false);
  assert.equal(isAuthFailure(500), false);
});

test("login path keeps basePath and says why", () => {
  assert.equal(loginPathFor(403, "/ops"), "/ops/login?reason=forbidden");
  assert.equal(loginPathFor(401, "/ops"), "/ops/login?reason=expired");
});

test("ApiError carries status", () => {
  const e = new ApiError(403, "x");
  assert.equal(e.status, 403);
  assert.ok(e instanceof Error);
});
