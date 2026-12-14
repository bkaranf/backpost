// The Setup tab's dot. One verdict from what the shell already polls: checks().
// - 'fault' (red): a check at level "problem" (the config, the Stats API, a broken
//   check; the rl_install row of a PC with only the Steam version). Stats stop: something is wrong.
// - 'needs' (quiet amber): a check at level "warning".
// - null: nothing to do, or not known yet (no dot before the first answer).
// No replays yet is no fault and no task: a missing or empty replay folder (check level
// "empty") gives no dot.

export type SetupVerdict = 'fault' | 'needs' | null;

interface CheckItem {
  name?: string;
  level?: string;
}

const IGNORED_CHECKS = new Set(['replay_source']);

export function setupVerdict(
  checks: {items?: CheckItem[] | null} | null | undefined,
  _replays?: {count?: number | null} | null | undefined,
): SetupVerdict {
  const items = ((checks && Array.isArray(checks.items) ? checks.items : []) as CheckItem[])
    .filter(c => !IGNORED_CHECKS.has(String(c.name)));
  if (items.some(c => c.level === 'problem')) return 'fault';
  if (items.some(c => c.level === 'warning')) return 'needs';
  return null;
}
