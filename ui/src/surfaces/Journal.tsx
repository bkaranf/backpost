// The session's journal entry card on the Journal page. Mood (five drawn faces), hours of sleep last night (minus, the
// value, plus, Clear: one control that fills its box), and substances (one field that shows the picks as text and opens
// one list: the fixed, exclusive "None" and the user's names). Each pick is saved at once; a second press removes it.
// The title says which entry it is: the next session's (no Rocket League session open, the entry's day is "next") or
// this session's. While this session's entry is not complete and reminders are on, the head state is yellow with a warn
// mark and the warning box shows above the fields; the next session's entry never warns. Stats only: no word judges a
// mood, a substance or a night.
import {useEffect, useRef, useState, type KeyboardEvent, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import type {JournalEntry, JournalField, JournalName} from '../bridge';
import {focusMoved} from '../focusKeep';
import {useDelayedBusy} from '../loading';
import {ToneIcon} from './Home';
import {APP_NAME} from '../shell/words';
import {
  MOODS, NAMES_MAX, NEXT_DAY, NONE, NONE_LABEL, chipPicked, moodPick, nameProblem, sleepSpoken, sleepStep, sleepText,
  substancesPick, substancesText,
} from './journalLogic';
import './journal.css';

export interface JournalCardProps {
  /** "loading" until the first Api.journal_today reply; "failed" when it failed and there is nothing to show. */
  status: 'loading' | 'failed' | 'ready';
  entry: JournalEntry | null;
  /** The user's list (removed names are not in it). */
  names: JournalName[];
  /** The mood words, low to high (the engine's; the fixed list when the reply has none). */
  moods?: string[];
  /** The last recorded night before today: the stepper's first press. */
  lastSleep: number | null;
  /** The last save failed: the pick went back to what the database holds; the line leaves on the next good save. */
  saveFault: boolean;
  /** The refusal of the last Add, rename or Remove in the user's words, else null. */
  nameNote: string | null;
  /** Whether journal reminders are on (default true). */
  reminders?: boolean;
  onSave(field: JournalField, value: number | (string | number)[] | null): void;
  onAddName(name: string): void;
  onRenameName(id: number, name: string): void;
  onRemoveName(id: number): void;
  onRetry?(): void;
  /** The footer's link to the past entries (JournalPast.tsx), on the Journal page. */
  pastOpen?: boolean;
  onPast?(): void;
}

const INCOMPLETE_WARN =
  "Journal entry not complete. This session's matches stay out of the Journal stats until it is.";

// The five faces: one line weight, `currentColor`, no hue of their own (a low mood is not red)
const MOUTH = [
  'M9 19.6Q14 13.8 19 19.6',
  'M9.6 18.6Q14 15.8 18.4 18.6',
  'M9.6 17.6H18.4',
  'M9.6 16.4Q14 19.8 18.4 16.4',
  'M8.6 15.4H19.4Q14 23.4 8.6 15.4Z',
];

export function Face({level}: {level: number}): ReactElement {
  return (
    <svg className="jr-face-ico" viewBox="0 0 28 28" width="28" height="28" aria-hidden="true" focusable="false">
      <circle cx="14" cy="14" r="11.6" fill="none" stroke="currentColor" strokeWidth="1.75" />
      <circle cx="10" cy="11.4" r="1.4" fill="currentColor" />
      <circle cx="18" cy="11.4" r="1.4" fill="currentColor" />
      <path d={MOUTH[level - 1]} fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round"
        strokeLinejoin="round" />
    </svg>
  );
}

/** The drawn tick before a picked row's name, so the pick does not rest on the fill alone. */
function Tick(): ReactElement {
  return (
    <svg className="jr-tick" viewBox="0 0 12 10" width="12" height="10" aria-hidden="true" focusable="false">
      <path d="M1.5 5.2l3 3L10.5 1.8" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round"
        strokeLinejoin="round" />
    </svg>
  );
}

/** The Sleep buttons' drawn mark: a 12 px line (minus), with a second one across it (plus). */
function StepMark({plus}: {plus: boolean}): ReactElement {
  return (
    <svg className="jr-step-ico" viewBox="0 0 24 24" width="24" height="24" aria-hidden="true" focusable="false">
      <path d={plus ? 'M6 12h12M12 6v12' : 'M6 12h12'} fill="none" stroke="currentColor" strokeWidth="2"
        strokeLinecap="round" />
    </svg>
  );
}

/** The entry's words: engine words when present, else "Recorded" or "<n> of 3 recorded" (e.g. reminders off). */
export function entryWords(entry: JournalEntry): string {
  if (entry.words) return entry.words;
  return entry.state === 'recorded' ? 'Recorded' : `${entry.recorded ?? 0} of 3 recorded`;
}

/** The entry counts as not complete for a warning only when reminders are on and the engine's own flag
 * (`incomplete`, false while reminders are off: journal.py entry) does not say otherwise, as Setup's row reads it.
 * The next session's entry (no session open) never warns. */
export function entryWarns(entry: JournalEntry | null, reminders: boolean): boolean {
  if (!entry || entry.state === 'recorded' || !reminders || entry.day === NEXT_DAY) return false;
  return entry.incomplete !== false;
}

/** The title and the line under it say which entry the card holds (the entry's day, never the process flag). */
function entryTitle(entry: JournalEntry | null): string {
  if (!entry) return 'Session entry';
  return entry.day === NEXT_DAY ? "Next session's entry" : "This session's entry";
}
function entryLine(entry: JournalEntry): string {
  return entry.day === NEXT_DAY
    ? 'Fill it in before you play. It goes to your next Rocket League session.'
    : 'One entry per play session. It closes when Rocket League closes.';
}

/** The next session's entry (no session open) lives until Backpost quits or the PC restarts. The
 * line shows while that entry holds an answer; a blank entry and a session's entry show none. */
const KEPT_LINE = `Kept until you quit ${APP_NAME} or restart the PC.`;
function entryKept(entry: JournalEntry): boolean {
  return entry.day === NEXT_DAY && (entry.mood !== null || entry.sleep !== null || entry.substances !== null);
}

function Head({entry, reminders}: {entry: JournalEntry | null; reminders: boolean}): ReactElement {
  const complete = entry?.state === 'recorded';
  const tone = !entry ? null : complete ? 'ok' : entryWarns(entry, reminders) ? 'warn' : 'off';
  return (
    <div className="jr-head">
      <h2 className="jr-h" tabIndex={-1}>{entryTitle(entry)}</h2>
      {entry && tone ? (
        <span id="journal-state" className={`jr-state jr-state-${tone}`} data-tone={tone} data-state={entry.state}>
          {tone === 'ok' ? <ToneIcon tone="ok" /> : tone === 'warn' ? <ToneIcon tone="warn" /> : null}
          <span className="jr-state-word">{entryWords(entry)}</span>
        </span>
      ) : null}
    </div>
  );
}

/** Loading: the sub-line's shape, then the three boxes, each with a label shape and a control shape. */
function Shapes({shown}: {shown: boolean}): ReactElement {
  return (
    <>
      {shown ? <span className="backpost-skeleton jr-sk-sub" aria-hidden="true" /> : null}
      <div id="journal-wait" className="jr-sk" data-state="loading" role="status" aria-busy="true"
        aria-label="Loading the journal">
        {shown ? [1, 2, 3].map(n => (
          <div key={n} className="jr-field" aria-hidden="true">
            <span className="backpost-skeleton jr-sk-label" />
            <span className="backpost-skeleton jr-sk-ctl" />
          </div>
        )) : null}
      </div>
    </>
  );
}

function EditList(props: {
  names: JournalName[];
  note: string | null;
  onAdd(name: string): void;
  onRename(id: number, name: string): void;
  onRemove(id: number): void;
}): ReactElement {
  const [drafts, setDrafts] = useState<Record<number, string>>({});
  const [fresh, setFresh] = useState('');
  const [local, setLocal] = useState<string | null>(null);
  const full = props.names.length >= NAMES_MAX;
  const commit = (n: JournalName): void => {
    const draft = drafts[n.id];
    if (draft === undefined) return;
    const rest = {...drafts};
    delete rest[n.id];
    if (draft.split(/\s+/).filter(Boolean).join(' ') === n.name) {
      setDrafts(rest);
      setLocal(null);
      return;
    }
    const problem = nameProblem(draft, props.names.filter(o => o.id !== n.id).map(o => o.name));
    if (problem) {
      setLocal(problem);
      return;
    }
    setDrafts(rest);
    setLocal(null);
    props.onRename(n.id, draft);
  };
  const add = (): void => {
    if (full) return;
    const problem = nameProblem(fresh, props.names.map(o => o.name));
    if (problem) {
      setLocal(problem);
      return;
    }
    setLocal(null);
    props.onAdd(fresh);
    setFresh('');
  };
  const note = local || props.note;
  return (
    <div id="journal-edit" className="jr-edit">
      <span className="jr-label">Your list</span>
      <div className="jr-edit-rows">
        {props.names.map(n => (
          <div className="jr-edit-row" key={n.id}>
            <input
              className="jr-input"
              type="text"
              aria-label={`Name of ${n.name}`}
              maxLength={60}
              autoComplete="off"
              spellCheck={false}
              value={drafts[n.id] ?? n.name}
              onChange={event => setDrafts({...drafts, [n.id]: event.target.value})}
              onBlur={() => commit(n)}
              onKeyDown={event => {
                if (event.key === 'Enter') commit(n);
              }}
            />
            <Button variant="secondary" size="sm" label="Remove" aria-label={`Remove ${n.name}`}
              onClick={() => props.onRemove(n.id)} />
          </div>
        ))}
        <div className="jr-edit-row">
          <input
            id="journal-new-name"
            className="jr-input"
            type="text"
            aria-label="New name"
            placeholder="New name"
            maxLength={60}
            autoComplete="off"
            spellCheck={false}
            disabled={full}
            value={fresh}
            onChange={event => setFresh(event.target.value)}
            onKeyDown={event => {
              if (event.key === 'Enter') add();
            }}
          />
          <Button id="journal-add" variant="secondary" size="sm" label="Add" isDisabled={full || !fresh.trim()}
            onClick={add} />
        </div>
      </div>
      {note ? (
        <p id="journal-name-msg" className="jr-name-msg" role="alert">
          {note}
        </p>
      ) : full ? (
        <p className="jr-edit-help">{`The list holds ${NAMES_MAX} names at most.`}</p>
      ) : null}
      <p className="jr-edit-help">
        A new name stays the same group. A removed one stays in the stats with its sessions.
      </p>
    </div>
  );
}

/** The Substances field. One button that fills the box and shows the picks as text; it opens one list (None,
 * a rule, the names) where each press saves at once. A pick of None closes the list; a name leaves it open. */
function SubstancesPick(props: {
  picked: (string | number)[] | null;
  names: JournalName[];
  open: boolean;
  setOpen(open: boolean): void;
  onSave(value: (string | number)[] | null): void;
}): ReactElement {
  const {picked, names, open, setOpen} = props;
  const wrap = useRef<HTMLDivElement | null>(null);
  const field = useRef<HTMLButtonElement | null>(null);
  const pop = useRef<HTMLDivElement | null>(null);
  const rows = useRef<(HTMLButtonElement | null)[]>([]);
  const [active, setActive] = useState(0);
  const focusOnOpen = useRef(false);
  const keys: (string | number)[] = [NONE, ...names.map(n => n.id)];
  const shown = names.map(n => n.id);
  const text = substancesText(picked, names);
  const unset = !Array.isArray(picked) || !picked.length;
  const firstPicked = (): number => Math.max(0, keys.findIndex(k => chipPicked(picked, k)));
  const close = (back: boolean): void => {
    setOpen(false);
    if (back) field.current?.focus();
  };
  useEffect(() => {
    if (!open) return;
    pop.current?.scrollIntoView({block: 'nearest'});
    const start = firstPicked();
    setActive(start);
    if (focusOnOpen.current) rows.current[start]?.focus();
    focusOnOpen.current = false;
    // a press outside the field and its list closes the list
    const outside = (event: PointerEvent): void => {
      if (wrap.current && !wrap.current.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener('pointerdown', outside);
    return () => document.removeEventListener('pointerdown', outside);
    // the list opens once per open; the picks changing while it is open move no focus
  }, [open]);
  const openList = (withFocus: boolean): void => {
    focusOnOpen.current = withFocus;
    setOpen(true);
  };
  const onFieldKey = (event: KeyboardEvent<HTMLButtonElement>): void => {
    if (event.key === 'ArrowDown') {
      event.preventDefault();
      if (open) rows.current[firstPicked()]?.focus();
      else openList(true);
    } else if (event.key === 'Escape' && open) {
      event.preventDefault();
      close(true);
    }
  };
  const onListKey = (event: KeyboardEvent<HTMLDivElement>): void => {
    const i = rows.current.indexOf(document.activeElement as HTMLButtonElement);
    const last = keys.length - 1;
    const next = ({ArrowDown: Math.min(last, i + 1), ArrowUp: Math.max(0, i - 1), Home: 0, End: last} as
      Record<string, number>)[event.key];
    if (event.key === 'Escape') {
      event.preventDefault();
      close(true);
      return;
    }
    if (next == null || i < 0) return;
    event.preventDefault();
    setActive(next);
    rows.current[next]?.focus();
  };
  const press = (key: string | number): void => {
    const value = substancesPick(picked, shown, key);
    props.onSave(value);
    if (key === NONE && Array.isArray(value) && value.includes(NONE)) close(true);
  };
  rows.current.length = keys.length;
  return (
    <div
      className="jr-pick"
      ref={wrap}
      onBlur={event => {
        if (open && !(wrap.current && wrap.current.contains(event.relatedTarget as Node | null))) setOpen(false);
      }}
    >
      <button
        type="button"
        id="journal-subs"
        ref={field}
        className="backpost-plain jr-pick-b"
        data-unset={unset ? 'true' : undefined}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls="journal-subs-list"
        aria-labelledby="journal-subs-label journal-subs-text journal-subs-act"
        onKeyDown={onFieldKey}
        onClick={event => {
          if (open) close(false);
          else openList(event.detail === 0);  // Enter or Space (no pointer): the focus goes into the list
        }}
      >
        <span className="jr-pick-text" id="journal-subs-text" title={text}>{text}</span>
        <span className="jr-pick-act" id="journal-subs-act">{open ? 'Done' : 'Change'}</span>
      </button>
      {open ? (
        <div className="jr-pop" id="journal-subs-list" ref={pop} role="listbox" aria-multiselectable="true"
          aria-label="Substances" onKeyDown={onListKey}>
          {keys.map((key, i) => {
            const on = chipPicked(picked, key);
            const name = key === NONE ? NONE_LABEL : names[i - 1]!.name;
            return [
              <button
                type="button"
                key={String(key)}
                ref={el => { rows.current[i] = el; }}
                role="option"
                className="backpost-plain backpost-row jr-opt"
                data-key={String(key)}
                aria-selected={on}
                tabIndex={i === active ? 0 : -1}
                onFocus={() => setActive(i)}
                onClick={() => press(key)}
              >
                <Tick />
                <span className="jr-opt-name">{name}</span>
              </button>,
              key === NONE && names.length ? <span key="rule" className="jr-pop-rule" aria-hidden="true" /> : null,
            ];
          })}
        </div>
      ) : null}
    </div>
  );
}

export function JournalCard(props: JournalCardProps): ReactElement {
  const [editing, setEditing] = useState(false);
  const [picking, setPicking] = useState(false);
  const shapes = useDelayedBusy(props.status === 'loading');
  const reminders = props.reminders !== false;
  const entry = props.entry;
  const moods = props.moods && props.moods.length === 5 ? props.moods : MOODS;
  const failed = props.status === 'failed' || (props.status === 'ready' && !entry);
  const busy = props.status === 'loading';
  const retried = useRef(false);
  const [retryTick, setRetryTick] = useState(0);
  useEffect(() => {
    if (!retried.current || busy) return;
    retried.current = false;
    if (focusMoved(document)) return;
    if (failed) document.getElementById('journal-retry')?.focus();
    else (document.querySelector<HTMLElement>('#journal-card .jr-face')
      ?? document.querySelector<HTMLElement>('#journal-card h2'))?.focus();
  }, [busy, failed, retryTick]);
  const handleRetry = (): void => {
    retried.current = true;
    setRetryTick(t => t + 1);
    props.onRetry?.();
  };
  if (props.status !== 'ready' || !entry) {
    return (
      <Card className="jr-card" id="journal-card" padding={5} elevation="none">
        <Head entry={null} reminders={reminders} />
        {failed ? (
          <div className="jr-err" role="alert">
            <p className="jr-wait" id="journal-wait" data-state="failed">
              {"The Journal didn't load."}
            </p>
            {props.onRetry ? (
              <Button id="journal-retry" variant="secondary" label="Try again" onClick={handleRetry} />
            ) : null}
          </div>
        ) : (
          <Shapes shown={shapes} />
        )}
      </Card>
    );
  }
  const sleep = entry.sleep;
  const setSleep = (value: number | null): void => props.onSave('sleep', value);
  const onSleepKey = (event: KeyboardEvent<HTMLDivElement>): void => {
    if (event.key === 'ArrowUp' || event.key === 'ArrowRight') {
      event.preventDefault();
      setSleep(sleepStep(sleep, 1, props.lastSleep));
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowLeft') {
      event.preventDefault();
      setSleep(sleepStep(sleep, -1, props.lastSleep));
    } else if ((event.key === 'Delete' || event.key === 'Backspace') && sleep !== null) {
      event.preventDefault();
      setSleep(null);
    }
  };
  const showWarn = entryWarns(entry, reminders);
  return (
    <Card className="jr-card" id="journal-card" padding={5} elevation="none">
      <Head entry={entry} reminders={reminders} />
      <p className="jr-sub">{entryLine(entry)}</p>
      {entryKept(entry) ? <p className="jr-kept">{KEPT_LINE}</p> : null}

      {showWarn ? (
        <div id="journal-warn" className="jr-warn" role="status">
          {INCOMPLETE_WARN}
        </div>
      ) : null}

      <div className="jr-fields">
        <div className="jr-field">
          <span className="jr-label">
            {entry.mood === null ? 'Mood · Not set' : 'Mood'}
          </span>
          <div className="jr-faces" role="group" aria-label="Mood">
            {moods.map((word, i) => (
              <button
                type="button"
                key={word}
                className="backpost-plain jr-face"
                data-level={i + 1}
                aria-pressed={entry.mood === i + 1}
                onClick={() => props.onSave('mood', moodPick(entry.mood, i + 1))}
              >
                <Face level={i + 1} />
                <span className="jr-face-word">{word}</span>
              </button>
            ))}
          </div>
        </div>

        <div className="jr-field">
          <span className="jr-label" id="journal-sleep-label">
            {sleep === null ? 'Sleep last night · Not set' : 'Sleep last night'}
          </span>
          <div className="jr-step">
            <button type="button" className="backpost-plain jr-step-b" aria-label="Half an hour less" disabled={sleep === 0}
              onClick={() => setSleep(sleepStep(sleep, -1, props.lastSleep))}>
              <StepMark plus={false} />
            </button>
            <div
              id="journal-sleep"
              className="jr-val"
              data-unset={sleep === null ? 'true' : undefined}
              role="spinbutton"
              tabIndex={0}
              aria-label="Hours of sleep last night"
              aria-valuemin={0}
              aria-valuemax={16}
              aria-valuenow={sleep ?? undefined}
              aria-valuetext={sleepSpoken(sleep)}
              onKeyDown={onSleepKey}
            >
              {sleepText(sleep)}
            </div>
            <button type="button" className="backpost-plain jr-step-b" aria-label="Half an hour more" disabled={sleep === 16}
              onClick={() => setSleep(sleepStep(sleep, 1, props.lastSleep))}>
              <StepMark plus />
            </button>
            {/* It keeps its place while nothing is set: a Clear that came with the first press would move the plus
                away from under the mouse */}
            <button type="button" id="journal-sleep-clear" className="backpost-plain jr-step-b jr-step-clear"
              aria-label="Clear sleep" disabled={sleep === null}
              onClick={() => { setSleep(null); document.getElementById('journal-sleep')?.focus(); }}>
              Clear
            </button>
          </div>
        </div>

        <div className="jr-field">
          <div className="jr-label">
            <span id="journal-subs-label">
              {entry.substances === null ? 'Substances · Not set' : 'Substances'}
            </span>
            <button
              type="button"
              id="journal-edit-list"
              className="jr-link backpost-plain"
              aria-expanded={editing}
              aria-controls="journal-edit"
              onClick={() => { setEditing(!editing); setPicking(false); }}
            >
              {editing ? 'Done' : 'Edit list'}
            </button>
          </div>
          <SubstancesPick picked={entry.substances} names={props.names} open={picking} setOpen={setPicking}
            onSave={value => props.onSave('substances', value)} />
        </div>
      </div>

      {editing ? (
        <EditList names={props.names} note={props.nameNote} onAdd={props.onAddName}
          onRename={props.onRenameName} onRemove={props.onRemoveName} />
      ) : null}

      {props.saveFault ? (
        <p id="journal-msg" className="jr-fault" data-tone="problem" role="alert">
          <ToneIcon tone="problem" />
          <span>{"Couldn't save the journal."}</span>
        </p>
      ) : null}

      <div className="jr-foot">
        <span>{`Stored in the ${APP_NAME} data on this PC.`}</span>
        {props.onPast ? (
          <button type="button" id="journal-past-link" className="jr-link backpost-plain" aria-expanded={!!props.pastOpen}
            aria-controls="journal-past" onClick={props.onPast}>
            {props.pastOpen ? 'Hide past entries' : 'Past entries'}
          </button>
        ) : null}
      </div>
    </Card>
  );
}
