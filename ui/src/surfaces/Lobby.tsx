// The lobby, a small card over the game at the start of a ranked match,
// on the right under the pill's place. A head line with the game label and, when known, the playlist's session
// MMR total ("Session +27 MMR" / "Session ±0 MMR"), then one line per player, the two teams as
// two groups (the team colour marks the group only: a 3 px bar). Each line: the name on the left (one line, cut with
// an ellipsis), on the right the owner's own record with that player:
//   another player  "With 0W 1L" for a teammate, "Vs 0W 1L" for an opponent (the other side when that one has no
//                   matches); "Not met" when the owner's history has no match with them.
//   the owner       "You", then this session's record ("Session 4W 2L"; "First match").
// States: "loading" (the history is being read: "Reading"), "ready", "failed" (the read failed: "Not read", on the
// owner's line too, as the session's record comes from the same read); every state keeps one line per player, so the
// card does not change height. A team with no player yet says "Waiting for players".
// The hint follows the last input device. An unset option falls back to the other one (KeyHint.tsx hintOption).
// The engine supplies the keycap names and device. Only a missing binding on both devices removes the line,
// so a change of device or loading state cannot change the card height.
// The hint is text, not a control: the
// window stays click-through and never takes the focus (backpost/debriefwin.py). Stats only, no advice words. Figtree,
// the grey tokens, 14 px floor, tabular figures. React text only.
// Wait for the drawn faces before reporting onCommit: a fallback font can overflow the one-line hint.
import {useLayoutEffect, useRef, useState, type ReactElement} from 'react';
import type {LobbyRecords} from '../bridge';
import {num, signed} from '../format';
import {KeyHint, hintDevice, hintOption} from './KeyHint';
import './lobby.css';
import {JournalNotice, isJournalNotice} from './JournalNotice';
import {RedNotice, isRedNotice} from './RedNotice';

export interface LobbySide {
  games: number;
  wins: number;
  losses: number;
}

export interface LobbyMet {
  with: LobbySide;
  against: LobbySide;
  /** When the owner last met the player, in words ("Today", "3 days ago"). Not drawn on the small card. */
  last: string;
}

export interface LobbyPlayer {
  name: string;
  owner: boolean;
  /** Absent while loading; null for a first meeting. */
  met?: LobbyMet | null;
}

export interface LobbyData {
  label?: string;
  mode?: string | null;
  owner_team?: number | null;
  state?: 'loading' | 'ready' | 'failed';
  /** With and Vs scope: "all_time" (default), "session" or "hidden" (omits .lb-v on non-owner rows). */
  records?: LobbyRecords;
  teams?: {team: number; players: LobbyPlayer[]}[];
  session?: {wins: number; losses: number} | null;
  /** Ranked MMR total for this playlist in the current Rocket League run (0 shows "±0 MMR"); null or absent omits it. */
  session_mmr?: number | null;
  /** The lobby chord the engine holds, one entry per key (["Ctrl", "Shift", "L"]); [] when none is held. */
  keys?: string[];
  /** The lobby's controller button as one keycap ("L3"); "" when the user set none. */
  pad?: string;
  /** The last input device ("controller" or "keyboard"); absent or any other value: keyboard. */
  device?: string;
}

const HINT_WORDS = 'hides the pregame overlay';

/** The faces the card draws, read from the drawn nodes (the head, a row, "You", the hint line and a keycap), so they
 *  follow the CSS tokens: a commit reported before they load is drawn in a stand-in face. */
const FACE_NODES = '.lb-title, .lb-mmr, .lb-row, .lb-you, .lb-hint, .pl-key';
function facesOf(card: HTMLElement): string[] {
  const faces = [...card.querySelectorAll(FACE_NODES)].map(node => {
    const cs = getComputedStyle(node);
    return `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
  });
  return [...new Set(faces)];
}

export interface LobbyProps {
  data: LobbyData | null;
  seq: number;
  onCommit?(seq: number): void;
  /** True when drawn as an inert preview (Settings): skips font-load commit work and tooltips. */
  inert?: boolean;
}

function rec(side: {wins: number; losses: number}): string {
  return `${num(side.wins, 0)}W ${num(side.losses, 0)}L`;
}

/** The right column of one line: [muted key or null, value, muted value]. */
function value(p: LobbyPlayer, mate: boolean, state: string, session: LobbyData['session']): [string | null, string, boolean] {
  if (p.owner) {
    if (session && session.wins + session.losses) return ['Session', rec(session), false];
    return state === 'failed' ? [null, 'Not read', true] : [null, 'First match', false];
  }
  if (state === 'loading') return [null, 'Reading', true];
  if (state === 'failed') return [null, 'Not read', true];
  if (!p.met) return [null, 'Not met', true];
  const first: [string, LobbySide] = mate ? ['With', p.met.with] : ['Vs', p.met.against];
  const other: [string, LobbySide] = mate ? ['Vs', p.met.against] : ['With', p.met.with];
  const [key, side] = first[1].games > 0 ? first : other;
  return side.games > 0 ? [key, rec(side), false] : [null, 'Not met', true];
}

function Row({
  p, mate, state, session, hidden, inert,
}: {p: LobbyPlayer; mate: boolean; state: string; session: LobbyData['session']; hidden: boolean; inert?: boolean}): ReactElement {
  const hideRecord = hidden && !p.owner;
  const [key, text, muted] = hideRecord ? [null, '', false] : value(p, mate, state, session);
  const met = p.owner ? 'owner' : hideRecord ? 'hidden' : state !== 'ready' ? state : p.met ? 'met' : 'first';
  return (
    <li className="lb-row" data-met={met}>
      <span className="lb-nm" title={inert ? undefined : p.name}>{p.name || 'Player'}</span>
      {p.owner ? <span className="lb-you">You</span> : null}
      {hideRecord ? null : (
        <span className={muted ? 'lb-v lb-mu' : 'lb-v'}>
          {key ? <><span className="lb-k">{key}</span> </> : null}
          {text}
        </span>
      )}
    </li>
  );
}

export function Lobby({data, seq, onCommit, inert}: LobbyProps): ReactElement {
  const state = data?.state ?? 'loading';
  const hidden = data?.records === 'hidden';
  const teams = [0, 1].map(team => data?.teams?.find(t => t.team === team)?.players ?? []);
  const keys = Array.isArray(data?.keys) ? data.keys.filter((key): key is string => typeof key === 'string' && key !== '') : [];
  const pad = typeof data?.pad === 'string' ? data.pad : '';
  const device = hintDevice(data?.device);
  const option = hintOption(device, keys, pad);
  // A face load that ends draws again (the count only starts a new commit)
  const [, setLoads] = useState(0);
  const tried = useRef(new Set<string>());  // Faces whose load ended (a face that fails to load is tried once)
  const card = useRef<HTMLDivElement>(null);

  // After every commit: the drawn faces load first; then the card is reported
  useLayoutEffect(() => {
    if (inert) return;
    const faces = (card.current ? facesOf(card.current) : [])
      .filter(face => !tried.current.has(face) && !document.fonts.check(face));
    if (faces.length) {
      let live = true;
      Promise.all(faces.map(face => document.fonts.load(face)))
        .catch(() => undefined)
        .then(() => {
          faces.forEach(face => tried.current.add(face));
          if (live) {
            setLoads(n => n + 1);
          }
        });
      return () => {
        live = false;
      };
    }
    onCommit?.(seq);
  });

  if (isRedNotice(data)) return <RedNotice notice={data.red} inert={inert} />;
  if (isJournalNotice(data)) return <JournalNotice notice={data.journal} inert={inert} />;
  const sessionMmr = typeof data?.session_mmr === 'number' && Number.isFinite(data.session_mmr)
    ? Math.round(data.session_mmr)
    : null;
  const mmrTone = sessionMmr == null ? '' : sessionMmr > 0 ? 'lb-mmr-up' : sessionMmr < 0 ? 'lb-mmr-down' : 'lb-mmr-zero';
  return (
    <div className="lb" data-state={state} ref={card}>
      <div className="lb-head">
        <div className="lb-title">{data?.label || 'Ranked'}</div>
        {sessionMmr != null ? (
          <span className="lb-mmr">
            <span className="lb-k">Session</span>{' '}
            <span className={mmrTone}>{`${signed(sessionMmr, 0, {zero: '±'})} MMR`}</span>
          </span>
        ) : null}
      </div>
      {teams.map((players, team) => (
        <ul key={team} className={`lb-team lb-t${team}`} data-team={team}>
          {players.length ? (
            players.map((p, n) => (
              <Row key={`${p.name}-${n}`} p={p} mate={data?.owner_team === team} state={state} session={data?.session ?? null} hidden={hidden} inert={inert} />
            ))
          ) : (
            <li className="lb-row lb-empty">Waiting for players</li>
          )}
        </ul>
      ))}
      {keys.length || pad ? (
        <div className="lb-hint" data-device={device} data-shows={option.pad ? 'button' : 'key'}>
          <KeyHint keys={keys} pad={pad} device={device} hint={HINT_WORDS} />
        </div>
      ) : null}
    </div>
  );
}
