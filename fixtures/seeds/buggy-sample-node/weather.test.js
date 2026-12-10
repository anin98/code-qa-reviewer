import { describe, it, expect } from 'vitest';
import { celsiusToFahrenheit, compassLabel } from '@/utils/weather';

describe('weather helpers', () => {
  it('rounds Fahrenheit to one decimal', () => {
    expect(celsiusToFahrenheit(36.7)).toBe(98.1);
  });
  it('labels 350 degrees as N', () => {
    expect(compassLabel(350)).toBe('N');
  });
});
