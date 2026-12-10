import { severityRank } from '@/utils/severity';

/**
 * Sort alerts most severe first; ties keep their original order (stable).
 */
export function sortAlerts(alerts) {
  return [...alerts].sort((a, b) => severityRank(b.severity) - severityRank(a.severity));
}

/** Alerts whose [onset, expires) window contains `now` (Date). */
export function activeAlerts(alerts, now) {
  return alerts.filter((a) => new Date(a.onset) <= now && now < new Date(a.expires));
}
