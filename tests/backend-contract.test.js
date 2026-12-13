import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
const app = await readFile(new URL("../app.js", import.meta.url), "utf8");
const index = await readFile(new URL("../index.html", import.meta.url), "utf8");
test("optional sharing targets the validated API", () => {
  assert.match(app, /HEATSHIFT_API_BASE/);
  assert.match(app, /\/api\/v1\/plans/);
  assert.match(app, /JSON\.stringify\(sharePayload\)/);
  assert.match(app, /const sharePayload = \{/);
  assert.doesNotMatch(app, /body: JSON\.stringify\(currentPlan\)/);
});

test('team shares remain recoverable and explicitly deletable', () => {
  assert.match(index, /id="team-share-token"/);
  assert.match(index, /id="copy-team-plan-link"/);
  assert.match(index, /id="delete-team-plan"/);
  assert.match(app, /sessionStorage\.setItem\(TEAM_SHARE_KEY/);
  assert.match(app, /restoreTeamShare\(\)/);
  assert.match(app, /method: ['"]DELETE['"]/);
  assert.match(app, /response\.status !== 204 && response\.status !== 404/);
  assert.match(app, /typeof data\.shareToken !== ['"]string['"]/);
});

test('frontend result and error states are keyboard reachable', () => {
  assert.match(index, /aria-describedby="form-error"/);
  assert.match(index, /id="form-error"[^>]*tabindex="-1"/);
  assert.match(index, /id="result-title"[^>]*tabindex="-1"/);
  assert.ok(app.includes("$('#result-title').focus"));
  assert.ok(app.includes('error.focus'));
});

test('optional team requests have a bounded network timeout', () => {
  assert.match(app, /function fetchWithTimeout\(input, init = \{\}/);
  assert.match(app, /new AbortController\(\)/);
  assert.match(app, /NETWORK_TIMEOUT_MS = 10_000/);
  assert.match(app, /fetchWithTimeout\(endpoint, \{/);
  assert.match(app, /clearTimeout\(timeoutId\)/);
});

test('import file size is checked before reading contents', () => {
  const sizeCheck = app.indexOf('assertImportFileSize(file.size)');
  const fileRead = app.indexOf('await file.text()');
  assert.ok(sizeCheck >= 0);
  assert.ok(fileRead > sizeCheck);
});

test('validation focus respects reduced-motion preferences', () => {
  assert.match(
    app,
    /behavior: prefersReducedMotion\.matches \? ['"]auto['"] : ['"]smooth['"]/,
  );
});
