// The keyboard focus when the control that held it goes. Opening a
// match hides the Matches table with the row that had the focus; Newer and Older turn off while a match loads and at
// the ends of the list; All matches or Esc hides the match pane. The focus then fell to the page body, and the next Tab
// started again at the title bar. These rules put it back: in the pane on the match's heading (#m-result) or on the
// nav button the player was on, and back in the table on the row of the match that was open.
// - Chromium drops the focus from a hidden or turned-off control only some frames later, after these rules ran; so a
//   focus on a control with no box, a turned-off one or one no longer in the page counts as lost already.
// - A focus is put back when it left a control of the Matches page (#page-matches: a table row, the rail, the match
//   pane), or a control of another page that opened the match (Shell.tsx). A cold open with nothing focused (the
//   #match/<id> route, window.backpostOpenMatch, the engine's open_latest) leaves the focus alone, so no focus ring
//   appears on the match's heading.
// - A focus that is on a control that still takes keys is never moved.
// Used by MatchView.tsx, MatchViewLive.tsx (the heading), Matches.tsx, Shell.tsx (a page change), Restore.tsx (its
// steps) and keptFocus.ts.
// tests/test_match_list_access.py runs this file under Node's type stripping (a fake document);
// tests/test_match_list_access_slow.py drives the built bundle.
import type {MatchList} from './bridge';

/** The parts of a document these rules read (the page's document; a fake one in the test). */
export interface FocusDoc {
  activeElement: Element | null;
  body: Element | null;
  querySelector(selector: string): Element | null;
}

/** The page that holds the Matches table, the rail and the match pane (Shell.tsx). */
export const MATCHES_PAGE = '#page-matches';

/** True for a control that takes no key: no longer in the page, drawn with no box (hidden) or turned off. */
function dead(el: Element): boolean {
  return !el.isConnected || el.getClientRects().length === 0 || (el as HTMLButtonElement).disabled === true
    || el.getAttribute('aria-disabled') === 'true';
}

/** True when the focus is on any element. Try again leaves the page with its own focus, which falls to the body; so once
 * the answer is drawn, a focus on an element is the player's own move, and no card takes it back. */
export function focusMoved(doc: FocusDoc): boolean {
  const el = doc.activeElement;
  return el !== null && el !== doc.body;
}

/** True when the focus is on nothing (the page body) or on a control that takes no key any more. */
export function focusLost(doc: FocusDoc): boolean {
  const el = doc.activeElement;
  return el === null || el === doc.body || dead(el);
}

/** True when the focus is on a control of the Matches page that takes no key any more (hidden, turned off or gone).
 * Nothing focused (the body) is false: a cold open. */
export function focusLeft(doc: FocusDoc): boolean {
  const el = doc.activeElement;
  if (el === null || el === doc.body || !dead(el)) {
    return false;
  }
  return !el.isConnected || doc.querySelector(MATCHES_PAGE)?.contains(el) === true;
}

/** Focuses the first of `selectors` that is drawn (has a box) and not turned off; returns its selector, or '' for
 * none. The page keeps its scroll unless `scroll` (a table row back in the list comes into view). */
export function focusFirst(doc: FocusDoc, selectors: readonly string[], scroll = false): string {
  for (const selector of selectors) {
    const el = selector ? (doc.querySelector(selector) as HTMLElement | null) : null;
    if (!el || dead(el)) continue;
    el.focus({preventScroll: !scroll});
    if (doc.activeElement === el) return selector;
  }
  return '';
}

const NAV: Record<string, string> = {'#m-newer': '#m-older', '#m-older': '#m-newer'};

/** The nav button's selector for a focused element's id ("#m-newer", "#m-older"); '' for any other element. */
export const navOf = (id: string): string => (NAV[`#${id}`] ? `#${id}` : '');

/** The match pane's focus between draws: the open match, a focus that left a control and is still to place, the nav
 * button last focused. */
export interface PaneFocus {
  key: string;
  pending: boolean;
  nav: string;
}

export const PANE_FOCUS: PaneFocus = {key: '', pending: false, nav: ''};

/** True when the focus is on a control of the Matches page. The pane reads it while it renders, before React changes
 * the page: a control that the draw then removes (React removes it, and the browser moves the focus to the body at
 * once) shows up after the draw only as a focus on the body. */
export function focusInPage(doc: FocusDoc): boolean {
  const el = doc.activeElement;
  return el !== null && el !== doc.body && doc.querySelector(MATCHES_PAGE)?.contains(el) === true;
}

/** After each draw of the match pane; `key` names the open match ('' for none); `before`: focusInPage while the pane
 * rendered. A focus that left a control of the Matches page, or that `was` owes already, is held until the pane can
 * take it: back on the nav button it left once that is on again, else on the other one (at an end of the list), else on
 * the match's heading. It left when the focused control is hidden or turned off (the table row, Newer or Older), or
 * when the focus is on the body now but was on the page as the pane rendered (the heading, a section tab or Try again,
 * which a new load took out).
 * Nothing focused before (a cold open) is left alone. Returns the state for the next draw. */
export function keepPaneFocus(doc: FocusDoc, was: PaneFocus, key: string, before = false): PaneFocus {
  if (!key) {
    return PANE_FOCUS;
  }
  const active = doc.activeElement;
  if (!focusLost(doc)) {
    return {key, pending: false, nav: navOf(active?.id ?? '')};
  }
  const body = active === null || active === doc.body;
  const left = body ? before : focusLeft(doc);
  const next: PaneFocus = {key, pending: left || was.pending, nav: left && !body ? navOf(active?.id ?? '') : was.nav};
  if (!next.pending) {
    return next;
  }
  const hit = focusFirst(doc, next.nav ? [next.nav, NAV[next.nav] ?? '', '#m-result'] : ['#m-result']);
  return hit ? {key, pending: false, nav: navOf(hit.slice(1))} : next;
}

/** The selector of the open match's row in the Matches table ('' with no match open). `selLive`: a live-only match's
 * guid without dashes, upper case (the row's data-live holds the guid as sent). */
export function openRowOf(list: MatchList | null, sel: number | null, selLive: string): string {
  if (sel != null) {
    return `#m-sessions [data-game="${Number(sel)}"]`;
  }
  for (const session of selLive ? (list?.sessions ?? []) : []) {
    for (const m of session.rows ?? []) {
      const guid = typeof m.match_guid === 'string' ? m.match_guid : '';
      if (m.replay === false && guid.replace(/-/g, '').toUpperCase() === selLive) {
        return `#m-sessions [data-live="${guid.replace(/["\\]/g, '\\$&')}"]`;
      }
    }
  }
  return '';
}

/** The pane owes a focus (its PaneFocus.pending after its last draw): MatchView.tsx sets it, Matches.tsx reads and
 * clears it. Esc or All matches while a match loads finds the focus on the body (the browser already moved it off the
 * hidden row or the removed heading); the row then takes it, and the pane owes it no more.
 * `opened`: a control of another page opened the match (Shell.tsx sets it, MatchView.tsx clears it). Only the heading
 * may take that focus: the nav button of the visit before would step to another match at the next Space or Enter. */
export const PANE_OWED = {on: false, opened: false};

/** Back in the table (All matches, Esc): a focus that left a control of the pane or the rail, or a focus on the body
 * that the pane still owes (`owed`), goes to the row of the match that was open (`was`, the open row at the last
 * draw), brought into view. Returns the open row now, for the next draw. */
export function returnFocus(doc: FocusDoc, was: string, open: string, owed = false): string {
  const body = doc.activeElement === null || doc.activeElement === doc.body;
  if (!open && was && (focusLeft(doc) || (owed && body))) {
    focusFirst(doc, [was], true);
  }
  return open;
}
