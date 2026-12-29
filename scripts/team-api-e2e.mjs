import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import net from 'node:net';
import os from 'node:os';
import path from 'node:path';
import {
  createTeamPlan,
  deleteTeamPlan,
  getTeamPlan,
} from '../team-api.js';

function reservePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once('error', reject);
    server.listen(0, '127.0.0.1', () => {
      const address = server.address();
      server.close((error) => {
        if (error) reject(error);
        else resolve(address.port);
      });
    });
  });
}

async function waitForHealth(apiBase, child, stderr) {
  for (let attempt = 0; attempt < 40; attempt += 1) {
    if (child.exitCode !== null) {
      throw new Error(`HeatShift API exited early: ${stderr.join('')}`);
    }
    try {
      const response = await fetch(`${apiBase}/healthz`);
      if (response.ok) return;
    } catch {
      // The process may still be binding the reserved port.
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`HeatShift API did not become healthy: ${stderr.join('')}`);
}

const tempDirectory = await mkdtemp(path.join(os.tmpdir(), 'heatshift-e2e-'));
const port = await reservePort();
const apiBase = `http://127.0.0.1:${port}`;
const python = process.env.HEATSHIFT_PYTHON || 'python3';
const stderr = [];
const child = spawn(
  python,
  ['-m', 'uvicorn', 'server.app:app', '--host', '127.0.0.1', '--port', String(port)],
  {
    cwd: process.cwd(),
    env: {
      ...process.env,
      PYTHONPATH: process.cwd(),
      HEATSHIFT_DB_PATH: path.join(tempDirectory, 'heatshift.sqlite3'),
      HEATSHIFT_CORS_ORIGINS: 'http://127.0.0.1:4173',
    },
    stdio: ['ignore', 'ignore', 'pipe'],
  },
);
child.stderr.on('data', (chunk) => stderr.push(chunk.toString()));

try {
  await waitForHealth(apiBase, child, stderr);
  const plan = {
    shiftName: 'Frontend E2E',
    startTime: '12:00',
    duration: 4,
    temperature: 34,
    humidity: 68,
    intensity: 'moderate',
    sun: 'direct',
    ppe: 'standard',
    acclimatized: false,
    summary: 'This derived field must not be uploaded.',
  };
  // Simulate losing the response after SQLite has committed the share.
  let original;
  await assert.rejects(createTeamPlan(apiBase, plan, async (url, init) => {
    const response = await fetch(url, init);
    assert.equal(response.status, 201);
    original = await response.json();
    throw new Error('lost response');
  }), /lost response/);
  const capability = await createTeamPlan(apiBase, plan);
  assert.equal(capability.token, original.shareToken);
  assert.equal(capability.expiresAt, original.expiresAt);

  const retrieved = await getTeamPlan(apiBase, capability.token);
  assert.equal(retrieved.plan.shiftName, 'Frontend E2E');
  assert.equal('summary' in retrieved.plan, false);

  assert.equal(await deleteTeamPlan(apiBase, capability.token), 204);
  assert.equal(await getTeamPlan(apiBase, capability.token), null);
  assert.equal(await deleteTeamPlan(apiBase, capability.token), 404);
  console.log('Frontend-to-FastAPI capability lifecycle passed');
} finally {
  child.kill('SIGTERM');
  await new Promise((resolve) => {
    if (child.exitCode !== null) resolve();
    else child.once('exit', resolve);
  });
  await rm(tempDirectory, { recursive: true, force: true });
}
