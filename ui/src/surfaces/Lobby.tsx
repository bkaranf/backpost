// The lobby, a small card over the game at the start of a ranked match,
// on the right under the pill's place. A head line with the game label, then one line per player, the two teams as
// two groups (the team colour marks the group only: a 3 px bar). Each line: the name on the left (one line, cut with
// an ellipsis), on the right the owner's own record with that player:
//   another player  "With 0W 1L" for a teammate, "Vs 0W 1L" for an opponent (the other side when that one has no
//                   games); "New" when the owner's history has no match with them.
//   the owner       "You", then this session's record ("Session 4W 2L"; "First game").
// States: "loading" (the history is being read: "Reading"), "ready", "failed" ("No history"); every state keeps one
// line per player, so the card does not change height. A team with no player yet says "Waiting for players".
// A foot line names one option, then "hides the lobby". The option is the lobby's controller button when the
// controller was used last ("L3 hides the lobby"), else the user's own lobby key as keycaps ("F9 hides the lobby"); an
// option that is not set gives way to the other (KeyHint.tsx hintOption). The keys as the engine names them
// (backpost/lobby.py payload, with `device`). The line is in every state, so the card keeps one height; with no key held
// and no button, no line in any state; a device change never adds or removes it. The hint is text, not a control: the
// window stays click-through and never takes the focus (backpost/debriefwin.py). Stats only, no advice words. Figtree,
// the grey tokens, 14 px floor, tabular figures. React text only.
// The hint is never cut and no keycap goes; with one option the longest line
// ("Ctrl+Alt+Shift+F24 hides the lobby") fits whole. The page hears the commit (onCommit) only once the drawn faces are
// loaded, so the host never paints a line in a stand-in face.
import {useLayoutEffect, useRef, useState, type ReactElement} from 'react';
import type {LobbyRecords} from '../bridge';
import {num} from '../format';
import {KeyHint, hintDevice, hintOption} from './KeyHint';
import './lobby.css';
import {JournalNotice, isJournalNotice} from './JournalNotice';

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
  /** The lobby chord the engine holds, one entry per key (["Ctrl", "Shift", "L"]); [] when none is held. */
  keys?: string[];
  /** The lobby's controller button as one keycap ("L3"); "" when the user set none. */
  pad?: string;
  /** The last input device ("controller" or "keyboard"); absent or any other value: keyboard. */
  device?: string;
}

const HINT_WORDS = 'hides the lobby';

/** The faces the card draws, read from the drawn nodes (the head, a row, "You", the hint line and a keycap), so they
 *  follow the CSS tokens: a commit reported before they load is drawn in a stand-in face. */
const FACE_NODES = '.lb-title, .lb-row, .lb-you, .lb-hint, .pl-key';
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
    return session && session.wins + session.losses ? ['Session', rec(session), false] : [null, 'First game', false];
  }
  if (state === 'loading') return [null, 'Reading', true];
  if (state === 'failed') return [null, 'No history', true];
  if (!p.met) return [null, 'New', true];
  const first: [string, LobbySide] = mate ? ['With', p.met.with] : ['Vs', p.met.against];
  const other: [string, LobbySide] = mate ? ['Vs', p.met.against] : ['With', p.met.with];
  const [key, side] = first[1].games > 0 ? first : other;
  return side.games > 0 ? [key, rec(side), false] : [null, 'New', true];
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

  if (isJournalNotice(data)) return <JournalNotice notice={data.journal} inert={inert} />;
  return (
    <div className="lb" data-state={state} ref={card}>
      <div className="lb-title">{data?.label || 'Ranked'}</div>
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
