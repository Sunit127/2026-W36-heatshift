const NETWORK_TIMEOUT_MS = 10_000;
const TOKEN_PATTERN = /^[A-Za-z0-9_-]{20,64}$/;

function plansEndpoint(apiBase) {
  return `${apiBase.replace(/\/$/, '')}/api/v1/plans`;
}

async function fetchWithTimeout(input, init = {}, fetchImpl = globalThis.fetch) {
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), NETWORK_TIMEOUT_MS);

  try {
    return await fetchImpl(input, { ...init, signal: controller.signal });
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
  const response = await fetchWithTimeout(
    plansEndpoint(apiBase),
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
    fetchImpl,
  );

  if (!response.ok) {
    throw new Error('Server rejected the plan');
  }

  const data = await response.json();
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

  return { token: data.shareToken, expiresAt: data.expiresAt };
}

export async function getTeamPlan(apiBase, token, fetchImpl = globalThis.fetch) {
  const response = await fetchWithTimeout(
    teamPlanUrl(apiBase, token),
    {},
    fetchImpl,
  );
  if (response.status === 404) {
    return null;
  }
  if (!response.ok) {
    throw new Error('Could not retrieve the team plan');
  }
  return response.json();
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
