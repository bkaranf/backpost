// A live-only match (no replay read: pending, missing, or a playlist the app does not analyse) in the match pane,
// like any match: the head (result, score and the day played only), one plain
// line (live stats for now, or live stats only; the list's note beside it), then what the live data holds: the live
// sheet's stat rows and headline, and the goals (each part only when it is there;
// a live sheet without a goal says so). A lost match shows its facts at the cut. The data is the match's Matches
// list row (MatchRow: the controller hands it over, no extra call). Stats only: no line of advice. Every string from
// data is React text.
import type {ReactElement} from 'react';
import {Card} from '@astryxdesign/core/Card';
import type {LiveGoal, LiveMetric, MatchRow, ReplayDownloadState} from '../bridge';
import {dateShort, num as numText, rowScore, toDate, withUnit} from '../format';
import {LostFacts, isLost} from './Lost';
import {changeText} from './change';
import {dots, fullBand, str, type MvLiveText} from './MatchViewModel';
import {Meter, Parts, Section} from './MatchViewParts';
import {VisualKey} from '../parts/VisualKey';
import {REPLAY} from '../shell/words';

/** The plain line of a live-only match (the old inline details' words): a promise of all stats only while a
 * replay can still come; none once no replay can come (matches.MISSING_NOTE: `missing`, or the note REPLAY.none) or
 * for a skipped replay (matches.skipped_note: "Skipped: <reason>"). The engine's four replay words (words.ts). */
export function liveLine(m: MatchRow): string {
  if (m.missing || m.note === REPLAY.none) {
    return 'Live stats only. This match has no replay.';
  }
  const note = str(m.note);
  return note.startsWith(REPLAY.skipped) || note.startsWith('Not counted')
    ? 'Live stats only.'
    : 'Live stats for now. All stats come when the replay is read.';
}

/** The list's note beside the line when it says more than the line: the run's step ("Replay coming", "Reading
 * replay") or why the replay was skipped ("Skipped: Ended early (1:30)"); not "No replay". */
const noteOf = (m: MatchRow): string => (m.missing || m.note === REPLAY.none ? '' : str(m.note));

/** A live sheet value: the engine's text as it is, a bare number in the one number form (format.ts); none: ''. */
const shownValue = (value: unknown): string => (typeof value === 'number' ? numText(value, null) : str(value));

function LiveStat({row}: {row: LiveMetric}): ReactElement {
  // the band in full, as everywhere on the match view
  const ref = [fullBand(row.ref_label), shownValue(row.ref)].filter(Boolean).join(' ');
  // the reference and the signed gap; no trailing "below" word and no "N vs M" text
  const gap = dots(row.delta).filter(part => !/^(below|above)$/.test(part) && !/ vs /.test(part)).map(changeText);
  return (
    <div className="mv-row mv-live-row" role="row">
      <span className="mv-row-l" role="cell">
        {row.label}
      </span>
      <span className="mv-row-v" role="cell">
        {shownValue(row.value)}
      </span>
      <span role="cell">{row.bar == null && row.tick == null ? null : <Meter bar={row.bar ?? 0} tick={row.tick} />}</span>
      <span className="mv-row-ref" role="cell">
        {ref || '–'}
      </span>
      <span className="mv-row-usual" role="cell">
        {gap.join(' ') || '–'}
      </span>
    </div>
  );
}

function LiveGoalRow({goal, team, text}: {goal: LiveGoal; team: string; text: MvLiveText}): ReactElement {
  const mine = goal.kind === 'for';
  const other = team === 'blue' ? 'orange' : team === 'orange' ? 'blue' : '';
  // the side tag takes the scoring side's team colour (identity), never a judgement colour
  const side = mine ? (other ? team : '') : other;
  const speed = goal.speed_kmh == null ? '' : withUnit(numText(goal.speed_kmh, 0), 'km/h');
  const assist = goal.assister ? `assist ${goal.assister}` : '';
  return (
    <li className="mv-live-goal">
      <span className="mv-live-clock">{str(goal.clock).replace(/ left$/, '')}</span>
      <span className={`mv-live-side${side ? ` mv-${side}` : ''}`}>{mine ? text.tag_for : text.tag_against}</span>
      <span className="mv-live-who">{str(goal.scorer)}</span>
      <Parts className="mv-live-facts" list={[speed, assist]} />
    </li>
  );
}

/** The head and the live data of a live-only match. */
export function LiveMatch({m, text, replayDownload}: {m: MatchRow; text: MvLiveText; replayDownload?: ReplayDownloadState | null}): ReactElement {
  const lost = isLost(m);
  const result = lost ? '' : m.result === 'Win' || m.result === 'Loss' ? m.result : '';
  const tone = result === 'Win' ? 'mv-w' : result === 'Loss' ? 'mv-l' : 'mv-quiet';
  const stats = m.live_metrics ?? [];
  const goals = m.goals_live ?? [];
  const head = m.live_headline ?? null;
  // The head holds the result and the day played only (no mode, time, chip or "Ended early"): the row's local
  // date of the match end, else the day of its played_at, else its weekday
  const at = str(m.date) || str(m.played_at);
  const day = at && toDate(at) ? dateShort(at) : str(m.weekday);
  const note = noteOf(m);
  // the live sheet (stat rows or a headline): without it (an app started mid-match) no empty part is drawn
  const sheet = stats.length > 0 || !!(head && (head.line || head.sub));
  const score = rowScore(m.own, m.opp, m.score);
  return (
    <div id="m-live" className="mv-match" data-live={str(m.match_guid)}>
      <Card className="mv mv-head" padding={6} elevation="none">
        <div className="mv-head-main">
          <h1 id="m-result" className="mv-result" tabIndex={-1}>
            {result ? <span className={tone}>{result}</span> : null}
            <span className="mv-score">{score}</span>
          </h1>
          {day ? (
            <p id="m-meta" className="mv-meta">
              <span id="m-date">{day}</span>
            </p>
          ) : null}
        </div>
      </Card>
      {lost ? (
        <Section title="This match" id="m-live-lost">
          <LostFacts m={m} score={score} compact />
        </Section>
      ) : (
        <>
          <p id="m-live-line" className="mv-detail-line" role="status">
            <span>{liveLine(m)}</span>
            {note ? <span>{note}</span> : null}
          </p>
          {(m.missing || m.note === REPLAY.none) && (replayDownload === 'off' || replayDownload === 'expired') ? (
            <p id="m-live-tip" className="mv-detail-line mv-replay-tip">
              Save your replays in Rocket League, or turn on replay download in Settings for full stats.
            </p>
          ) : null}
          {sheet ? (
            <Section title="Live stats" id="m-live-stats" hint={head && head.line ? head.line : undefined}>
              {head && head.sub ? <Parts className="mv-live-sub" list={dots(head.sub)} /> : null}
              {stats.length > 0 ? (
                <VisualKey id="m-live-key" label="Key: Live stats" items={[
                  {mark: 'meter', tone: 'muted', name: 'bar', text: 'This match'},
                  {mark: 'tick', name: 'ref', text: 'The reference'},
                ]} />
              ) : null}
              {stats.length > 0 ? (
                <div className="mv-table mv-live-table" role="table" aria-label="Live stats">
                  <div className="mv-row mv-row-h" role="row">
                    <span role="columnheader">Stat</span>
                    <span role="columnheader" className="mv-r">
                      This match
                    </span>
                    {/* The bar's column has no header text; the key above names the bar and the tick */}
                    <span role="columnheader" aria-label="This match as a bar, with the reference" />
                    <span role="columnheader">Reference</span>
                    <span role="columnheader" className="mv-r">
                      Difference
                    </span>
                  </div>
                  {stats.map((row, i) => (
                    <LiveStat row={row} key={`${i}-${row.label}`} />
                  ))}
                </div>
              ) : null}
            </Section>
          ) : null}
          {goals.length > 0 ? (
            <Section title="Goals" id="m-live-goals">
              <ul className="mv-live-goals">
                {goals.map((goal, i) => (
                  <LiveGoalRow goal={goal} team={str(m.team)} text={text} key={i} />
                ))}
              </ul>
            </Section>
          ) : sheet && m.goals_live && text.no_goals ? (
            // the live sheet is there and its known goals hold none (a 0-0 match): its words, as the old details under
            // the row said; goals not known (goals_live null: Backpost joined after the goals) draw no Goals part
            <Section title="Goals" id="m-live-goals">
              <p className="mv-hint">{text.no_goals}</p>
            </Section>
          ) : null}
        </>
      )}
    </div>
  );
}
