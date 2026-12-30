// The overlay sheet: the match report over the game, in the 720 x 820 box. One view, in this order: the header
// (the result, Close, the match line, one row per chord), then the body, which scrolls: the match's fact line, This
// game (up to three stat highlight tiles, then the stat rows), then the goals (stats first); the footer holds the
// session line. Stats only: no line of advice, tone or judgement.
// The sheet opens at the top of the body.
// The old page script (ui/src/overlay-host.ts) hands over the report payload, the chords, whether the
// sheet is open and the focus hint; everything drawn here is React text.
// The ids and class names are kept names: the page checks, the host and the replica read them.
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type MouseEvent,
  type ReactElement,
  type ReactNode,
} from 'react';
import {gameLabel} from '../gameLabel';
import {num, SCORE_SEP, withUnit} from '../format';
import type {OwnerStats} from '../bridge';
import {Diff} from '../parts/Diff';
import {targetColourStyle, targetRankKey, targetRankLabel} from '../parts/TargetRankBar';
import {changeText, diffWords, type DiffSide} from './change';
import {SHEET_FACES, facesLoaded, loadFaces} from './faces';  // The faces of sheet.css
import {highlightsOf, HighlightTiles} from './Highlight';
import {StatSummary, highlightedKeys} from './StatSummary';
import {APP_NAME} from '../shell/words';
import {hintDevice, hintOption, type HintDevice} from './KeyHint';  // The one rule of every hint over the game
import './sheet.css';

interface Goal {
  n: number;
  num?: number;
  kind?: string;
  live?: boolean;
  clock?: string;
  scorer?: string;
  assister?: string | null;
  speed_kmh?: number | null;
}
interface Row {
  /** The stat's site key (matches.TILE_KEYS); a highlight of that key or measure hides the row. */
  site_key?: string | null;
  label?: string;
  value?: unknown;
  ref?: string | null;
  ref_label?: string | null;
  ref_legend?: string | null;
  line?: string;
  bar?: number | null;
  tick?: number | null;
  last10?: unknown;
  last_text?: string;
  /** Stat in the last N full games, oldest to newest (short games under 3:00 omitted), and their average. */
  last_series?: unknown;
  last_mean?: unknown;
  last_slots?: unknown;
  status?: string;
  delta?: string;
}
/** The report file the engine writes (backpost/debrief.py build, backpost/debrief_ui.py for the live one). */
export interface SheetPayload {
  game_id?: number | null;
  match_guid?: string | null;
  live?: boolean;
  result?: Record<string, unknown> | string | null;
  meta?: Record<string, unknown> | null;
  when?: string | null;
  /** The match's fact line ("2nd of 6 on score (412)", "3 saves", ... joined with middle dots); only sub is read. */
  verdict?: {sub?: string | null} | null;
  /** The match's stat highlights (highlights.match_highlights); null or absent: none drawn. */
  highlights?: unknown;
  goals?: Record<string, unknown>[] | null;
  goals_for?: Record<string, unknown>[] | null;
  goals_live?: Record<string, unknown>[] | null;
  clean_sheet?: {saves?: number} | null;
  rows?: Row[] | null;
  /** The owner's stored stats of the match through the registry (stat_list.owner_summary); replay reports only. */
  stats?: OwnerStats | null;
  live_metrics?: Row[] | null;
  live_headline?: {line?: unknown; sub?: unknown} | null;
  line?: Record<string, unknown> | null;
  session?: {line?: string | null} | null;
  empty?: Record<string, string> | null;
  text?: Record<string, string | null> | null;
}
export interface SheetProps {
  payload: SheetPayload | null;
  /** One entry per key: {hide: ["Ctrl", "Shift", "F8"], report: ["Ctrl", "Shift", "R"]}; [] hides that row. */
  chords: {hide: string[]; report: string[]};
  /** The controller buttons as keycap names (the sheet's, which also closes it, and the open-in-app one); ''
   *  for not set. Absent: both ''. */
  pads?: {sheet: string; report: string};
  /** The last input device. Absent: 'keyboard'. */
  device?: HintDevice;
  open: boolean;
  /** One line in the footer when Windows refused the sheet the focus. */
  hint: string;
  seq: number;
  /** Called once a render is in the DOM with the faces loaded. `state` is the goals layout ("goals"). */
  onCommit?(seq: number, state: string): void;
  /** Close was clicked. */
  onClose?(): void;
  /** True when drawn as an inert preview (Settings): omits ids and skips observers, face loads and timers. */
  inert?: boolean;
}

const str = (value: unknown): string => (value == null ? '' : String(value));
const clamp = (value: unknown): number => Math.max(0, Math.min(1, Number(value) || 0));
const mmss = (seconds: number): string =>
  `${Math.floor(Math.max(0, seconds) / 60)}:${String(Math.floor(Math.max(0, seconds) % 60)).padStart(2, '0')}`;
const ago = (seconds: number): string =>
  seconds < 3600
    ? mmss(seconds)
    : withUnit(num(Math.floor(seconds / (seconds < 48 * 3600 ? 3600 : 86400)), 0), seconds < 48 * 3600 ? 'h' : 'd');
// A line Python joined with ' · ' is split back into its parts; the parts sit apart with no glyph between them.
const dots = (value: unknown): string[] => str(value).split(' · ').filter(Boolean);
const plain = (list: unknown[]): string => list.filter(Boolean).join(', ');
const fill = (template: string, values?: Record<string, unknown>): string =>
  template.replace(/\{(\w+)\}/g, (all, name: string) => (values && values[name] != null ? String(values[name]) : all));
function Parts({list, assist}: {list: ReactNode[]; assist?: number}): ReactElement | null {
  if (!list.length) {
    return null;
  }
  return (
    <span className="parts">
      {list.map((part, i) => (
        <span key={i} className={i === assist ? 'assist' : undefined}>
          {part}
        </span>
      ))}
    </span>
  );
}

interface MovedRow {
  key?: string;
  label?: string | null;
  short?: string | null;
  value_text?: string | null;
  usual_text?: string | null;
  change_text?: string | null;
  ssl_word?: string | null;
  ssl_text?: string | null;
  /** The usual lies on one side of the SSL median and this match on the other: the row names SSL, not the usual. */
  past_ssl?: boolean | null;
  side?: string | null;
}
interface MovedSame {
  key?: string;
  label?: string | null;
  short?: string | null;
}
interface SheetMoved {
  state?: string | null;
  mode?: string | null;
  n?: number | null;
  need?: number | null;
  text?: string | null;
  toward_label?: string | null;
  away_label?: string | null;
  same_label?: string | null;
  also_toward_label?: string | null;
  also_away_label?: string | null;
  target_rank?: string | null;
  target_label?: string | null;
  toward?: MovedRow[] | null;
  away?: MovedRow[] | null;
  /** The stats that moved past the five drawn rows of each list, by name. */
  also_toward?: MovedSame[] | null;
  also_away?: MovedSame[] | null;
  rows?: MovedRow[] | null;
  same?: MovedSame[] | null;
}
const MOVED_MAX = 5;
const SAME_LABEL = 'About the same as your usual';
/** A line of stat names under the lists: its lead words and the names. */
interface NameLine {
  key: string;
  lead: string;
  names: string[];
}

function movedList<T>(value: unknown): T[] {
  return Array.isArray(value) ? value.filter((item): item is T => !!item && typeof item === 'object') : [];
}

function movedOf(raw: unknown): {
  state: 'thin' | 'ready';
  text: string;
  targetKey: string;
  targetLabel: string;
  towardLabel: string;
  awayLabel: string;
  toward: MovedRow[];
  away: MovedRow[];
  neutral: MovedRow[];
  lines: NameLine[];
} | null {
  if (!raw || typeof raw !== 'object') {
    return null;
  }
  const m = raw as SheetMoved;
  const targetKey = targetRankKey(m.target_rank);
  const targetLabel = targetRankLabel(targetKey, m.target_label);
  if (m.state === 'thin') {
    const need = num(Number(m.need ?? 10), 0);
    const have = num(Number(m.n ?? 0), 0);
    const mode = str(m.mode) || 'this playlist';
    return {
      state: 'thin',
      text: str(m.text) || `Your usual needs ${need} matches of ${mode}. You have ${have}.`,
      targetKey,
      targetLabel,
      towardLabel: '',
      awayLabel: '',
      toward: [],
      away: [],
      neutral: [],
      lines: [],
    };
  }
  const towardAll = movedList<MovedRow>(m.toward);
  const awayAll = movedList<MovedRow>(m.away);
  const neutralAll = towardAll.length || awayAll.length ? [] : movedList<MovedRow>(m.rows);
  const namesOf = (list: MovedSame[]): string[] => list.map(item => str(item.short) || str(item.label)).filter(Boolean);
  const lines: NameLine[] = [
    {key: 'also-toward', lead: str(m.also_toward_label) || `Also moved toward ${targetLabel}`,
      names: namesOf([...towardAll.slice(MOVED_MAX), ...movedList<MovedSame>(m.also_toward)])},
    {key: 'also-away', lead: str(m.also_away_label) || `Also moved away from ${targetLabel}`,
      names: namesOf([...awayAll.slice(MOVED_MAX), ...movedList<MovedSame>(m.also_away)])},
    {key: 'same', lead: str(m.same_label) || SAME_LABEL,
      names: namesOf([...movedList<MovedSame>(m.same), ...neutralAll.slice(MOVED_MAX)])},
  ].filter(line => line.names.length > 0);
  if (!towardAll.length && !awayAll.length && !neutralAll.length && !lines.length) {
    return null;
  }
  const toward = towardAll.slice(0, MOVED_MAX);
  const away = awayAll.slice(0, MOVED_MAX);
  const neutral = neutralAll.slice(0, MOVED_MAX);
  return {
    state: 'ready',
    text: '',
    targetKey,
    targetLabel,
    towardLabel: str(m.toward_label) || `Moved the way ${targetLabel} sits`,
    awayLabel: str(m.away_label) || `Moved away from ${targetLabel}`,
    toward,
    away,
    neutral,
    lines,
  };
}

function targetSideWord(raw: unknown, targetLabel: string): string {
  const w = str(raw);
  if (w === 'Higher') return `Above ${targetLabel}`;
  if (w === 'Lower') return `Below ${targetLabel}`;
  return '';
}

function MovedListRow({
  row,
  side,
  targetLabel,
}: {
  row: MovedRow;
  side: 'toward' | 'away' | 'neutral';
  targetLabel: string;
}): ReactElement {
  const name = str(row.short) || str(row.label);
  const sslWord = side === 'neutral' ? '' : targetSideWord(row.ssl_word, targetLabel);
  const value = str(row.value_text);
  const usual = str(row.usual_text);
  const usualText = usual ? `usual ${usual}` : '';
  const ssl = str(row.ssl_text);
  const past = side !== 'neutral' && row.past_ssl === true && ssl ? `past ${targetLabel} ${ssl}` : '';
  const change = str(row.change_text);
  return (
    <div
      className="sm-row"
      role="group"
      data-key={str(row.key) || undefined}
      aria-label={plain([name, sslWord, value, past, usualText, change])}
    >
      <span className="sm-name">{name}</span>
      <span className="sm-side">{sslWord}</span>
      <span className="sm-val num">{value}</span>
      <span className="sm-usual">{past || usualText}</span>
      <span className="sm-chg num">{change}</span>
    </div>
  );
}

const isLive = (p: SheetPayload | null): boolean => p?.live === true;

// The live report's goals (Stats API, both teams) in match order.
function liveGoals(p: SheetPayload): Goal[] {
  return (Array.isArray(p.goals_live) ? p.goals_live : [])
    .filter(goal => goal && typeof goal === 'object')
    .map((goal, index) => ({
      ...(goal as object),
      n: index + 1,
      live: true,
    }));
}
// The replay report's goals: the goals against with the goals for, in the order of the payload's shared
// `num` (the engine decides it); a payload from before `num` keeps its match-clock order.
function replayGoals(p: SheetPayload): Goal[] {
  const legacy = (clock: unknown): number => {
    const m = /^(\+)?(\d+):(\d{2})/.exec(str(clock));
    if (!m) {
      return Infinity;
    }
    const s = Number(m[2]) * 60 + Number(m[3]);
    return m[1] || /OT/.test(str(clock)) ? 10000 + s : -s;
  };
  const against = (Array.isArray(p.goals) ? p.goals : []).map(goal => ({...goal, kind: 'against'}) as unknown as Goal);
  const scored = (Array.isArray(p.goals_for) ? p.goals_for : [])
    .filter(goal => goal && typeof goal === 'object')
    .map(
      goal =>
        ({kind: 'for', num: goal.num, clock: goal.clock, scorer: goal.scorer}) as unknown as Goal,
    );
  const all = scored.length ? [...against, ...scored] : against;
  const numbered = all.every(goal => Number.isFinite(goal.num));
  return all
    .map((goal, index) => [goal, index] as const)
    .sort((a, b) => (numbered ? a[0].num! - b[0].num! : legacy(a[0].clock) - legacy(b[0].clock)) || a[1] - b[1])
    .map(([goal], index) => ({...goal, n: numbered ? goal.num! : index + 1}));
}
function resultData(value: unknown): Record<string, unknown> | null {
  if (typeof value === 'string') {
    const m = /^(win|loss|draw)\s+(\d+)[–-](\d+)/i.exec(value);
    return m ? {word: m[1], own: m[2], opp: m[3], ended_early: /Ended early/.test(value)} : null;
  }
  return value && typeof value === 'object' ? (value as Record<string, unknown>) : null;
}
function ResultLine({payload}: {payload: SheetPayload | null}): ReactNode {
  const value = payload?.result;
  if (value && typeof value === 'object' && value.abandoned) {
    return 'Match abandoned';
  }
  const data = resultData(value);
  if (!data) {
    return typeof value === 'string' ? value : '';
  }
  const word = str(data.word);
  // the score in the pill's number form (overlay-host.ts pillProps, Pill.tsx): one form on both surfaces
  return (
    <>
      {word.charAt(0).toUpperCase() + word.slice(1).toLowerCase()}
      <span className="num">
        <span className="y">{num(Number(data.own), 0)}</span>
        <span className="d">{SCORE_SEP}</span>
        <span className="t">{num(Number(data.opp), 0)}</span>
      </span>
      {data.ended_early ? <span className="mark">Ended early</span> : null}
    </>
  );
}

function Keys({name, keys}: {name: string; keys: string[]}): ReactElement {
  return (
    <span className="chord" data-chord={name}>
      {keys.map((key, i) => (
        <span className="key" key={i}>
          {key}
        </span>
      ))}
    </span>
  );
}

/** When the match was, and how long ago it ended ("ended 2:10 ago"). The age moves on each second while the sheet is
 *  open, in this node alone: a commit of the whole sheet makes the page measure every element again (overlay-host.ts
 *  fit), over the running game. */
function MatchWhen({when, ended, open, id}: {when: string; ended: unknown; open: boolean; id?: string}): ReactElement {
  const [, tick] = useState(0);
  const counts = open && typeof ended === 'number';
  useEffect(() => {
    if (!counts) {
      return undefined;
    }
    const timer = setInterval(() => tick(n => n + 1), 1000);
    return () => clearInterval(timer);
  }, [counts]);
  const list = [when, typeof ended === 'number' ? `ended ${ago(Date.now() / 1000 - ended)} ago` : ''].filter(Boolean);
  return (
    <span id={id} data-plain={plain(list)}>
      <Parts list={list} />
    </span>
  );
}

const CLOSE = 'M3.4 2 8 6.6 12.6 2 14 3.4 9.4 8l4.6 4.6-1.4 1.4L8 9.4 3.4 14 2 12.6 6.6 8 2 3.4z';

export function Sheet(props: SheetProps): ReactElement {
  const {payload, chords, open, hint, seq, onCommit, onClose, inert} = props;
  const id = (name: string): string | undefined => (inert ? undefined : name);
  // Each header hint names one option by the one rule (KeyHint.tsx hintOption), each on its own action: Close's
  // key is Esc (always set), its button the sheet's; the open-in-app line's key and button are that action's
  const device = hintDevice(props.device);
  const pads = {sheet: typeof props.pads?.sheet === 'string' ? props.pads.sheet : '',
    report: typeof props.pads?.report === 'string' ? props.pads.report : ''};
  const closeOption = hintOption(device, ['Esc'], pads.sheet);
  const reportOption = hintOption(device, chords.report, pads.report);
  const [faces, setFaces] = useState(() => (inert ? true : facesLoaded(SHEET_FACES)));
  const [more, setMore] = useState(0);
  const body = useRef<HTMLDivElement>(null);
  const text = useRef<HTMLDivElement>(null);
  const wasOpen = useRef(false);
  const sent = useRef('');

  const p = payload;
  const live = isLive(p);
  const goals = p ? (live ? liveGoals(p) : replayGoals(p)) : [];

  // The payload's own words: `text` (report sentences with {name} fields) and `empty` (the empty states).
  const none = (key: string): string => str(p?.empty?.[key]);
  const phrase = (key: string): string => str(p?.text?.[key]);
  const T = (key: string, values?: Record<string, unknown>): string => fill(phrase(key), values);

  const tagged = live || (Array.isArray(p?.goals_for) && p.goals_for.length > 0);
  const against = (!live && Array.isArray(p?.goals) ? p.goals : []) as unknown as Goal[];
  const state = 'goals';
  // A live report's goals are known only as a list (the engine writes null when Backpost joined after the goals):
  // goals not known draw no goals part. The list stays mounted (its scroll watch is set once), only hidden.
  const goalsKnown = !live || Array.isArray(p?.goals_live);
  // the live report is written at the final whistle: a known empty list is a match with no goal, so it takes the
  // ended-match text
  const goalsStatus = live ? (goals.length || !goalsKnown ? '' : none('no_goals')) : against.length ? '' : goals.length ? none('no_goals_against') : none('no_goals');
  // a match with no goal at all: how many saves it took, beside the one empty text
  const savesLine = !live && !goals.length && p?.clean_sheet?.saves ? T('clean_sheet') : '';

  const meta = p?.meta || {};
  const result = p?.result && typeof p.result === 'object' ? p.result : null;
  const abandoned = !!result?.abandoned;
  // The app's list holds no cancelled match before its replay is read: no line then that says it opens there
  const reportSet = !(live && abandoned) && (reportOption.keys.length > 0 || reportOption.pad !== '');
  const ownBlue = result?.owner_team === 0;
  // The game label ("Ranked 3v3")
  const metaLine = [gameLabel({playlist_id: typeof meta.playlist_id === 'number' ? meta.playlist_id : null, playlist: str(meta.playlist), mode: str(meta.mode)}), str(meta.map), str(meta.length)].filter(Boolean);
  // the team the owner played is in the score's colours; the line does not say it again
  // The match's fact line (the header already reads the result): the score place, the saves, a clean sheet on a
  // replay; the stat line on a live report.
  const head = live && p?.live_headline && typeof p.live_headline === 'object' ? p.live_headline : null;
  const factLine = dots(live ? (typeof head?.sub === 'string' ? head.sub : '') : p?.verdict?.sub);
  // The stat highlights; null (absent, an old match, a live report) draws nothing
  const highlights = live || abandoned ? null : highlightsOf(p?.highlights);
  const [session, ...sessionParts] = dots(p?.session?.line);
  // an empty list is no rows: the plain counts stand in, never a bare "This match" heading
  const liveRows = live && Array.isArray(p?.live_metrics) && p.live_metrics.length > 0 ? p.live_metrics : null;
  const lineRows =
    !liveRows && live && p?.line && typeof p.line === 'object'
      ? (
          [
            ['score', 'Score'],
            ['goals', 'Goals'],
            ['assists', 'Assists'],
            ['saves', 'Saves'],
            ['shots', 'Shots'],
          ] as const
        ).filter(([key]) => p.line![key] != null)
      : null;
  // A stat a highlight tile already shows is skipped in the stored-stat default set
  const highlightKeys = highlightedKeys(highlights);
  const moved = live || abandoned ? null : movedOf((p as (SheetPayload & {moved?: unknown}) | null)?.moved);
  const reference = liveRows
    ? [...new Set(liveRows.map(row => row.ref_label).filter(Boolean))].join(' / ')
    : '';

  useEffect(() => {
    if (inert || faces) {
      return;
    }
    let alive = true;
    loadFaces(SHEET_FACES).then(() => {
      if (alive) {
        setFaces(true);
      }
    });
    return () => {
      alive = false;
    };
  }, [faces, inert]);

  // "+N more" names the goal rows outside the list's box; a click scrolls to the next of them.
  const hiddenRows = (node: HTMLElement | null): HTMLElement[] => {
    if (!node || !node.getClientRects().length) {
      return [];
    }
    const box = node.getBoundingClientRect();
    return ([...node.children] as HTMLElement[])
      .filter(row => row.matches('.g, .gr'))
      .filter(row => {
        const r = row.getBoundingClientRect();
        return !r.height || r.top < box.top - 1 || r.bottom > box.bottom + 1;
      });
  };
  const countMore = (): void => setMore(hiddenRows(text.current).length);
  const showMore = (node: HTMLElement | null): void => {
    if (!node) {
      return;
    }
    const box = node.getBoundingClientRect();
    const below = hiddenRows(node).find(row => row.getBoundingClientRect().bottom > box.bottom + 1);
    node.scrollTop = below ? below.offsetTop - node.offsetTop - (node.clientHeight - below.offsetHeight) : 0;
  };
  useEffect(() => {
    if (inert) {
      return undefined;
    }
    const node = text.current;
    if (!node) {
      return undefined;
    }
    node.addEventListener('scroll', countMore, {passive: true});
    const watch = typeof ResizeObserver === 'function' ? new ResizeObserver(countMore) : null;
    watch?.observe(node);
    return () => {
      node.removeEventListener('scroll', countMore);
      watch?.disconnect();
    };
    // the list is mounted once
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inert]);

  // After every commit: the list is four rows tall, and the page hears about the frame.
  useLayoutEffect(() => {
    if (inert) {
      return;
    }
    if (open !== wasOpen.current) {
      wasOpen.current = open;
      // The sheet opens at the top of the body, on This match; the goals follow under it
      if (open && body.current) {
        body.current.scrollTop = 0;
      }
    }
    // A long list is exactly four rows tall and scrolls past them, so no row is ever cut in half at rest.
    const node = text.current;
    if (node) {
      const first = node.classList.contains('scroll') ? ([...node.children] as HTMLElement[]).slice(0, 4) : [];
      if (first.length < 4) {
        node.style.setProperty('--list-h', '');
      } else if (first[3].offsetHeight) {
        node.style.setProperty('--list-h', `${first[3].offsetTop + first[3].offsetHeight - first[0].offsetTop}px`);
      }
    }
    countMore();
    const mark = [seq, state, open, hint, more, faces].join('|');
    if (faces && mark !== sent.current) {
      sent.current = mark;
      onCommit?.(seq, state);
    }
  });

  const noFocus = (event: MouseEvent): void => event.preventDefault(); // a click keeps the focus where it was

  // One goal's facts: a live goal its speed and assist; a replay goal none.
  const facts = (goal: Goal): ReactNode => {
    if (!goal.live) {
      return null;
    }
    const speed = goal.speed_kmh == null ? null : withUnit(num(goal.speed_kmh, 0), 'km/h');
    const partsList = [speed, goal.assister ? `assist ${goal.assister}` : null].filter((part): part is string => !!part);
    return <Parts list={partsList} assist={goal.assister ? partsList.length - 1 : undefined} />;
  };
  const clock = (goal: Goal): string => str(goal.clock).replace(/ left$/, '');

  // A goal's text: the clock with its team mark, whose goal it is (once the list holds both teams), the scorer, the facts.
  const goalText = (goal: Goal): ReactElement => {
    const kind = goal.kind === 'for' ? 'for' : 'against';
    const line = facts(goal);
    return (
      <>
        <div className="gt">
          <span className="tm num">{tagged ? clock(goal) : str(goal.clock)}</span>
          {tagged ? <span className="tag">{T(kind === 'for' ? 'tag_for' : 'tag_against')}</span> : null}
        </div>
        <div className="gs">{str(goal.scorer)}</div>
        {line ? <div className="gf">{line}</div> : null}
      </>
    );
  };
  const rowClass = (goal: Goal): string => ['g', tagged ? `tagged ${goal.kind === 'for' ? 'for' : 'against'}` : ''].filter(Boolean).join(' ');

  const look = {'--you': ownBlue ? 'var(--team-blue)' : 'var(--team-orange)', '--them': ownBlue ? 'var(--team-orange)' : 'var(--team-blue)'};
  return (
    <div className="sh-card" style={look as CSSProperties}>
      <header className="hdr">
        {/* the score is the sheet's hero number; a result in words only ("Match abandoned") takes the highlight size */}
        <div className={abandoned || !resultData(p?.result) ? 'res words' : 'res'} id={id('sheet-result')}>
          <ResultLine payload={p} />
        </div>
        <button className="close" type="button" tabIndex={-1} onMouseDown={noFocus} onClick={() => onClose?.()}
          data-device={device} data-shows={closeOption.pad ? 'button' : 'key'}>
          <svg viewBox="0 0 16 16" aria-hidden="true">
            <path d={CLOSE} />
          </svg>
          Close
          <span className="key">{closeOption.pad || 'Esc'}</span>
        </button>
        <div className="meta">
          <span id={id('match-meta')} data-plain={plain(metaLine)}>
            <Parts list={metaLine} />
          </span>
          <MatchWhen when={str(p?.when)} ended={inert ? null : p?.meta?.ended_at_epoch} open={open} id={id('match-when')} />
        </div>
        {/* One hint, the open-in-app action; the sheet chord shows on the pill only. The keys are
            the engine's (the chords op), so a user's own keys show here; its controller button instead when the
            controller was used last */}
        <div className="acts" hidden={!reportSet}>
          <span className="hk" data-hint="report" hidden={!reportSet} data-device={device}
            data-shows={reportOption.pad ? 'button' : reportSet ? 'key' : undefined}>
            <Keys name="report" keys={reportOption.pad ? [reportOption.pad] : reportOption.keys} />
            opens the match in {APP_NAME}
          </span>
        </div>
      </header>
      <div className="sbody" id={id('sbody')} ref={body}>
        <div className="band solo" id={id('band')} hidden={!plain(factLine)}>
          <div>
            <div className="vsub" id={id('game-facts')} data-plain={plain(factLine)}>
              <Parts list={factLine} />
            </div>
          </div>
        </div>
        <div className="body">
          {/* Stats come first: This match (up to three stat highlight tiles, then the stat rows) comes
              before the goals */}
          <aside className="stats" id={id('this-game')}>
            {liveRows || lineRows ? (
              <>
                <div className="sh">
                  <span className="label">This match</span>
                  <span className="lgs">
                    {/* The meter bar's key; "This match" is the bar, the tick is the reference */}
                    <span className="lg" hidden={!reference}>
                      <i className="br" />
                      <span>This match</span>
                    </span>
                    <span className="lg" hidden={!reference}>
                      <i className="tk" />
                      <span id={id('reference-label')}>{reference}</span>
                    </span>
                  </span>
                </div>
                <div className={liveRows ? 'rows live' : 'rows'} id={id('rows')}>
                  {liveRows
                    ? liveRows.map((row, i) => {
                        const value = str(row.value ?? '–');
                        const [, amount, unit] = /^(\S+?)[\s ]*(\D*)$/.exec(value) || [null, value, ''];
                        const status = ['better', 'worse', 'par'].includes(str(row.status)) ? str(row.status) : 'par';
                        const refText = [row.ref_label, row.ref].filter(Boolean).join(' ');
                        // The side of the engine's live rule (report_fmt._status), passed on as it is
                        const liveSide: DiffSide =
                          row.status === 'better' ? 'better' : row.status === 'worse' ? 'worse' : row.status === 'par' ? 'neutral' : 'none';
                        const gapText = changeText(str(row.delta));
                        return (
                          <div
                            className="row"
                            role="group"
                            key={i}
                            aria-label={plain([`${str(row.label)} ${value}`, refText, (str(row.ref_label) ? diffWords(gapText, `the ${str(row.ref_label)}`) : '') || row.delta])}
                          >
                            <span className="val num">
                              {amount}
                              {unit ? <small className={unit.startsWith('%') ? 'pct' : undefined}>{unit}</small> : null}
                            </span>
                            <span className="lab">{str(row.label)}</span>
                            {/* The gap is the Diff part, in the engine's side colour (stat-side.css); an
                                empty gap keeps its grid cell */}
                            {gapText ? <Diff className={`gap ${status}`} text={str(row.delta)} side={liveSide} /> : <span className={`gap ${status}`} />}
                            <span className={`meter ${status}`}>
                              {row.bar == null ? null : <i style={{width: `${clamp(row.bar) * 100}%`}} />}
                              {row.tick == null ? null : <b style={{left: `${clamp(row.tick) * 100}%`}} />}
                            </span>
                            <span className="ref">{refText}</span>
                          </div>
                        );
                      })
                    : lineRows!.map(([key, label]) => {
                        // the live counts are the engine's raw numbers: the shared number form ("1,204")
                        const count = p!.line![key];
                        const shown = typeof count === 'number' ? num(count, 0) : str(count);
                        return (
                          <div className="row" key={key} aria-label={`${label} ${shown}`}>
                            <span className="val num">{shown}</span>
                            <span className="lab">{label}</span>
                            <span className="gap" />
                            <span className="meter" />
                            <span className="ref" />
                          </div>
                        );
                      })}
                </div>
              </>
            ) : (
              <>
                <HighlightTiles list={highlights} id={id('sheet-highlights')} />
                {moved ? (
                  <div
                    className="rows moved"
                    id={id('rows')}
                    data-moved-state={moved.state}
                    data-target={moved.targetKey}
                    style={targetColourStyle(moved.targetKey)}
                  >
                    <h3 className="sm-h">This match and your usual</h3>
                    {moved.state === 'thin' ? (
                      <p className="sm-thin">{moved.text}</p>
                    ) : (
                      <>
                        {moved.toward.length > 0 ? (
                          <div className="sm-list toward" data-side="toward">
                            <h4 className="sm-t toward">{moved.towardLabel}</h4>
                            {moved.toward.map((row, i) => (
                              <MovedListRow row={row} side="toward" targetLabel={moved.targetLabel} key={str(row.key) || i} />
                            ))}
                          </div>
                        ) : null}
                        {moved.away.length > 0 ? (
                          <div className="sm-list away" data-side="away">
                            <h4 className="sm-t away">{moved.awayLabel}</h4>
                            {moved.away.map((row, i) => (
                              <MovedListRow row={row} side="away" targetLabel={moved.targetLabel} key={str(row.key) || i} />
                            ))}
                          </div>
                        ) : null}
                        {moved.neutral.length > 0 ? (
                          <div className="sm-list neutral" data-side="neutral">
                            {moved.neutral.map((row, i) => (
                              <MovedListRow row={row} side="neutral" targetLabel={moved.targetLabel} key={str(row.key) || i} />
                            ))}
                          </div>
                        ) : null}
                        {moved.lines.map(line => (
                          <p className="sm-same" data-line={line.key} key={line.key}>
                            <strong className="sm-same-lead">{`${line.lead}:`}</strong>{' '}
                            {line.names.join(' \u00b7 ')}
                          </p>
                        ))}
                      </>
                    )}
                  </div>
                ) : null}
              </>
            )}
            {/* The match's stored stats through the registry: the default set, then Show all N stats */}
            {live || abandoned || inert ? null : (
              // an older report file has no `stats` key and draws nothing; a match with none stored says so
              <StatSummary stats={p?.stats} id="sheet-stats" skip={highlightKeys} emptyText={p?.stats ? 'No other stats are stored for this match yet.' : undefined} />
            )}
          </aside>
          <section className="ga active" data-layer="goals" hidden={!goalsKnown}>
            <div className="th">
              <span className="label" id={id('goals-label')}>
                Goals
              </span>
              {/* An untagged goal list keys its squares; a tagged one says For and Against on each row */}
              {goals.length > 0 && !tagged ? (
                <span className="lg gk" aria-label="Key: goal squares">
                  <i className="sq you" aria-hidden="true" />
                  <span>Your team</span>
                  <i className="sq them" aria-hidden="true" />
                  <span>Other team</span>
                </span>
              ) : null}
              <span className="th-r">
                <span className="status" id={id('goals-status')}>
                  <Parts list={[goalsStatus, savesLine].filter(Boolean)} />
                </span>
                <button
                  type="button"
                  className="more"
                  id={id('goals-more')}
                  hidden={!more}
                  onMouseDown={noFocus}
                  onClick={() => showMore(text.current)}
                >
                  {more ? `+${num(more, 0)} more` : ''}
                </button>
              </span>
            </div>
            <div className={goals.length > 4 ? 'gl scroll' : 'gl'} id={id('goals-text')} ref={text}>
              {goals.map((goal, index) => (
                <div className={rowClass(goal)} key={index}>
                  {goalText(goal)}
                </div>
              ))}
            </div>
          </section>
        </div>
      </div>
      {session || hint ? (
        <div className="foot">
          {session ? (
            <span id={id('session')} data-plain={plain([session, ...sessionParts])}>
              {session.startsWith('Session') ? (
                <>
                  <b>Session</b>
                  {session.slice(7)}
                </>
              ) : (
                session
              )}
              <Parts list={sessionParts} />
            </span>
          ) : null}
          {hint ? (
            <span className="r" id={id('open-reason')} data-hint="1">
              {hint}
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
