// The journal notice over the game: the start prompt when Rocket
// League starts on an empty day, and the popup after the first counted game of an empty day. It draws in the overlay
// host's lobby window (click-through, never the focus; the engine's journal.Tracker.notice_step sends
// {"op": "lobby", "open": true, "data": {"journal": ...}} and the close); the lobby surface hands `data.journal` here.
// Three lines: the warn mark and the title, the second line, and where to fill it in. The engine sends every word
// (journal.notice_view). A second pill under the pill's place: the pill's box and its three rows
// (journal-notice.css). No motion of its own and no time-left ring: `seconds` stays unread.
import type {ReactElement} from 'react';
import './journal-notice.css';

export interface NoticeWords {
  kind: string;
  title: string;
  line: string;
  hint: string;
}

export interface JournalNoticeData extends NoticeWords {
  kind: 'start' | 'popup' | (string & {});
  seconds?: number | null;
}

/** True for a lobby payload that is the journal notice. */
export function isJournalNotice(data: unknown): data is {journal: JournalNoticeData} {
  const j = data && typeof data === 'object' ? (data as {journal?: unknown}).journal : null;
  return !!j && typeof j === 'object' && typeof (j as JournalNoticeData).title === 'string';
}

function WarnMark(): ReactElement {
  return (
    <svg className="jn-ico" viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false">
      <path d="M8 3v6" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
      <circle cx="8" cy="12.5" r="1.2" fill="currentColor" />
    </svg>
  );
}

/** The box and its three lines, for this notice and the red one (RedNotice.tsx). */
export function NoticeBox({className, id, notice, inert}: {className: string; id: string; notice: NoticeWords; inert?: boolean}): ReactElement {
  return (
    <div className={className} id={inert ? undefined : id} data-kind={notice.kind} role={inert ? undefined : 'status'}>
      <p className="jn-title">
        <WarnMark />
        <span>{notice.title}</span>
      </p>
      <p className="jn-line">{notice.line}</p>
      <p className="jn-hint">{notice.hint}</p>
    </div>
  );
}

export function JournalNotice({notice, inert}: {notice: JournalNoticeData; inert?: boolean}): ReactElement {
  return <NoticeBox className="jn" id="journal-notice" notice={notice} inert={inert} />;
}
