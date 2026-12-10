import { test, expect } from '@playwright/test';

test('removing an active task decrements the counter', async ({ page }) => {
  await page.goto('/index.html');
  for (const title of ['Buy milk', 'Walk dog']) {
    await page.getByLabel('New task').fill(title);
    await page.getByRole('button', { name: 'Add' }).click();
  }
  await page.getByRole('button', { name: 'Remove Buy milk' }).click();
  await expect(page.getByTestId('count')).toHaveText('1 item left');
});
