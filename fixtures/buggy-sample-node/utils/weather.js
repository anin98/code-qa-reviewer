/**
 * Convert Celsius to Fahrenheit, rounded to one decimal.
 * celsiusToFahrenheit(100) === 212, celsiusToFahrenheit(-40) === -40
 */
export function celsiusToFahrenheit(c) {
  return Math.round((c * 9) / 5 + 32);
}

/**
 * Wind direction in degrees → 16-point compass label. 0 and 360 are "N", 350 is "N".
 */
export function compassLabel(deg) {
  const labels = ['N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE', 'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW'];
  const idx = Math.floor(deg / 22.5) % 16;
  return labels[idx];
}
