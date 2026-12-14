// The journal's pure rules, shared by the Setup card (Journal.tsx), the stats section (JournalStats.tsx) and the
// controller (ui/src/shell/controller.ts). No React here, so a test runs them in node (tests/test_journal_rules.py).
// The engine is the judge of every value (backpost/journal.py save, add_name, rename_name); these rules only build
// what a click sends and the words a value shows.

import {dateShort} from '../format';

/** The fixed, exclusive "None" pick (journal.NONE): recorded, no substance. */
export const NONE = 'none';
export const NONE_LABEL = 'None';
/** The entry's `day` while no Rocket League session is open (journal.NEXT_KEY): the next session's entry. */
export const NEXT_DAY = 'next';
export const SLEEP_MIN = 0;
export const SLEEP_MAX = 16;
export const SLEEP_STEP = 0.5;
/** The stepper's first press from "Not set" when no earlier night is recorded. */
export const SLEEP_FIRST = 7;
export const NAME_MAX = 40;
export const NAMES_MAX = 12;
const NBSP = ' ';

/** The mood words, low to high (journal.MOODS); the engine's reply sends the same list. */
export const MOODS = ['Very low', 'Low', 'OK', 'Good', 'Very good'];

/** A mood pick: a second press on the picked face removes the pick (null). */
export function moodPick(current: number | null | undefined, level: number): number | null {
  return current === level ? null : level;
}

/** The substances a chip press sends. `picked` is the entry's list (None, ["none"] or ids, removed ids too); `shown`
 * the ids of the chips on screen. "None" is exclusive: its pick clears the others, another pick clears it. A second
 * press removes a pick; nothing left is no pick (null). Only shown ids are sent: the engine keeps a removed name
 * that is already on the day's entry (journal.save). */
export function substancesPick(picked: (string | number)[] | null | undefined, shown: number[], chip: string | number): (string | number)[] | null {
  const now = Array.isArray(picked) ? picked : [];
  if (chip === NONE) return now.includes(NONE) ? null : [NONE];
  const ids = now.filter((v): v is number => typeof v === 'number' && shown.includes(v));
  const next = ids.includes(chip as number) ? ids.filter(v => v !== chip) : [...ids, chip as number];
  return next.length ? shown.filter(v => next.includes(v)) : null;
}

/** The Substances field's text: "Not set" for no pick, "None", else the picked names in the list's order
 * joined by ", "; a picked id that is not in the list (a name removed after the pick) is counted after them:
 * "Caffeine, 1 removed name", "2 removed names". `names` is the list (removed names are not in it). */
export function substancesText(picked: (string | number)[] | null | undefined,
  names: {id: number; name: string}[]): string {
  if (!Array.isArray(picked) || !picked.length) return 'Not set';
  if (picked.includes(NONE)) return NONE_LABEL;
  const ids = picked.filter((v): v is number => typeof v === 'number');
  const listed = names.filter(n => ids.includes(n.id)).map(n => n.name);
  const removed = ids.filter(v => !names.some(n => n.id === v)).length;
  const parts = removed ? [...listed, count(removed, 'removed name', 'removed names')] : listed;
  return parts.length ? parts.join(', ') : 'Not set';
}

/** True when the chip shows as picked. */
export function chipPicked(picked: (string | number)[] | null | undefined, chip: string | number): boolean {
  return Array.isArray(picked) && picked.includes(chip);
}

/** One stepper press: `dir` +1 or -1. From "Not set" the first press gives the last recorded night, else 7 h. */
export function sleepStep(current: number | null | undefined, dir: 1 | -1, last?: number | null): number {
  if (current === null || current === undefined) {
    return typeof last === 'number' && last >= SLEEP_MIN && last <= SLEEP_MAX ? last : SLEEP_FIRST;
  }
  const next = Math.round((current + dir * SLEEP_STEP) * 2) / 2;
  return Math.min(SLEEP_MAX, Math.max(SLEEP_MIN, next));
}

/** "7 h", "7.5 h" with a no-break space before the unit (format.ts); "Not set" for none. */
export function sleepText(value: number | null | undefined): string {
  if (value === null || value === undefined) return 'Not set';
  return `${Number.isInteger(value) ? value : value.toFixed(1)}${NBSP}h`;
}

/** The spinbutton's spoken value: "7.5 hours", "1 hour" or "Not set". */
export function sleepSpoken(value: number | null | undefined): string {
  if (value === null || value === undefined) return 'Not set';
  return `${Number.isInteger(value) ? value : value.toFixed(1)} ${value === 1 ? 'hour' : 'hours'}`;
}

/** The card's date from the entry's local day "2026-11-27": "Fri 27 Nov" or "Fri, Nov 27" (the Windows order,
 * format.ts dateShort; never a year); "" for a value that is not a day. */
export function dayLabel(day: string | null | undefined): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(day || ''));
  if (!m) return '';
  const date = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  if (Number.isNaN(date.getTime())) return '';
  return dateShort(date, date);
}

/** The head's mark and word: the warn mark while today is empty, else the ok mark. The engine sends the words. */
export function stateTone(state: string | null | undefined): 'warn' | 'ok' {
  return state === 'partial' || state === 'recorded' ? 'ok' : 'warn';
}

/** A name for the list, as the engine cleans it (spaces folded), or the refusal in the user's words; `taken` the names
 * in the list (the one renamed left out). The engine checks again. */
export function nameProblem(raw: string, taken: string[]): string | null {
  const text = raw.split(/\s+/).filter(Boolean).join(' ');
  if (text.length < 1 || text.length > NAME_MAX) return `Use 1 to ${NAME_MAX} characters.`;
  const folded = text.toLowerCase();
  if (folded === NONE_LABEL.toLowerCase() || taken.some(t => t.toLowerCase() === folded)) return 'That name is in the list.';
  return null;
}

/** A cell's spoken value: "33%, below your average". */
export function cellSpoken(text: string | null | undefined, look: string | null | undefined): string {
  const value = text || '';
  if (look === 'above') return `${value}, above your average`;
  if (look === 'below') return `${value}, below your average`;
  return value;
}

/** "1 game", "4 games"; "1 day", "4 days". */
export function count(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`;
}
