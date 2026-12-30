// The Restore a backup page: lists every backup copy beside the current database counts, asks for confirmation with
// the exact difference before restoring, keeps current data as its own copy, and offers Undo on Done. The page opens on
// Done again until the next restore or the end of the app; there Choose a copy, or Escape, shows the copies. A copy that
// is not in the backup folder names its folder; "Look in a folder…" adds the copies of a folder the player picks.
// Rendered inside #page-settings when open (Settings.tsx), so the Settings gear stays lit and no extra main > .page
// frame is added. The controller owns every bridge call; this component reads props only.
// Each step takes the pressed button out, so the page moves the keyboard focus to what the step shows (partsFor).
import {useEffect, useLayoutEffect, useRef, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {RestoreBackupReply, RestoreCopy, RestoreCounts, RestoreKind, RestoreListReply} from '../bridge';
import {focusFirst, focusLost} from '../focusKeep';
import {Spinner} from '../parts/Spinner';
import {ToneIcon} from './Home';
import {APP_NAME} from '../shell/words';

export interface BackupRestoreState {
  open: boolean;
  loading: boolean;
  failed: boolean;
  data: RestoreListReply | null;
  picked: RestoreCopy | null;
  busy: boolean;
  busyKind: RestoreKind | null;
  error: string | null;
  done: RestoreBackupReply | null;
  /** The folder window of "Look in a folder…" is open, or the copies there are read. */
  looking?: boolean;
  lookError?: string | null;
}

export interface RestoreProps {
  state: BackupRestoreState;
  onBack(): void;
  onRetry(): void;
  onPick(copy: RestoreCopy): void;
  onCancelPick(): void;
  onConfirm(): void;
  onUndo(): void;
  onLookIn(): void;
}

const matchWord = (n: number): string => (n === 1 ? '1 match' : `${n} matches`);
const journalWord = (n: number): string => (n === 1 ? '1 Journal entry' : `${n} Journal entries`);

export function formatCounts(counts: RestoreCounts): string {
  return `${matchWord(counts.matches)}, ${journalWord(counts.journal)}`;
}

function diffPart(delta: number, singular: string, plural: string): string {
  const abs = Math.abs(delta);
  const word = abs === 1 ? singular : plural;
  return `${abs} ${delta < 0 ? 'fewer' : 'more'} ${word}`;
}

export function diffSentence(copy: RestoreCopy, current: RestoreListReply['current'] | null | undefined): string {
  if (copy.matches === null || copy.journal === null) {
    return "This copy couldn't be read.";
  }
  if (!current || !current.readable || current.matches === null || current.journal === null) {
    return `It holds ${formatCounts({matches: copy.matches, journal: copy.journal})}.`;
  }
  const dm = copy.matches - current.matches;
  const dj = copy.journal - current.journal;
  if (dm === 0 && dj === 0) {
    return 'It holds the same number of matches and Journal entries as now.';
  }
  if (dm === 0) {
    return `It holds the same number of matches and ${diffPart(dj, 'Journal entry', 'Journal entries')} than now.`;
  }
  if (dj === 0) {
    return `It holds ${diffPart(dm, 'match', 'matches')} and the same number of Journal entries as now.`;
  }
  return `It holds ${diffPart(dm, 'match', 'matches')} and ${diffPart(dj, 'Journal entry', 'Journal entries')} than now.`;
}

/** What the page shows: the wait for the copies, their failed load, the copies, one copy's question or one result. */
type Step = 'loading' | 'failed' | 'list' | RestoreCopy | RestoreBackupReply;

/** The parts that can take the focus when `step` follows `from`; the first drawn one does. */
function partsFor(step: Step, from: Step | null): readonly string[] {
  if (from !== null && typeof step === 'object') return ['#restore-result', '#restore-question'];
  if (step === 'failed') return ['#restore-retry'];
  const row = typeof from === 'object' && from !== null && 'id' in from
    ? `[data-copy="${from.id}"][data-kind="${from.kind}"] button` : '';
  return [row, '#restore-title'];
}

/** Focuses the first drawn one of `parts`. Only the keyboard brings it into view: a page that scrolls under a resting
 * mouse opens the preview of the setting that comes under it, over the row with the focus. */
function focusPart(parts: readonly string[]): void {
  focusFirst(document, parts);
  const at = document.activeElement;
  if (at?.matches(':focus-visible')) (at.closest('.st-row') ?? at).scrollIntoView({block: 'nearest'});
}

/** The last row of the list, also of an empty one: the copies of a folder that the player picks, with what was found. */
function LookRow({looked, looking, error, off, onLookIn}: {
  looked: RestoreListReply['looked_in']; looking: boolean; error: string | null; off: boolean; onLookIn(): void;
}): ReactElement {
  return (
    <div className="st-row" id="restore-look-row">
      <div className="st-text">
        <span className="st-name">Copies in another folder</span>
        <span className="st-hint" id="restore-look-hint">Lists the copies there. Your backup folder stays the same.</span>
        {looked ? (
          <span className="st-hint" id="restore-looked" role="status">
            {looked.copies === 0 ? 'No copies' : looked.copies === 1 ? '1 copy' : `${looked.copies} copies`} in {looked.folder}
          </span>
        ) : null}
      </div>
      <div className="st-ctl">
        <Button
          id="restore-look"
          variant="secondary"
          label="Look in a folder…"
          aria-describedby="restore-look-hint"
          icon={looking ? <Spinner /> : undefined}
          aria-disabled={looking || undefined}
          aria-busy={looking}
          isDisabled={off}
          onClick={() => { if (!looking) onLookIn(); }}
        />
      </div>
      {error ? <ErrorNote id="restore-look-error" text={error} /> : null}
    </div>
  );
}

function ErrorNote({id = 'restore-error', text}: {id?: string; text: string}): ReactElement {
  return (
    <p id={id} className="st-err hm-problem" data-tone="problem" role="alert">
      <ToneIcon tone="problem" />
      <span>{text}</span>
    </p>
  );
}

export function Restore({
  state,
  onBack,
  onRetry,
  onPick,
  onCancelPick,
  onConfirm,
  onUndo,
  onLookIn,
}: RestoreProps): ReactElement {
  useEffect(() => {
    const onKey = (event: KeyboardEvent): void => {
      if (event.key !== 'Escape' || state.busy) return;
      event.preventDefault();
      if (state.picked) onCancelPick();
      else onBack();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [state.busy, state.picked, onCancelPick, onBack]);

  const {loading, failed, data, picked, busy, busyKind, error, done} = state;

  const step: Step = done?.ok ? done : picked ?? (data ? 'list' : failed ? 'failed' : 'loading');
  const page = useRef<HTMLDivElement>(null);
  const was = useRef<Step | null>(null);
  useLayoutEffect(() => {
    const from = was.current;
    was.current = step;
    const at = document.activeElement;
    // The copies come by themselves: a player who went on to Back meanwhile stays there
    const ours = from === 'loading' ? at?.id === 'restore-title' : page.current?.contains(at) === true;
    if (ours || focusLost(document)) focusPart(partsFor(step, from));
  }, [step]);

  // The page goes: a focus in it goes to the button that opened it, or to the title while the settings still load.
  // React runs the layout cleanup before it takes the page out, and the other one once the cards of Settings are in.
  const held = useRef(false);
  useLayoutEffect(() => () => { held.current = page.current?.contains(document.activeElement) === true; }, []);
  useEffect(() => () => {
    if (held.current && focusLost(document)) focusPart(['#backup-restore-open', '#page-settings h1']);
  }, []);

  return (
    <div className="st-restore" id="restore-page" ref={page} data-view={done ? 'done' : picked ? 'ask' : 'list'}>
      <div className="st-restore-head">
        <Button
          id="restore-back"
          variant="secondary"
          label={done ? 'Choose a copy' : 'Back to Settings'}
          isDisabled={busy}
          onClick={onBack}
        />
      </div>

      <Card className="st-card st-restore-card" id="restore-card" padding={5} elevation="none">
        <h1 className="st-h1" id="restore-title" tabIndex={-1}>Restore a backup</h1>

        {done && done.ok ? (
          <div className="st-rows">
            <div className="st-row" id="restore-done-row">
              <div className="st-text" id="restore-result" role="group" tabIndex={-1}
                aria-labelledby="restore-done-title" aria-describedby="restore-done-hint">
                <span className="st-name" id="restore-done-title">Restored: {done.restored_time || done.restored_id}</span>
                <span className="st-hint" id="restore-done-hint">
                  {done.restored ? `${formatCounts(done.restored)}. ` : ''}
                  {done.can_undo && done.previous
                    ? `Your data from before is kept: ${formatCounts(done.previous)}.`
                    : 'Your previous files are kept as a copy.'}
                </span>
              </div>
              {done.can_undo ? (
                <div className="st-ctl">
                  <Button
                    id="restore-undo"
                    variant="secondary"
                    label={busy && busyKind === 'safety' ? 'Undoing…' : 'Undo'}
                    icon={busy && busyKind === 'safety' ? <Spinner /> : undefined}
                    aria-disabled={busy || undefined}
                    aria-busy={busy}
                    onClick={() => { if (!busy) onUndo(); }}
                  />
                </div>
              ) : null}
              {error ? <ErrorNote text={error} /> : null}
            </div>
          </div>
        ) : picked ? (
          <div className="st-restore-ask" id="restore-ask">
            <div className="st-text" id="restore-question" role="group" tabIndex={-1}
              aria-labelledby="restore-ask-title" aria-describedby="restore-ask-diff restore-ask-keep">
              <span className="st-name" id="restore-ask-title">Restore the copy from {picked.time}?</span>
              <span className="st-hint" id="restore-ask-diff">{diffSentence(picked, data?.current)}</span>
              <span className="st-hint" id="restore-ask-keep">
                {APP_NAME} keeps your current data as its own copy.{data?.current.damaged ? '' : ' You can undo this.'}
              </span>
            </div>
            {error ? <ErrorNote text={error} /> : null}
            <div className="st-restore-actions">
              <Button id="restore-cancel" variant="secondary" label="Cancel" isDisabled={busy} onClick={onCancelPick} />
              <Button
                id="restore-confirm"
                variant="primary"
                label={busy ? 'Restoring…' : 'Restore this copy'}
                icon={busy ? <Spinner /> : undefined}
                aria-disabled={busy || undefined}
                aria-busy={busy}
                onClick={() => { if (!busy) onConfirm(); }}
              />
            </div>
          </div>
        ) : loading && !data ? (
          <div id="restore-loading" className="st-restore-wait" role="status" aria-busy="true">
            <Spinner />
            <span className="st-lead">Reading your backup copies…</span>
          </div>
        ) : failed && !data ? (
          <div id="restore-failed" className="st-restore-state">
            <p className="st-lead">Your backup copies didn't load.</p>
            <Button id="restore-retry" variant="primary" label="Try again" onClick={onRetry} />
          </div>
        ) : data ? (
          <>
            <p className="st-lead" id="restore-lead">
              A restore brings back your matches, reports and Journal. Your replays and settings stay as they are.
            </p>
            <div className="st-rows">
              <div className="st-row" id="restore-current">
                <div className="st-text">
                  <span className="st-name">Your data now</span>
                  <span className="st-hint" id="restore-current-counts">
                    {data.current.readable && data.current.matches !== null && data.current.journal !== null
                      ? formatCounts({matches: data.current.matches, journal: data.current.journal})
                      : data.current.damaged
                        ? 'Your current database cannot be read.'
                        : '0 matches, 0 Journal entries'}
                  </span>
                </div>
              </div>
              {data.copies.length > 0 ? (
                data.copies.map(copy => (
                  <div className="st-row" key={`${copy.kind}-${copy.id}`} data-copy={copy.id} data-kind={copy.kind}>
                    <div className="st-text">
                      <span className="st-name">{copy.time}</span>
                      <span className="st-hint">
                        {copy.readable && copy.matches !== null && copy.journal !== null
                          ? `${formatCounts({matches: copy.matches, journal: copy.journal})}, ${copy.size}`
                          : 'Database check failed. This copy cannot be restored.'}
                      </span>
                      {copy.folder ? <span className="st-hint" data-folder="">In {copy.folder}</span> : null}
                      {copy.other ? <span className="st-hint" data-other="">From another PC or data folder</span> : null}
                    </div>
                    <div className="st-ctl">
                      <Button
                        variant="secondary"
                        label="Restore"
                        aria-label={`Restore the copy from ${copy.time}${copy.other ? ', from another PC or data folder' : ''}`}
                        isDisabled={!copy.readable || busy}
                        onClick={() => onPick(copy)}
                      />
                    </div>
                  </div>
                ))
              ) : (
                <div className="st-row" id="restore-empty">
                  <div className="st-text">
                    <span className="st-name">No copies yet</span>
                    <span className="st-hint">Turn on Back up every night or check your backup folder.</span>
                  </div>
                </div>
              )}
              <LookRow looked={data.looked_in} looking={state.looking === true} error={state.lookError ?? null} off={busy}
                onLookIn={onLookIn} />
            </div>
          </>
        ) : null}
      </Card>
    </div>
  );
}
