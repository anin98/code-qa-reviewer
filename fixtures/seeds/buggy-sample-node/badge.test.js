import { describe, it, expect } from 'vitest';
import AlertBadge from '@/components/AlertBadge';

describe('AlertBadge', () => {
  it('renders the severity level as a class', () => {
    const el = AlertBadge({ severity: 'Severe' });
    expect(el.props.className).toBe('badge badge-3');
  });
});
