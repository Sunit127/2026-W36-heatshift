import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import {
  createTeamPlan,
  deleteTeamPlan,
  getTeamPlan,
  teamPlanUrl,
} from '../team-api.js';

const app = await readFile(new URL('../app.js', import.meta.url), 'utf8');
const index = await readFile(new URL('../index.html', import.meta.url), 'utf8');

test('team API sends only source observations and validates capabilities', async () => {
  let request;
  const capability = await createTeamPlan(
    'https://example.test/',
    {
      shiftName: 'Roof crew',
      startTime: '12:00',
      duration: 4,
      temperature: 34,
      humidity: 68,
      intensity: 'moderate',
      sun: 'direct',
      ppe: 'standard',
      acclimatized: false,
      summary: 'derived and private to the client',
    },
    async (url, init) => {
      request = { url, init };
      return new Response(JSON.stringify({
        shareToken: 'valid_team_share_token_1234',
        expiresAt: new Date(Date.now() + 60_000).toISOString(),
      }), { status: 201, headers: { 'Content-Type': 'application/json' } });
    },
  );

  assert.equal(request.url, 'https://example.test/api/v1/plans');
  assert.equal(JSON.parse(request.init.body).summary, undefined);
  assert.equal(capability.token, 'valid_team_share_token_1234');
  assert.ok(request.init.signal instanceof AbortSignal);
  assert.equal(request.init.redirect, 'error');
  assert.equal(request.init.credentials, 'omit');
  assert.equal(request.init.cache, 'no-store');
});

test('team API rejects already-expired capabilities', async () => {
  await assert.rejects(
    createTeamPlan('https://example.test', {}, async () => new Response(
      JSON.stringify({
        shareToken: 'valid_team_share_token_1234',
        expiresAt: new Date(Date.now() - 1_000).toISOString(),
      }),
      { status: 201, headers: { 'Content-Type': 'application/json' } },
    )),
    /invalid share capability/,
  );
});

test('team API reconciles retrieval and deletion 404 responses', async () => {
  const token = 'valid_team_share_token_1234';
  const missingFetch = async () => new Response(
    JSON.stringify({ detail: 'Plan not found' }),
    { status: 404, headers: { 'Content-Type': 'application/json' } },
  );
  assert.equal(await getTeamPlan('https://example.test', token, missingFetch), null);
  assert.equal(await deleteTeamPlan('https://example.test', token, missingFetch), 404);
  assert.equal(
    teamPlanUrl('https://example.test/', token),
    `https://example.test/api/v1/plans/${token}`,
  );
});

test('team shares remain recoverable and explicitly deletable in the UI', () => {
  assert.match(index, /id="team-share-token"/);
  assert.match(index, /id="copy-team-plan-link"/);
  assert.match(index, /id="delete-team-plan"/);
  assert.match(app, /sessionStorage\.setItem\(TEAM_SHARE_KEY/);
  assert.match(app, /restoreTeamShare\(\)/);
  assert.match(app, /deleteTeamPlan\(API_BASE, teamShare\.token\)/);
});

test('frontend result and error states are keyboard reachable', () => {
  assert.match(index, /aria-describedby="form-error"/);
  assert.match(index, /id="form-error"[^>]*tabindex="-1"/);
  assert.match(index, /id="result-title"[^>]*tabindex="-1"/);
  assert.ok(app.includes("$('#result-title').focus"));
  assert.ok(app.includes('alert.focus'));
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

test('team requests keep the deadline active while reading JSON', async (t) => {
  let deadline;
  const timer = {};
  t.mock.method(globalThis, 'setTimeout', (callback, delay) => {
    assert.equal(delay, 10_000);
    deadline = callback;
    return timer;
  });
  t.mock.method(globalThis, 'clearTimeout', (handle) => {
    if (handle === timer) deadline = undefined;
  });

  const stalled = async (_, { signal }) => ({
    ok: true,
    status: 200,
    async json() {
      assert.ok(deadline, 'deadline cleared before reading the body');
      deadline();
      signal.throwIfAborted();
    },
  });
  const api = 'https://example.test';
  await assert.rejects(createTeamPlan(api, {}, stalled), { name: 'AbortError' });
  assert.equal(deadline, undefined);
  await assert.rejects(getTeamPlan(api, 'valid_team_share_token_1234', stalled), { name: 'AbortError' });
  assert.equal(deadline, undefined);
});

test('pending retry keys stay scoped to one result, payload and endpoint', async () => {
  const keys = [];
  const lost = async (_, init) => {
    keys.push(init.headers['Idempotency-Key']);
    throw new Error('offline');
  };
  const source = { shiftName: 'First' };
  const fail = (input, base = 'https://api.example') =>
    assert.rejects(createTeamPlan(base, input, lost), /offline/);

  await fail(source);
  await fail(source);
  await fail({ ...source });
  source.shiftName = 'Second';
  await fail(source);
  await fail(source, 'https://other.example');
  assert.match(keys[0], /^[0-9a-f]{64}$/);
  assert.equal(keys[0], keys[1]);
  assert.equal(new Set(keys).size, 4);
});
