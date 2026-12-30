// Target rank line ("Target rank: Grand Champion  Change target") and inline 8 whole-rank picker row that opens
// directly under the line (pushing content below down, never covering the table). Shared by Session, Progress and Home.
import {useRef, useState, type CSSProperties, type KeyboardEvent, type ReactElement} from 'react';
import './target-rank.css';

export interface TargetRankOption {
  key: string;
  label: string;
}

export const TARGET_RANKS: readonly TargetRankOption[] = [
  {key: 'bronze', label: 'Bronze'},
  {key: 'silver', label: 'Silver'},
  {key: 'gold', label: 'Gold'},
  {key: 'platinum', label: 'Platinum'},
  {key: 'diamond', label: 'Diamond'},
  {key: 'champion', label: 'Champion'},
  {key: 'grand-champion', label: 'Grand Champion'},
  {key: 'ssl', label: 'SSL'},
];

const LABEL_BY_KEY: Record<string, string> = Object.fromEntries(TARGET_RANKS.map(r => [r.key, r.label]));

export function targetRankKey(raw: unknown): string {
  return typeof raw === 'string' && raw in LABEL_BY_KEY ? raw : 'ssl';
}

export function targetRankLabel(rawKey: unknown, rawLabel?: unknown): string {
  const key = targetRankKey(rawKey);
  if (typeof rawLabel === 'string' && rawLabel.trim()) {
    return rawLabel.trim();
  }
  return LABEL_BY_KEY[key] ?? 'SSL';
}

export function targetColourStyle(rawKey: unknown): CSSProperties {
  const key = targetRankKey(rawKey);
  return {'--target-colour': `var(--rank-${key})`} as CSSProperties;
}

export interface TargetRankBarProps {
  targetKey?: string | null;
  targetLabel?: string | null;
  onPick(rank: string, drawn: string): void;
  idPrefix: string;
  className?: string;
  error?: string | null;
}

export function TargetRankBar({
  targetKey,
  targetLabel,
  onPick,
  idPrefix,
  className,
  error,
}: TargetRankBarProps): ReactElement {
  const [open, setOpen] = useState(false);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const key = targetRankKey(targetKey);
  const label = targetRankLabel(key, targetLabel);

  const closeAndFocus = (): void => {
    setOpen(false);
    toggleRef.current?.focus();
  };

  const pick = (rankKey: string): void => {
    closeAndFocus();
    onPick(rankKey, key);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLDivElement>): void => {
    if (event.key === 'Escape') {
      event.preventDefault();
      closeAndFocus();
      return;
    }
    const idx = TARGET_RANKS.findIndex(r => r.key === (document.activeElement as HTMLElement | null)?.dataset?.targetRank);
    if (idx < 0) return;
    const next = {ArrowRight: idx + 1, ArrowLeft: idx - 1, Home: 0, End: TARGET_RANKS.length - 1}[event.key];
    if (next === undefined) return;
    event.preventDefault();
    const target = TARGET_RANKS[(next + TARGET_RANKS.length) % TARGET_RANKS.length]!;
    event.currentTarget.querySelector<HTMLButtonElement>(`[data-target-rank="${target.key}"]`)?.focus();
  };

  return (
    <div className={className ? `tr-wrap ${className}` : 'tr-wrap'} id={idPrefix}>
      <p className="tr-line">
        <span>Target rank: </span>
        <strong className="tr-rank" style={{color: `var(--rank-${key})`}}>
          {label}
        </strong>
        <button
          ref={toggleRef}
          type="button"
          className="tr-toggle backpost-plain"
          id={`${idPrefix}-toggle`}
          aria-expanded={open}
          aria-controls={`${idPrefix}-row`}
          onClick={() => setOpen(v => !v)}
        >
          Change target
        </button>
      </p>
      {error ? (
        <p className="tr-err" id={`${idPrefix}-err`} role="alert">
          {error}
        </p>
      ) : null}
      {open ? (
        <div
          className="tr-row"
          id={`${idPrefix}-row`}
          role="radiogroup"
          aria-label="Target rank"
          onKeyDown={onKeyDown}
        >
          {TARGET_RANKS.map(opt => {
            const on = opt.key === key;
            return (
              <button
                key={opt.key}
                type="button"
                role="radio"
                aria-checked={on}
                data-target-rank={opt.key}
                className={on ? 'tr-opt tr-on backpost-plain' : 'tr-opt backpost-plain'}
                style={{color: `var(--rank-${opt.key})`}}
                onClick={() => pick(opt.key)}
              >
                {on ? <i className="tr-dot" aria-hidden="true" /> : null}
                <span>{opt.label}</span>
              </button>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}
