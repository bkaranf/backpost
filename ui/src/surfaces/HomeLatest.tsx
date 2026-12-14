// Home's last game, the parts the shell draws under the match card (moved out of shell/Shell.tsx with no
// change but the Neutral tokens): a live-only last game's details (#latest-live).
// It sits inside #latest-card, in the shell's surface host [data-ui-surface="shell"], so the Neutral theme's tokens
// reach it (home-latest.css).
import type {ReactElement} from 'react';
import {VisualKey} from '../parts/VisualKey';
import {changeText} from './change';
import './home-latest.css';

export interface LiveCard {
  stats: {label: string; value: string; parts: string[]; bar: number | null; tick: number | null}[];
  line: string;
  sub: string[];
  // null: the goals are not known (matches.live_fields goals_live null)
  goals: {kind: 'for' | 'against'; side: string; clock: string; scorer: string; facts: string}[] | null;
}

export interface LiveText {
  tag_for: string;
  tag_against: string;
  no_goals: string;
}

const pct = (f: unknown): string => `${(Math.max(0, Math.min(1, Number(f) || 0)) * 100).toFixed(1)}%`;

/** A live-only last game: stats, meters and the goals. A match with no live report (the in-game overlay off) has no
 * stat, no headline and goals not known (matches.live_fields goals_live null): no card at all, so no "no goals"
 * line under a scored match. Goals not known beside a stat or a headline (Backpost joined after the goals) draw no
 * goals part. The empty-goals line shows only for known goals with none in them (a 0-0 ended early). */
export function LiveDetail({c, text}: {c: LiveCard; text: LiveText}): ReactElement | null {
  if (!c.stats.length && !c.line && !c.sub.length && !c.goals?.length) return null;
  return (
    <div id="latest-live">
      <div className="s-detail">
        {c.line || c.sub.length ? (
          <div className="s-live-head">
            {c.line ? <b>{c.line}</b> : null}
            {c.sub.length ? <small className="num"><span className="parts">{c.sub.map((p, i) => <span key={i}>{p}</span>)}</span></small> : null}
          </div>
        ) : null}
        {c.stats.length ? (
          <>
            <VisualKey id="latest-live-key" label="Key: live stats" items={[
              {mark: 'meter', tone: 'muted', name: 'bar', text: 'This match'},
              {mark: 'tick', name: 'ref', text: 'The reference'},
            ]} />
            <ul className="s-stats">
              {c.stats.map((m, i) => (
                <li key={i}>
                  <span className="hint">{m.label}</span>
                  <b className="num">{m.value}</b>
                  <small><span className="parts">{m.parts.map((p, j) => <span key={j}>{changeText(p)}</span>)}</span></small>
                  {m.bar == null && m.tick == null ? null : (
                    <span className="meter" aria-hidden="true">
                      <b style={{width: pct(m.bar)}} />
                      {m.tick != null ? <i style={{left: pct(m.tick)}} /> : null}
                    </span>
                  )}
                </li>
              ))}
            </ul>
          </>
        ) : null}
        {c.goals?.length ? (
          <ul className="s-live-goals">
            {c.goals.map((g, i) => (
              <li className={g.kind} key={i}>
                <span className="num">{g.clock}</span>
                <span className={g.side ? `tag ${g.side}` : 'tag'}>{g.kind === 'for' ? text.tag_for : text.tag_against}</span>
                <b>{g.scorer}</b>
                {g.facts ? <small>{g.facts}</small> : null}
              </li>
            ))}
          </ul>
        ) : c.goals ? (
          <p className="hint">{text.no_goals}</p>
        ) : null}
      </div>
    </div>
  );
}
