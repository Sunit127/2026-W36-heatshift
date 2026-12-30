import {
  HISTORY_LIMIT,
  assertImportFileSize,
  buildPlan,
  nextQuarterHour,
  safeParsePlans,
} from './logic.js';
import {
  createTeamPlan,
  deleteTeamPlan,
  teamPlanUrl,
} from './team-api.js';

const $ = (selector) => document.querySelector(selector);
const form = $('#shift-form');
const STORAGE_KEY = 'heatshift-plans-v1';

function teamOrigin(value) {
  if (typeof value !== 'string' || !/^https?:\/\/[^/?#@\\\s]+\/?$/i.test(value)) return '';
  try {
    const url = new URL(value);
    const local = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
    return url.protocol === 'https:' || local ? url.origin : '';
  } catch {
    return '';
  }
}

const API_BASE = teamOrigin(globalThis.HEATSHIFT_API_BASE);
const TEAM_SHARE_KEY = `heatshift-active-team-share-v2:${API_BASE}`;
const prefersReducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
let currentPlan = null;
let teamShare = null;
let expiryTimer;

function hasActiveTeamLink() {
  if (teamShare && Date.parse(teamShare.expiresAt) <= Date.now()) {
    clearTeamShare();
  }
  return Boolean(teamShare);
}

function scheduleTeamExpiry() {
  clearTimeout(expiryTimer);
  if (!hasActiveTeamLink()) return;

  // Retention can exceed the browser's signed 32-bit timer limit.
  const remaining = Date.parse(teamShare.expiresAt) - Date.now();
  expiryTimer = setTimeout(scheduleTeamExpiry, Math.min(remaining, 2_147_483_647));
}

function showTeamShare(share) {
  teamShare = share;
  $('#team-share-token').textContent = share.token;
  $('#team-share-expiry').textContent = share.expiresAt
    ? `Expires ${new Date(share.expiresAt).toLocaleString()}`
    : 'Expiry unavailable';
  $('#team-share-result').hidden = false;

  try {
    sessionStorage.setItem(TEAM_SHARE_KEY, JSON.stringify(share));
  } catch {
    // The in-memory capability remains usable when tab storage is unavailable.
  }
  scheduleTeamExpiry();
}

function clearTeamShare() {
  clearTimeout(expiryTimer);
  teamShare = null;
  $('#team-share-token').textContent = '';
  $('#team-share-expiry').textContent = '';
  $('#team-share-result').hidden = true;

  try {
    sessionStorage.removeItem(TEAM_SHARE_KEY);
  } catch {
    // Storage may be disabled; the in-memory capability was still cleared.
  }
}

function restoreTeamShare() {
  try {
    // Pre-upgrade links have no issuer. Never attach one to today's API.
    sessionStorage.removeItem('heatshift-active-team-share-v1');
    if (!API_BASE) return;
    const share = JSON.parse(sessionStorage.getItem(TEAM_SHARE_KEY) || 'null');
    if (
      share
      && typeof share.token === 'string'
      && /^[A-Za-z0-9_-]{20,64}$/.test(share.token)
      && typeof share.expiresAt === 'string'
      && Date.parse(share.expiresAt) > Date.now()
    ) {
      showTeamShare(share);
      return;
    }
  } catch {
    // Invalid or unavailable tab storage is treated as no active share.
  }

  clearTeamShare();
}

function values() {
  const formData = new FormData(form);

  return {
    shiftName: formData.get('shiftName'),
    startTime: formData.get('startTime'),
    duration: formData.get('duration'),
    temperature: formData.get('temperature'),
    humidity: formData.get('humidity'),
    intensity: formData.get('intensity'),
    sun: formData.get('sun'),
    ppe: formData.get('ppe'),
    acclimatized: formData.get('acclimatized') === 'on',
  };
}

function setDefaults() {
  const now = nextQuarterHour();

  form.elements.startTime.value = `${String(now.getHours()).padStart(2, '0')}:${String(now.getMinutes() % 60).padStart(2, '0')}`;
  form.elements.duration.value = '8';
  form.elements.temperature.value = '30';
  form.elements.humidity.value = '55';
}

function renderPlan(plan) {
  currentPlan = plan;
  $('#empty-result').hidden = true;
  $('#result').hidden = false;

  $('#result-title').textContent = plan.shiftName;
  requestAnimationFrame(() => $('#result-title').focus({ preventScroll: true }));

  const badge = $('#tier-badge');
  badge.textContent = plan.label;
  badge.className = `tier-badge tier-${plan.tier}`;

  $('#result-summary').textContent = plan.summary;
  $('#heat-index').textContent = `${plan.heatIndex}°C`;
  $('#check-in').textContent = `Every ${plan.check} min`;
  $('#review-time').textContent = `Every ${plan.review} min`;
  $('#callout').textContent = plan.callout;

  $('#checklist').replaceChildren(
    ...plan.checklist.map((item) => {
      const label = document.createElement('label');
      label.className = 'check-item';

      const box = document.createElement('input');
      box.type = 'checkbox';
      box.setAttribute('aria-label', item);

      const span = document.createElement('span');
      span.textContent = item;

      label.append(box, span);
      return label;
    }),
  );

  const timeline = $('#timeline');
  timeline.setAttribute('tabindex', '0');
  timeline.setAttribute('aria-label', 'Suggested shift rhythm; scroll horizontally for every step');
  timeline.replaceChildren(
    ...plan.timeline.map((step) => {
      const item = document.createElement('div');
      item.className = 'timeline-item';

      const time = document.createElement('strong');
      time.textContent = step.time;

      const label = document.createElement('span');
      label.textContent = step.label;

      item.append(time, label);
      return item;
    }),
  );
}

function showStatus(message) {
  $('#save-status').textContent = message;
}

// null means an empty store. undefined means storage access failed.
let displayedRaw;

function loadPlans() {
  let raw;
  try {
    raw = localStorage.getItem(STORAGE_KEY);
    return { raw, items: safeParsePlans(raw ?? '[]', { strict: true }) };
  } catch {
    showStatus('Cannot read saved plans. Check browser storage.');
    // Keep the snapshot so a confirmed clear can recover malformed JSON.
    return { raw, items: null };
  }
}

async function withHistoryLock(change) {
  try {
    if (navigator.locks) {
      const options = typeof globalThis.AbortSignal?.timeout === 'function'
        ? { signal: AbortSignal.timeout(5000) }
        : {};
      await navigator.locks.request(STORAGE_KEY, options, change);
    } else {
      change();
    }
  } catch {
    showStatus('Could not update history. Check browser storage and try again.');
  }
}

function deleteFromHistory(expectedRaw, index) {
  return withHistoryLock(() => {
    const latest = loadPlans();
    if (latest.raw === undefined) return;
    if (latest.raw !== expectedRaw) {
      renderSavedPlans();
      showStatus('History changed. Review the refreshed list before deleting.');
      return;
    }

    if (index !== undefined) {
      if (!latest.items) return;
      latest.items.splice(index, 1);
      persistPlans(latest.items, 'Deleted from this device');
      return;
    }

    try {
      localStorage.removeItem(STORAGE_KEY);
    } catch {
      showStatus('Could not clear browser storage.');
      return;
    }
    renderSavedPlans();
    showStatus('Cleared saved plans');
  });
}

function persistPlans(items, message) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(items));
  } catch {
    showStatus('Could not save: check browser storage and free space.');
    return;
  }
  renderSavedPlans();
  showStatus(message);
}

function addToHistory(additions, message) {
  return withHistoryLock(() => {
    const history = loadPlans();
    if (!history.items) return;
    if (history.items.length + additions.length > HISTORY_LIMIT) {
      showStatus('History limit is 25 plans. Export and remove some before adding more.');
      return;
    }

    const ids = new Set(history.items.map((item) => item.id).filter(Boolean));
    const entries = additions.map((item) => {
      const id = item.id && !ids.has(item.id) ? item.id : crypto.randomUUID();
      ids.add(id);
      return { ...item, id };
    });
    persistPlans([...entries, ...history.items], message);
  });
}

function initTiltForElement(element) {
  if (element.dataset.tiltBound === '1') {
    return;
  }

  element.dataset.tiltBound = '1';
  const depth = Number.parseFloat(element.dataset.depth || '1');

  let raf = null;

  const reset = () => {
    if (raf) {
      cancelAnimationFrame(raf);
      raf = null;
    }

    element.style.removeProperty('--tilt-rotate-x');
    element.style.removeProperty('--tilt-rotate-y');
    element.style.removeProperty('--tilt-scale');
    element.style.removeProperty('--tilt-translate-z');
  };

  const move = (event) => {
    if (prefersReducedMotion.matches) {
      return;
    }

    if (raf) {
      cancelAnimationFrame(raf);
    }

    raf = requestAnimationFrame(() => {
      const rect = element.getBoundingClientRect();
      const progressX = (event.clientX - rect.left) / rect.width;
      const progressY = (event.clientY - rect.top) / rect.height;

      const rotateX = (progressY - 0.5) * -9 * depth;
      const rotateY = (progressX - 0.5) * 11 * depth;
      const distance = Math.hypot(progressX - 0.5, progressY - 0.5);
      const translateZ = Math.max(6, 20 * (1 - distance) * depth);
      const scale = 1 + Math.min(0.02, distance * 0.03);

      element.style.setProperty('--tilt-rotate-x', `${rotateX.toFixed(2)}deg`);
      element.style.setProperty('--tilt-rotate-y', `${rotateY.toFixed(2)}deg`);
      element.style.setProperty('--tilt-translate-z', `${translateZ.toFixed(2)}px`);
      element.style.setProperty('--tilt-scale', scale.toFixed(3));
    });
  };

  element.addEventListener('pointermove', move, { passive: true });
  element.addEventListener('pointerleave', reset, { passive: true });
  element.addEventListener('pointerup', reset, { passive: true });
  element.addEventListener('pointercancel', reset, { passive: true });
}

function initTiltScenes(root = document) {
  root.querySelectorAll('[data-tilt]').forEach(initTiltForElement);
}

function renderSavedPlans() {
  const history = loadPlans();
  displayedRaw = history.raw;
  const plans = history.items;
  const wrapper = $('#saved-plans');

  if (!plans) {
    wrapper.textContent = 'Saved plans unavailable. Check browser storage before making changes.';
    return;
  }

  if (!plans.length) {
    wrapper.innerHTML = '<div class="saved-empty">No saved plans yet. Build one above, then save it for the next briefing.</div>';
    return;
  }

  wrapper.replaceChildren(
    ...plans.map((plan, index) => {
      const card = document.createElement('article');
      card.className = 'saved-card';
      card.setAttribute('data-tilt', '');
      card.dataset.depth = '0.7';

      const title = document.createElement('h3');
      title.textContent = plan.shiftName;

      const summary = document.createElement('p');
      summary.textContent = `${plan.startTime} · ${plan.duration}h · ${plan.heatIndex}°C estimated heat index · ${plan.label}`;

      const open = document.createElement('button');
      open.className = 'button secondary small';
      open.textContent = 'Open';
      open.onclick = () => {
        renderPlan(plan);
        location.hash = 'planner';
      };

      const remove = document.createElement('button');
      remove.className = 'text-button danger';
      remove.textContent = 'Delete';
      remove.onclick = () => deleteFromHistory(history.raw, index);

      card.append(title, summary, open, remove);
      initTiltForElement(card);
      return card;
    }),
  );
}

async function sharePlan() {
  if (!currentPlan) {
    return;
  }

  if (!API_BASE) {
    $('#save-status').textContent = 'Sharing unavailable in offline mode';
    return;
  }

  if (hasActiveTeamLink()) {
    $('#save-status').textContent = 'Delete the active team copy before sharing another plan';
    return;
  }

  const button = $('#share-plan');
  button.disabled = true;

  try {
    // The API module selects only source observations; derived display fields
    // (checklist, timeline, summary) stay local and are never trusted or stored.
    showTeamShare(await createTeamPlan(API_BASE, currentPlan));
    $('#save-status').textContent = 'Shared with team; copy or delete the capability below';
  } catch (error) {
    $('#save-status').textContent = 'Team save unconfirmed. A team copy may exist. Retry this plan before reloading.';
  } finally {
    button.disabled = false;
  }
}

function wireUpForm() {
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const alert = $('#form-error');
    alert.hidden = true;

    try {
      renderPlan(buildPlan(values()));
    } catch (exception) {
      alert.textContent = exception.message;
      alert.hidden = false;
      alert.focus({ preventScroll: true });
      alert.scrollIntoView({
        behavior: prefersReducedMotion.matches ? 'auto' : 'smooth',
        block: 'center',
      });
    }
  });

  form.addEventListener('reset', () => {
    setTimeout(() => {
      setDefaults();
      currentPlan = null;
      $('#result').hidden = true;
      $('#empty-result').hidden = false;
      $('#form-error').hidden = true;
    }, 0);
  });

  $('#load-sample').onclick = () => {
    Object.assign(form.elements.shiftName, { value: 'Community garden — afternoon setup' });
    form.elements.startTime.value = '13:00';
    form.elements.duration.value = '4';
    form.elements.temperature.value = '34';
    form.elements.humidity.value = '68';
    form.elements.intensity.value = 'moderate';
    form.elements.sun.value = 'direct';
    form.elements.ppe.value = 'standard';
    form.elements.acclimatized.checked = false;
    renderPlan(buildPlan(values()));
    location.hash = 'planner';
  };
}

function wireUpActions() {
  $('#save-plan').onclick = () => {
    if (!currentPlan) {
      return;
    }

    return addToHistory([currentPlan], 'Saved on this device');
  };

  $('#print-plan').onclick = () => window.print();

  $('#share-plan').onclick = sharePlan;

  $('#copy-team-plan-link').onclick = async () => {
    if (!hasActiveTeamLink()) {
      return;
    }

    try {
      const url = teamPlanUrl(API_BASE, teamShare.token);
      await navigator.clipboard.writeText(url);
      $('#save-status').textContent = 'Team retrieval URL copied';
    } catch {
      $('#save-status').textContent = 'Clipboard unavailable';
    }
  };

  $('#delete-team-plan').onclick = async () => {
    if (!hasActiveTeamLink()) {
      return;
    }

    const deleting = teamShare;
    const button = $('#delete-team-plan');
    button.disabled = true;
    try {
      const status = await deleteTeamPlan(API_BASE, teamShare.token);
      // Expiry may have freed the controls for another save during the request.
      if (teamShare !== deleting) return;
      clearTeamShare();
      $('#save-status').textContent = status === 204
        ? 'Team copy deleted'
        : 'Team copy was already absent; local link cleared';
    } catch {
      if (teamShare !== deleting) return;
      $('#save-status').textContent = 'Could not delete the team copy';
    } finally {
      button.disabled = false;
    }
  };

  $('#export-data').onclick = () => {
    const history = loadPlans();
    if (!history.items) return;
    const blob = new Blob(
      [JSON.stringify({ exportedAt: new Date().toISOString(), plans: history.items }, null, 2)],
      { type: 'application/json' },
    );
    const anchor = document.createElement('a');
    anchor.href = URL.createObjectURL(blob);
    anchor.download = 'heatshift-plans.json';
    anchor.click();
    URL.revokeObjectURL(anchor.href);
  };

  $('#import-data').onclick = () => $('#import-file').click();
  $('#import-file').addEventListener('change', async (event) => {
    const [file] = event.target.files || [];
    if (!file) return;
    try {
      assertImportFileSize(file.size);
      const imported = safeParsePlans(await file.text(), { strict: true });
      if (!imported.length) throw new Error('no valid plans');
      const suffix = imported.length === 1 ? '' : 's';
      await addToHistory(imported, 'Imported ' + imported.length + ' plan' + suffix);
    } catch (error) {
      showStatus(error instanceof RangeError
        ? error.message
        : 'Import failed: choose a HeatShift JSON export');
    } finally {
      event.target.value = '';
    }
  });

  $('#clear-data').onclick = () => {
    const snapshot = displayedRaw;
    if (confirm('Delete every HeatShift plan stored in this browser?')) {
      return deleteFromHistory(snapshot);
    }
  };
}

function wireUpInstallPrompt() {
  let installPrompt;

  window.addEventListener('beforeinstallprompt', (event) => {
    event.preventDefault();
    installPrompt = event;
    $('#install-button').hidden = false;
  });

  $('#install-button').onclick = async () => {
    if (!installPrompt) {
      return;
    }

    await installPrompt.prompt();
    await installPrompt.userChoice;
    installPrompt = null;
    $('#install-button').hidden = true;
  };
}

function registerServiceWorker() {
  if (!('serviceWorker' in navigator)) {
    return;
  }

  navigator.serviceWorker.register('./sw.js').catch(() => {
    $('#save-status').textContent = 'Offline setup unavailable';
  });
}

function bootstrap() {
  // Keep motion respectful for users requesting reduced motion.
  if (!prefersReducedMotion.matches) {
    initTiltScenes();
  }

  setDefaults();
  renderSavedPlans();
  wireUpForm();
  wireUpActions();
  restoreTeamShare();
  window.addEventListener('pageshow', scheduleTeamExpiry);
  document.addEventListener('visibilitychange', scheduleTeamExpiry);
  wireUpInstallPrompt();
  registerServiceWorker();
}

prefersReducedMotion.addEventListener('change', () => {
  // Reinitialize only when motion preference changes while the app is open.
  if (!prefersReducedMotion.matches) {
    initTiltScenes();
  }
});

bootstrap();
