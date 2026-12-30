import { expect, test } from '@playwright/test';

const token = 'browser_test_token_1234567890';
const path = '/api/v1/plans';

async function shareSample(page, expiresAt) {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.addInitScript(() => {
    window.HEATSHIFT_API_BASE = sessionStorage.getItem('test-api') ?? location.origin;
  });
  await page.route('**' + path, route => route.fulfill({
    status: 201,
    json: { shareToken: token, expiresAt },
  }));
  await page.goto('/');
  await page.getByRole('button', { name: 'Load sample' }).click();
  await expect(page.locator('#result-title')).toBeFocused();
  await page.locator('#share-plan').press('Enter');
  await expect(page.locator('#team-share-token')).toHaveText(token);
}

test('a team link belongs only to the issuing origin across reloads', async ({ page }) => {
  await shareSample(page, new Date(Date.now() + 60_000).toISOString());
  const original = new URL(page.url()).origin;
  const remove = page.locator('#delete-team-plan');
  await page.evaluate(() => sessionStorage.setItem('test-api', 'https://other.example'));
  await page.reload();
  await expect(remove).toBeHidden();
  await expect(page.locator('body')).not.toContainText(token);

  await page.evaluate(() => sessionStorage.setItem('test-api', ''));
  await page.reload();
  await expect(remove).toBeHidden();
  await page.evaluate(origin => sessionStorage.setItem('test-api', origin + '/'), original);
  await page.reload();
  await expect(remove).toBeVisible();
  await page.route(original + path + '/' + token, route => route.fulfill({ status: 204 }));
  await remove.press('Enter');
  await expect(remove).toBeHidden();
  expect(await page.evaluate(() => JSON.stringify(sessionStorage))).not.toContain(token);
});

test('an open tab retires its expired team link without a reload', async ({ page }) => {
  const now = new Date();
  await page.clock.install({ time: now });
  await shareSample(page, new Date(now.getTime() + 60_000).toISOString());
  await page.clock.fastForward(61_000);
  await expect(page.locator('#team-share-result')).toBeHidden();
  await expect(page.locator('#team-share-token')).toBeEmpty();
  expect(await page.evaluate(() => JSON.stringify(sessionStorage))).not.toContain(token);
});

test('legacy links without a known issuer are never reused', async ({ page }) => {
  await page.addInitScript(() => {
    window.HEATSHIFT_API_BASE = location.origin;
    sessionStorage.setItem('heatshift-active-team-share-v1', JSON.stringify({
      token: 'browser_test_token_1234567890', expiresAt: new Date(Date.now() + 60_000).toISOString(),
    }));
  });
  await page.goto('/');
  await expect(page.locator('#delete-team-plan')).toBeHidden();
  expect(await page.evaluate(() => JSON.stringify(sessionStorage))).not.toContain(token);
});

test('a late delete cannot clear a replacement link after expiry', async ({ page }) => {
  const now = new Date();
  await page.clock.install({ time: now });
  await shareSample(page, new Date(now.getTime() + 60_000).toISOString());
  let finish;
  const response = new Promise(resolve => { finish = resolve; });
  await page.route('**' + path + '/' + token, async route => {
    await response;
    await route.fulfill({ status: 204 });
  });
  const remove = page.locator('#delete-team-plan');
  const started = page.waitForRequest(request => request.method() === 'DELETE');
  await remove.press('Enter');
  await started;
  await page.clock.fastForward(61_000);
  const replacement = 'second_test_token_1234567890';
  await page.route('**' + path, route => route.fulfill({
    status: 201,
    json: { shareToken: replacement, expiresAt: new Date(now.getTime() + 120_000).toISOString() },
  }));
  await page.locator('#share-plan').press('Enter');
  const link = page.locator('#team-share-token');
  await expect(link).toHaveText(replacement);
  finish();
  await expect(remove).toBeEnabled();
  await expect(link).toHaveText(replacement);
  await page.reload();
  await expect(link).toHaveText(replacement);
});

test('invalid API settings keep the sample local', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.addInitScript(() => {
    window.HEATSHIFT_API_BASE = sessionStorage.getItem('test-api');
  });
  const sends = [];
  await page.route('**/*', route => {
    if (route.request().method() === 'POST') {
      sends.push(route.request().url());
      return route.abort();
    }
    return route.continue();
  });
  await page.goto('/');
  for (const api of [
    'http://example.test', 'https://user@example.test', 'https://example.test/path',
    'https://example.test?query', 'https://example.test#fragment', '/relative',
  ]) {
    await page.evaluate(value => sessionStorage.setItem('test-api', value), api);
    await page.reload();
    await page.getByRole('button', { name: 'Load sample' }).click();
    await expect(page.locator('#result-title')).toBeFocused();
    await page.locator('#share-plan').press('Enter');
    await expect(page.locator('#save-status')).toContainText(/offline/i);
    expect(sends).toEqual([]);
  }
});
