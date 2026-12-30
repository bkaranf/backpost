// The red notice over the game, in the place of the journal notice and with its box and three lines
// (JournalNotice.tsx NoticeBox). The engine decides when it shows and sends every word (backpost/red_notice.py sends
// {"op": "lobby", "open": true, "data": {"red": ...}} and the close).
import type {ReactElement} from 'react';
import {NoticeBox, type NoticeWords} from './JournalNotice';

/** True for a lobby payload that is the red notice. */
export function isRedNotice(data: unknown): data is {red: NoticeWords} {
  const r = data && typeof data === 'object' ? (data as {red?: unknown}).red : null;
  return !!r && typeof r === 'object' && typeof (r as NoticeWords).title === 'string';
}

export function RedNotice({notice, inert}: {notice: NoticeWords; inert?: boolean}): ReactElement {
  return <NoticeBox className="jn jn-red" id="red-notice" notice={notice} inert={inert} />;
}
