import { test, expect } from '@playwright/test';

test('the Completed filter shows only completed tasks', async ({ page }) => {
  await page.goto('/index.html');
  for (const title of ['Buy milk', 'Walk dog']) {
    await page.getByLabel('New task').fill(title);
    await page.getByRole('button', { name: 'Add' }).click();
  }
  await page.getByRole('checkbox', { name: 'Complete Buy milk' }).check();
  await page.getByRole('button', { name: 'Completed' }).click();
  const items = page.getByRole('list', { name: 'Tasks' }).getByRole('listitem');
  await expect(items).toHaveCount(1);
  await expect(items).toHaveText(['Buy milk Remove']);
});
