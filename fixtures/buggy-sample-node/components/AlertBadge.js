import { severityRank } from '@/utils/severity';

export default function AlertBadge({ severity }) {
  const level = severityRank(severity);
  return <span className={`badge badge-${level}`}>{severity}</span>;
}
