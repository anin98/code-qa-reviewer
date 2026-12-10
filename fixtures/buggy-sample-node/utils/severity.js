const RANK = { Extreme: 4, Severe: 3, Moderate: 2, Minor: 1 };

/** CAP severity → rank; unknown severities rank 0. */
export function severityRank(sev) {
  return RANK[sev] ?? 0;
}
