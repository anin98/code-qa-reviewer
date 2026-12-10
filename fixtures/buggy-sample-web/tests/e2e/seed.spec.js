// Hand-written seed spec: the style generated specs should follow (qap.yaml web.seed_test).
import { test, expect } from '@playwright/test';

test('adding a task shows it in the list and updates the counter', async ({ page }) => {
  await page.goto('/index.html');
  await page.getByLabel('New task').fill('Buy milk');
  await page.getByRole('button', { name: 'Add' }).click();
  await expect(page.getByRole('list', { name: 'Tasks' }).getByRole('listitem')).toHaveCount(1);
  await expect(page.getByText('Buy milk')).toBeVisible();
  await expect(page.getByTestId('count')).toHaveText('1 item left');
});
