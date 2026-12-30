// The past entries of the Journal page (journal.past): the saved entries of closed play sessions, three rows on a page.
// Read-only. The controller draws it only while it is open and drops its rows when it closes.
import {useEffect, useLayoutEffect, useRef, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {JournalPastRow} from '../bridge';
import {clock, dateShort, dayMonth} from '../format';
import {useDelayedBusy} from '../loading';
import {Face} from './Journal';
import {MOODS, NONE_LABEL, count, sleepText} from './journalLogic';

export interface JournalPastProps {
  open: boolean;
  status: 'loading' | 'failed' | 'ready';
  /** A page the player asked for is on its way: the old rows stand until it comes. */
  paging: boolean;
  rows: JournalPastRow[];
  newer: boolean;
  older: boolean;
  onToggle(): void;
  onStep(way: 'older' | 'newer'): void;
  onRetry(): void;
  onSession(id: number): void;
}

const ROWS = 3;  // journal.PAST_ROWS: the placeholder rows of the first load
const NOT_SET = 'Not set';

function Row({row, onSession}: {row: JournalPastRow} & Pick<JournalPastProps, 'onSession'>): ReactElement {
  const day = dateShort(row.started_at);
  const time = clock(row.started_at);
  const subs = row.substances;
  const names = subs === null ? NOT_SET : subs.length ? subs.join(', ') : NONE_LABEL;
  return (
    <div className="jh-r" role="row" data-session={row.session}>
      <div className="jh-when" role="rowheader">
        <span className="jh-day">{day}</span>
        <span className="jh-time">{time}</span>
      </div>
      <div className="jh-mood" role="cell">
        {row.mood === null ? <span className="jh-none">{NOT_SET}</span> : (
          <>
            <Face level={row.mood} />
            <span>{MOODS[row.mood - 1]}</span>
          </>
        )}
      </div>
      <div role="cell" className={row.sleep === null ? 'jh-none' : undefined}>{sleepText(row.sleep)}</div>
      <div role="cell" className={subs === null ? 'jh-none' : undefined}>
        <span className="jh-subs" title={names}>{names}</span>
      </div>
      <div role="cell">
        {row.games ? (
          <>
            <span className={row.wins ? 'jh-won' : 'jh-none'}>{`${row.wins}W`}</span>
            {' '}
            <span className={row.losses ? 'jh-lost' : 'jh-none'}>{`${row.losses}L`}</span>
          </>
        ) : <span className="jh-none">No matches</span>}
      </div>
      <div role="cell" className="jh-end">
        {row.mmr_text ?? <span className="jh-none">{row.games ? 'Not known' : '—'}</span>}
      </div>
      <div role="cell" className="jh-end">
        <button type="button" className="jr-link backpost-plain" data-session={row.session}
          aria-label={`Open session, ${day}, ${time}`} onClick={() => onSession(row.session)}>
          Open session
        </button>
      </div>
    </div>
  );
}

/** The lines under the rows: each entry not complete, and each MMR gain that misses games. A date that two rows of the
 * page share comes with its time. */
function notesOf(rows: JournalPastRow[]): string[] {
  const dates = rows.map(row => dayMonth(row.started_at));
  return rows.flatMap((row, i) => {
    const date = dates[i]!;
    const name = dates.filter(d => d === date).length > 1 ? `${date}, ${clock(row.started_at)}` : date;
    return [
      row.complete ? '' : `${name} · Incomplete entry.${row.games ? ' Journal stats exclude these matches.' : ''}`,
      row.mmr_games && row.mmr_games < row.games
        ? `${name} · MMR change counts ${row.mmr_games} of ${count(row.games, 'match', 'matches')}.` : '',
    ].filter(Boolean);
  });
}

export function JournalPast(props: JournalPastProps): ReactElement {
  const {status, rows, newer, older} = props;
  const shapes = useDelayedBusy(status === 'loading');
  // A step that is disabled or a Try again that leaves takes the focus along. So the last of them focused is kept here,
  // and its focus goes to the other step, to Try again or to the title
  const held = useRef<'newer' | 'older' | 'retry' | null>(null);
  useLayoutEffect(() => {
    if (held.current === null || status === 'loading') return;
    const can = {newer, older, retry: status === 'failed'};
    const to = can[held.current] ? held.current : can.retry ? 'retry' : held.current === 'retry' ? 'title'
      : older ? 'older' : newer ? 'newer' : 'title';
    const id = `journal-past-${to}`;
    if (document.activeElement?.id !== id) document.getElementById(id)?.focus();
  });
  useEffect(() => {
    const on = (event: FocusEvent): void => {
      const which = /^journal-past-(newer|older|retry)$/.exec((event.target as HTMLElement).id);
      held.current = which ? which[1] as 'newer' | 'older' | 'retry' : null;
    };
    // The browser tells of a Try again that leaves while it still stands in the page: only after the drawing does its
    // place say whether it left or the player moved on
    const off = (event: FocusEvent): void => {
      const from = event.target as HTMLButtonElement;
      queueMicrotask(() => {
        if (from.isConnected && !from.disabled && document.activeElement === document.body) held.current = null;
      });
    };
    document.addEventListener('focusin', on);
    document.addEventListener('focusout', off);
    return () => {
      document.removeEventListener('focusin', on);
      document.removeEventListener('focusout', off);
    };
  }, []);
  const step = (way: 'newer' | 'older', word: string): ReactElement => (
    <button type="button" id={`journal-past-${way}`} className="jh-step backpost-plain" aria-label={`${word} entries`}
      disabled={!(way === 'newer' ? newer : older)} onClick={() => props.onStep(way)}>
      {word}
    </button>
  );
  const notes = notesOf(rows);
  return (
    <Card className="jh-card" id="journal-past" padding={5} elevation="none">
      <div className="jr-head">
        <h2 className="jr-h" id="journal-past-title" tabIndex={-1}>Past entries</h2>
        <div className="jh-steps">
          {step('newer', 'Newer')}
          {step('older', 'Older')}
        </div>
      </div>
      {status === 'loading' ? (
        <div className="jh-sk" id="journal-past-loading" role="status" aria-busy="true" aria-label="Loading past entries">
          {Array.from({length: ROWS}, (_, n) => (
            <span key={n} className={shapes ? 'backpost-skeleton jh-sk-row' : 'jh-sk-row'} aria-hidden="true" />
          ))}
        </div>
      ) : status === 'failed' ? (
        <div className="jr-err" role="alert" id="journal-past-error">
          <p className="jr-wait">{"Past entries didn't load."}</p>
          <Button id="journal-past-retry" variant="secondary" label="Try again" onClick={props.onRetry} />
        </div>
      ) : rows.length ? (
        <>
          <div className="jh-table" role="table" aria-label="Past entries" aria-busy={props.paging}>
            <div className="jh-r jh-th" role="row">
              <span role="columnheader">Session</span>
              <span role="columnheader">Mood</span>
              <span role="columnheader">Sleep</span>
              <span role="columnheader">Substances</span>
              <span role="columnheader">Ranked</span>
              <span role="columnheader" className="jh-end">MMR change</span>
              <span role="columnheader" aria-label="Session page" />
            </div>
            {rows.map(row => <Row row={row} key={row.session} onSession={props.onSession} />)}
          </div>
          {notes.length ? (
            <div className="jh-notes" id="journal-past-notes">
              {notes.map(note => <p key={note}>{note}</p>)}
            </div>
          ) : null}
        </>
      ) : (
        <p className="jr-wait jh-state" id="journal-past-none">No past entries yet.</p>
      )}
    </Card>
  );
}
