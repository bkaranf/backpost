// The fact line of one goal on Home's live-only card (controller.ts liveCard): its speed, then its assist. Its own
// module, free of surface imports, so a node check runs it (tests/test_goal_facts.py).
import {num, withUnit} from '../format';

/** "81 km/h · assist Mate One": the speed at no decimal with a no-break space before km/h (format.ts withUnit, the
 * one number rule), then the assist; a part that is missing is left out. */
export function goalFacts(g: {speed_kmh?: unknown; assister?: unknown}): string {
  const speed = g.speed_kmh == null ? null : withUnit(num(Number(g.speed_kmh), 0), 'km/h');
  return [speed, g.assister ? 'assist ' + String(g.assister) : null].filter(Boolean).join(' · ');
}
