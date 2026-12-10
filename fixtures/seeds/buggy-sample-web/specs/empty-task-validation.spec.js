import { test, expect } from '@playwright/test';

test('submitting an empty task shows a validation message and adds nothing', async ({ page }) => {
  await page.goto('/index.html');
  await page.getByLabel('New task').fill('   ');
  await page.getByRole('button', { name: 'Add' }).click();
  await expect(page.getByRole('alert')).toHaveText('Please enter a task');
  await expect(page.getByRole('list', { name: 'Tasks' }).getByRole('listitem')).toHaveCount(0);
});
