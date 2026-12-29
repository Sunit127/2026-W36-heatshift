const NETWORK_TIMEOUT_MS = 10_000;
const TOKEN_PATTERN = /^[A-Za-z0-9_-]{20,64}$/;

function plansEndpoint(apiBase) {
  return `${apiBase.replace(/\/$/, '')}/api/v1/plans`;
}

async function fetchWithTimeout(input, init, fetchImpl) {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), NETWORK_TIMEOUT_MS);

  try {
    // Never replay an opt-in submission or a bearer request at a redirect target.
    const response = await fetchImpl(input, {
      ...init,
      redirect: 'error',
      credentials: 'omit',
      cache: 'no-store',
      signal: controller.signal,
    });
    // Fetch resolves at headers. Keep the deadline through the last body byte.
    const data = response.ok && init.method !== 'DELETE' ? await response.json() : null;
    return { status: response.status, ok: response.ok, data };
  } finally {
    clearTimeout(timeoutId);
  }
}

export function teamPlanUrl(apiBase, token) {
  if (!TOKEN_PATTERN.test(token)) {
    throw new TypeError('Invalid team share token');
  }

  return `${plansEndpoint(apiBase)}/${encodeURIComponent(token)}`;
}

// Keep only an unconfirmed attempt in page memory. A new result, endpoint
// or projected body starts a separate opt-in save.
const pendingSaves = new WeakMap();

function retryKey(source, endpoint, body) {
  const pending = pendingSaves.get(source);
  if (pending?.endpoint === endpoint && pending.body === body) return pending.key;

  const bytes = crypto.getRandomValues(new Uint8Array(32));
  const key = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
  pendingSaves.set(source, { endpoint, body, key });
  return key;
}

export async function createTeamPlan(apiBase, plan, fetchImpl = globalThis.fetch) {
  const {
    shiftName,
    startTime,
    duration,
    temperature,
    humidity,
    intensity,
    sun,
    ppe,
    acclimatized,
  } = plan;
  const payload = {
    shiftName,
    startTime,
    duration,
    temperature,
    humidity,
    intensity,
    sun,
    ppe,
    acclimatized,
  };
  const endpoint = plansEndpoint(apiBase);
  const body = JSON.stringify(payload);
  const key = retryKey(plan, endpoint, body);
  const response = await fetchWithTimeout(
    endpoint,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Idempotency-Key': key },
      body,
    },
    fetchImpl,
  );

  if (!response.ok) {
    throw new Error('Server rejected the plan');
  }

  const { data } = response;
  const expiresAt = Date.parse(data?.expiresAt);
  if (
    typeof data?.shareToken !== 'string'
    || !TOKEN_PATTERN.test(data.shareToken)
    || typeof data.expiresAt !== 'string'
    || !Number.isFinite(expiresAt)
    || expiresAt <= Date.now()
  ) {
    throw new Error('Server returned an invalid share capability');
  }

  if (pendingSaves.get(plan)?.key === key) pendingSaves.delete(plan);
  return { token: data.shareToken, expiresAt: data.expiresAt };
}

export async function getTeamPlan(apiBase, token, fetchImpl = globalThis.fetch) {
  const response = await fetchWithTimeout(
    teamPlanUrl(apiBase, token),
    { method: 'GET' },
    fetchImpl,
  );
  if (response.status === 404) {
    return null;
  }
  if (!response.ok) {
    throw new Error('Could not retrieve the team plan');
  }
  return response.data;
}

export async function deleteTeamPlan(apiBase, token, fetchImpl = globalThis.fetch) {
  const response = await fetchWithTimeout(
    teamPlanUrl(apiBase, token),
    { method: 'DELETE' },
    fetchImpl,
  );
  if (response.status !== 204 && response.status !== 404) {
    throw new Error('Server rejected deletion');
  }
  return response.status;
}
