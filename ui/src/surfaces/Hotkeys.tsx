// The in-game shortcuts card (Hotkeys.tsx) in Settings' left column, under
// Overlay. Each of the three actions is one block: its name and state, then two slots, a key or mouse button and a
// controller button. A slot shows its value in a cap and a Change (Set) button; under it Clear (to "Not set"), Reset
// (to the slot's default, only when it has one and the shown value differs) and "Was <saved value>" while it waits.
// A change waits as "Pending" (no engine call) until Apply sends every pending slot in one Api.apply_bindings call
// (controller.ts, HK). "Reset all to defaults" also waits for Apply. The engine checks a value at Apply; the card shows
// its states (Api.settings `slots`) and refusals. From 1200 px the card is half the page: the name and the state on
// one line, the two slots side by side under it; below 1200 px the three columns of the grid (hotkeys.css).
import {useEffect, useState, type ReactElement} from 'react';
import {Button} from '@astryxdesign/core/Button';
import type {BindingSlot, BindingSlotReply} from '../bridge';
import {ToneIcon, type Tone} from './Home';
import {Spinner} from '../parts/Spinner';
import {APP_NAME} from '../shell/words';
import './hotkeys.css';

export type HotkeyAction = 'toggle' | 'report' | 'lobby';
export type PadKey = 'sheet_pad' | 'report_pad' | 'lobby_pad';

/** Engine capture state for a mouse or controller button. */
export interface CaptureState {
  action: HotkeyAction;
  slot: 'mouse' | 'pad';
  state: 'waiting' | 'failed';
  text?: string;
}

/** The pending changes (controller.ts HK): by slot, a value or null (not set); `refused` the engine's reason by slot. */
export interface HotkeysEdit {
  pending: Partial<Record<BindingSlot, string | null>>;
  refused: Partial<Record<BindingSlot, string>>;
  /** Apply runs. */
  busy: boolean;
  /** The "Applied" mark of the foot (4 s after an ok Apply). */
  flash: boolean;
  /** The foot's error line ("Nothing was applied."), else null. */
  err: string | null;
  /** Counts the pending changes made: a new one ends a key recording that a mouse capture answered. */
  seq: number;
}

export interface HotkeysProps {
  /** The id prefix: "hk" on Settings. */
  prefix: string;
  /** The id of the standing line of the foot ("hotkeys-note" on Settings). */
  noteId: string;
  /** Api.settings `slots`; a missing slot reads as not set. */
  slots: Partial<Record<BindingSlot, BindingSlotReply>> | undefined;
  /** Api.settings `defaults`: each slot's default (null: not set by default). */
  defaults: Partial<Record<BindingSlot, string | null>> | undefined;
  edit: HotkeysEdit;
  /** Why a shortcut is off (in-game overlay off, or lobby off), per action; null: works. */
  offReasons: Partial<Record<HotkeyAction, string | null>>;
  capture?: CaptureState | null;
  /** A recorded chord for an action's key slot ("ctrl+alt+k"): it becomes the slot's pending value. */
  onBind(action: HotkeyAction, chord: string): void;
  /** Clear (null) or Reset (the default) of one slot: its pending value. */
  onSet(slot: BindingSlot, value: string | null): void;
  onResetAll(): void;
  onApply(): void;
  onCapture?(action: HotkeyAction, slot: 'mouse' | 'pad'): void;
  onCaptureCancel?(): void;
}

const LABELS: [HotkeyAction, string, PadKey][] = [
  ['toggle', 'Show or hide the report sheet over the game', 'sheet_pad'],
  ['report', `Open the match in ${APP_NAME}`, 'report_pad'],
  ['lobby', 'Show or hide the pregame overlay during a ranked match', 'lobby_pad'],
];
const SLOTS: BindingSlot[] = ['toggle', 'report', 'lobby', 'sheet_pad', 'report_pad', 'lobby_pad'];
const MODIFIER_KEYS: Record<string, string> = {Control: 'ctrl', Alt: 'alt', Shift: 'shift', Meta: 'win', OS: 'win'};
const HELD_NAMES: [string, string][] = [['ctrl', 'Ctrl'], ['alt', 'Alt'], ['shift', 'Shift'], ['win', 'Win']];
const KEY_NAMES: Record<string, string> = Object.fromEntries(HELD_NAMES);

const PAD_NAMES: Record<string, string> = {
  a: 'A',
  b: 'B',
  x: 'X',
  y: 'Y',
  lb: 'LB',
  rb: 'RB',
  back: 'View',
  view: 'View',
  start: 'Menu',
  menu: 'Menu',
  l3: 'Left stick',
  'left stick': 'Left stick',
  'left stick press': 'Left stick',
  r3: 'Right stick',
  'right stick': 'Right stick',
  'right stick press': 'Right stick',
  dpad_up: 'D-pad up',
  'd-pad up': 'D-pad up',
  dpad_down: 'D-pad down',
  'd-pad down': 'D-pad down',
  dpad_left: 'D-pad left',
  'd-pad left': 'D-pad left',
  dpad_right: 'D-pad right',
  'd-pad right': 'D-pad right',
};

const MOUSE_LABELS: Record<string, string> = {mouse3: 'Mouse 3', mouse4: 'Mouse 4', mouse5: 'Mouse 5'};

const isPadSlot = (slot: BindingSlot): boolean => slot.endsWith('_pad');

/** One formatter for a saved value, a pending value and the "Was" text: null is "Not set"; a controller button by its
 * name; a mouse button "Mouse 4"; a chord its keys named and joined by a space ("Ctrl Shift F8"). */
export function capText(slot: BindingSlot, value: string | null | undefined): string {
  if (value === null || value === undefined || !value.trim()) return 'Not set';
  const raw = value.trim();
  const low = raw.toLowerCase();
  if (isPadSlot(slot)) return PAD_NAMES[low] ?? raw;
  if (MOUSE_LABELS[low]) return MOUSE_LABELS[low]!;
  return low.split('+').map(k => k.trim()).filter(Boolean).map(k => KEY_NAMES[k] ?? k.toUpperCase()).join(' ');
}

/** Two values are one when they match without case and outer spaces (the engine's hotkeys.same); null is not set. */
export function sameValue(a: string | null | undefined, b: string | null | undefined): boolean {
  const norm = (v: string | null | undefined): string => (typeof v === 'string' ? v.trim().toLowerCase() : '');
  return norm(a) === norm(b);
}

/** The key of a press as the engine names it: "k", "7", "f8"; any other key by its own name ("enter", "tab"). */
function keyName(event: KeyboardEvent): string {
  const code = event.code || '';
  if (/^Key[A-Z]$/.test(code)) return code.slice(3).toLowerCase();
  if (/^Digit[0-9]$/.test(code)) return code.slice(5);
  if (/^F([1-9]|1[0-9]|2[0-4])$/.test(code)) return code.toLowerCase();
  return (event.key || code || 'key').toLowerCase().replace(/\s+/g, '') || 'space';
}

/** The modifiers held in a press, in the engine's order. */
function heldOf(event: KeyboardEvent): string[] {
  return HELD_NAMES.map(m => m[0]).filter(m =>
    m === 'ctrl' ? event.ctrlKey : m === 'alt' ? event.altKey : m === 'shift' ? event.shiftKey : event.metaKey);
}

interface View {
  saved(slot: BindingSlot): BindingSlotReply;
  has(slot: BindingSlot): boolean;
  shown(slot: BindingSlot): string | null;
}

interface SlotProps {
  view: View;
  slot: BindingSlot;
  kind: 'key' | 'pad';
  /** The id of the cap: hk-<action> or hk-<action>-pad. */
  pid: string;
  label: string;
  defaultValue: string | null;
  refused: boolean;
  recording: boolean;
  /** Recording: the held keys ("Ctrl Shift"), else empty. */
  heldText: string;
  locked: boolean;
  onRecord(): void;
  onCancel(): void;
  onSet(slot: BindingSlot, value: string | null): void;
}

function Slot(props: SlotProps): ReactElement {
  const {view, slot, kind, pid, label, defaultValue, refused, recording, heldText, locked} = props;
  const value = view.shown(slot);
  const pending = view.has(slot);
  const unset = value === null;
  const what = kind === 'pad' ? 'the controller button' : 'the key or mouse button';
  const showClear = !recording && !unset;
  const showReset = !recording && defaultValue !== null && !sameValue(value, defaultValue);
  const savedValue = view.saved(slot).value;
  return (
    <div className="hk-slot" data-slot-name={slot} data-pending={pending ? 'true' : undefined}
      data-refused={refused ? 'true' : undefined}>
      <div className="hk-slot-ctl">
        {recording ? (
          <span className="hk-key hk-rec" id={`${pid}-rec`} role="status" aria-live="polite" data-recording="true">
            {kind === 'pad' ? 'Press a button' : heldText || 'Press now'}
          </span>
        ) : (
          <span className="hk-key" id={pid} data-slot={kind} data-unset={unset ? 'true' : undefined}>
            {capText(slot, value)}
          </span>
        )}
        <span className="hk-btn">
          <Button
            id={`${pid}-edit`}
            variant="secondary"
            label={recording ? 'Cancel' : unset ? 'Set' : 'Change'}
            isDisabled={locked && !recording}
            aria-label={recording ? 'Cancel the change' : `Change ${what}: ${label}`}
            onClick={recording ? props.onCancel : props.onRecord}
          />
        </span>
      </div>
      {/* always in the DOM, also when empty, so the block never changes height when Clear or Reset comes or goes */}
      <div className="hk-slot-foot">
        <span className="hk-acts">
          {showClear ? (
            <button type="button" className="hk-act backpost-plain" id={`${pid}-clear`} disabled={locked}
              aria-label={`Clear ${what}: ${label}`} onClick={() => props.onSet(slot, null)}>
              Clear
            </button>
          ) : null}
          {showReset ? (
            <button type="button" className="hk-act backpost-plain" id={`${pid}-default`} disabled={locked}
              aria-label={`Reset ${what} to ${capText(slot, defaultValue)}: ${label}`}
              onClick={() => props.onSet(slot, defaultValue)}>
              Reset
            </button>
          ) : null}
        </span>
        {pending && !recording ? (
          <span className="hk-was" id={`${pid}-was`}>
            Was {savedValue === null ? 'not set' : capText(slot, savedValue)}
          </span>
        ) : null}
      </div>
    </div>
  );
}

interface RowProps {
  k: HotkeyAction;
  label: string;
  padKey: PadKey;
  prefix: string;
  view: View;
  defaults: Partial<Record<BindingSlot, string | null>> | undefined;
  refused: Partial<Record<BindingSlot, string>>;
  offReason: string | null;
  recordingKey: boolean;
  waitingPad: boolean;
  captureErr: string | null;
  held: string[];
  locked: boolean;
  onRecordKey(): void;
  onCancelKey(): void;
  onRecordPad(): void;
  onCancelPad(): void;
  onSet(slot: BindingSlot, value: string | null): void;
}

/** The state of an action, first match wins. */
function stateOf(view: View, k: HotkeyAction, padKey: PadKey, refused: Partial<Record<BindingSlot, string>>,
  offReason: string | null): {data: string; tone: Tone | 'plain' | null; word: string; taken: string | null} {
  const key = view.saved(k);
  const pad = view.saved(padKey);
  if (refused[k] || refused[padKey]) return {data: 'refused', tone: 'problem', word: 'Not applied', taken: null};
  if (view.has(k) || view.has(padKey)) return {data: 'pending', tone: 'plain', word: 'Pending', taken: null};
  if (offReason) return {data: 'off', tone: null, word: '', taken: null};
  if (key.state === 'taken') return {data: 'taken', tone: 'warn', word: 'Not working', taken: key.reason};
  if (key.state === 'saved') return {data: 'saved', tone: 'ok', word: 'Saved', taken: null};
  if (key.state === 'working' || (key.value === null && pad.state === 'working')) {
    return {data: 'working', tone: 'ok', word: 'Working', taken: null};
  }
  return {data: 'unset', tone: 'off', word: 'Not set', taken: null};
}

function HotkeyRow(props: RowProps): ReactElement {
  const {k, label, padKey, prefix, view, defaults, refused, offReason} = props;
  const {recordingKey, waitingPad, captureErr, held, locked} = props;
  const st = stateOf(view, k, padKey, refused, offReason);
  const recording = recordingKey || waitingPad;
  const reasons: [string, string][] = [];
  if (refused[k]) reasons.push([`${prefix}-${k}-reason`, refused[k]!]);
  if (refused[padKey] && refused[padKey] !== refused[k]) reasons.push([`${prefix}-${k}-pad-reason`, refused[padKey]!]);
  const errText = !recording ? captureErr : null;
  const offLine = !!offReason && !recording && !errText && reasons.length === 0;
  const heldText = HELD_NAMES.filter(m => held.includes(m[0])).map(m => m[1]).join(' ');
  const icon = st.tone === 'ok' || st.tone === 'warn' || st.tone === 'problem' ? <ToneIcon tone={st.tone} /> : null;

  return (
    <div className="hk-row" data-chord={k} data-state={st.data} data-off={offReason ? 'true' : undefined}
      data-edit={recording ? 'recording' : 'idle'}>
      <div className="hk-top">
        <span className="hk-name" title={label}>{label}</span>
        {st.word ? (
          <span className={`hk-mark hm-${st.tone}`} id={`${prefix}-${k}-state`}>
            {icon}
            <span>{st.word}</span>
          </span>
        ) : null}
        {offLine ? (
          <span className="hk-off-note" id={`${prefix}-${k}-note`}>
            {offReason}
          </span>
        ) : null}
      </div>

      <Slot view={view} slot={k} kind="key" pid={`${prefix}-${k}`} label={label} defaultValue={defaults?.[k] ?? null}
        refused={!!refused[k]} recording={recordingKey} heldText={heldText} locked={locked}
        onRecord={props.onRecordKey} onCancel={props.onCancelKey} onSet={props.onSet} />
      {/* a controller slot has no default: Clear is its way back, never Reset */}
      <Slot view={view} slot={padKey} kind="pad" pid={`${prefix}-${k}-pad`} label={label}
        defaultValue={defaults?.[padKey] ?? null} refused={!!refused[padKey]} recording={waitingPad} heldText=""
        locked={locked} onRecord={props.onRecordPad} onCancel={props.onCancelPad} onSet={props.onSet} />

      {recordingKey ? (
        <span className="hk-hint" id={`${prefix}-${k}-help`}>
          Hold Ctrl, Alt or Shift and press a letter or a digit, press a key from F1 to F24, or press the middle or a
          side mouse button. Esc cancels.
        </span>
      ) : waitingPad ? (
        <span className="hk-hint" id={`${prefix}-${k}-pad-help`}>
          Press a button on the controller. Not the triggers.
        </span>
      ) : reasons.length ? (
        reasons.map(([id, text]) => (
          <span className="hk-err" id={id} key={id} role="alert">
            <ToneIcon tone="problem" />
            <span>{text}</span>
          </span>
        ))
      ) : errText ? (
        <span className="hk-err" id={`${prefix}-${k}-err`} role="alert">
          <ToneIcon tone="problem" />
          <span>{errText}</span>
        </span>
      ) : st.taken ? (
        <span className="hk-hint" id={`${prefix}-${k}-note`}>
          {st.taken}
        </span>
      ) : null}
    </div>
  );
}

const NOT_SET: BindingSlotReply = {state: 'not_set', reason: null, value: null, label: 'Not set'};

/** The Shortcuts card body: the head line, one block per action, the foot (the note, Reset all to defaults, Apply). */
export function Hotkeys(props: HotkeysProps): ReactElement {
  const {prefix, noteId, slots, defaults, edit, offReasons, capture, onBind, onCapture, onCaptureCancel} = props;
  const [recording, setRecording] = useState<HotkeyAction | null>(null);
  const [held, setHeld] = useState<string[]>([]);
  const [seqAtRecord, setSeqAtRecord] = useState(0);

  // A mouse capture that answered (a new pending change) or failed ends the key recording of its action. A bare
  // waiting -> null does not, so the key recording stays when there is no mouse capture.
  useEffect(() => {
    if (!recording) return;
    const bound = edit.seq !== seqAtRecord;
    const mouseFailed = capture?.action === recording && capture.slot === 'mouse' && capture.state === 'failed';
    if (bound || mouseFailed) {
      setRecording(null);
      setHeld([]);
    }
  }, [capture, edit.seq, seqAtRecord, recording]);

  useEffect(() => {
    if (!recording) return undefined;
    const stop = (cancelMouse: boolean): void => {
      setRecording(null);
      setHeld([]);
      if (cancelMouse) onCaptureCancel?.();
    };
    const down = (event: KeyboardEvent): void => {
      event.preventDefault();
      event.stopPropagation();
      const mods = heldOf(event);
      if (MODIFIER_KEYS[event.key]) {
        setHeld(mods);
        return;
      }
      if (event.key === 'Escape' && mods.length === 0) {
        stop(true);
        return;
      }
      if (event.repeat) return;
      const chord = [...mods, keyName(event)].join('+');
      stop(true);
      onBind(recording, chord);
    };
    const up = (event: KeyboardEvent): void => {
      event.preventDefault();
      event.stopPropagation();
      setHeld(heldOf(event));
    };
    const onBlur = (): void => stop(true);
    window.addEventListener('keydown', down, true);
    window.addEventListener('keyup', up, true);
    window.addEventListener('blur', onBlur);
    return () => {
      window.removeEventListener('keydown', down, true);
      window.removeEventListener('keyup', up, true);
      window.removeEventListener('blur', onBlur);
    };
  }, [recording, onBind, onCaptureCancel]);

  const pending = edit.pending;
  const has = (slot: BindingSlot): boolean => Object.prototype.hasOwnProperty.call(pending, slot);
  const saved = (slot: BindingSlot): BindingSlotReply => slots?.[slot] ?? NOT_SET;
  const view: View = {
    saved,
    has,
    shown: slot => (has(slot) ? pending[slot] ?? null : saved(slot).value ?? null),
  };
  const captureWaiting = capture?.state === 'waiting';
  const locked = edit.busy || recording !== null || captureWaiting;
  const nPending = SLOTS.filter(has).length;
  const atDefaults = SLOTS.every(slot => sameValue(view.shown(slot), defaults?.[slot] ?? null));

  return (
    <div className="hk">
      <div className="hk-grid">
        <div className="hk-head" aria-hidden="true">
          <span>Action</span>
          <span>Key or mouse button</span>
          <span>Controller button</span>
        </div>
        <div className="hk-rows">
          {LABELS.map(([k, label, padKey]) => {
            const waitingPad = capture?.action === k && capture.slot === 'pad' && capture.state === 'waiting';
            const failed = capture?.action === k && capture.state === 'failed';
            const captureErr = failed ? (capture.text || 'Try again.') : null;
            return (
              <HotkeyRow
                key={k}
                k={k}
                label={label}
                padKey={padKey}
                prefix={prefix}
                view={view}
                defaults={defaults}
                refused={edit.refused}
                offReason={offReasons[k] ?? null}
                recordingKey={recording === k}
                waitingPad={waitingPad}
                captureErr={captureErr}
                held={recording === k ? held : []}
                locked={locked}
                onRecordKey={() => {
                  setHeld([]);
                  setSeqAtRecord(edit.seq);
                  setRecording(k);
                  onCapture?.(k, 'mouse');
                }}
                onCancelKey={() => {
                  setRecording(null);
                  setHeld([]);
                  onCaptureCancel?.();
                }}
                onRecordPad={() => {
                  setRecording(null);
                  setHeld([]);
                  onCapture?.(k, 'pad');
                }}
                onCancelPad={() => {
                  onCaptureCancel?.();
                }}
                onSet={props.onSet}
              />
            );
          })}
        </div>
      </div>
      <div className="hk-foot">
        {edit.flash ? (
          <span className="hk-note hk-mark hm-ok" id={`${prefix}-applied`} role="status">
            <ToneIcon tone="ok" />
            <span>Applied</span>
          </span>
        ) : nPending ? (
          <p className="hk-note" id={`${prefix}-pending`} data-pending="true" role="status">
            {nPending === 1
              ? '1 change pending. Leaving Settings without Apply drops it.'
              : `${nPending} changes pending. Leaving Settings without Apply drops them.`}
          </p>
        ) : (
          <p className="hk-note" id={noteId}>
            Shortcuts and controller buttons work only while Rocket League is running.
          </p>
        )}
        <div className="hk-foot-btns">
          <Button
            id={`${prefix}-reset`}
            variant="secondary"
            label="Reset all to defaults"
            isDisabled={locked || atDefaults}
            onClick={props.onResetAll}
          />
          <Button
            id={`${prefix}-apply`}
            variant="primary"
            label={edit.busy ? 'Applying…' : 'Apply'}
            icon={edit.busy ? <Spinner /> : undefined}
            isDisabled={locked || nPending === 0}
            aria-busy={edit.busy}
            onClick={props.onApply}
          />
        </div>
        {edit.err ? (
          <span className="hk-err" id={`${prefix}-apply-err`} role="alert">
            <ToneIcon tone="problem" />
            <span>{edit.err}</span>
          </span>
        ) : null}
      </div>
    </div>
  );
}
