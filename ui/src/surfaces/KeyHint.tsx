// One key hint for the overlay surfaces: one option, then what it does. The option is the controller
// button when the controller was used last, else the key (owner: "it should just use my last device used and
// not show both options"). The key is drawn as keycaps joined by "+" ("Ctrl" "+" "Shift" "+" "F8"), the button as one
// keycap ("View"). The pill's line 3 ("View opens the report"), the lobby's foot line ("F9 hides the lobby") and the
// sheet's header (hintOption only) follow the one rule here (hintOption) and one look (keyhint.css).
// The keys come already named, one entry per key (the pill: overlay-host.ts chordKeys; the lobby: the engine's
// debrief.format_hotkey): this part formats nothing. The row that holds it is a flex row with the font and the muted
// colour. Text only: no control, no focus (both windows are click-through).
import type {ReactElement} from 'react';
import './keyhint.css';

/** The last input device; "keyboard" means keyboard or mouse. */
export type HintDevice = 'controller' | 'keyboard';

/** Any value from a message: 'controller' stays, everything else is 'keyboard'. */
export function hintDevice(value: unknown): HintDevice {
  return value === 'controller' ? 'controller' : 'keyboard';
}

/** The one option a hint shows: the device's own option when it is set, else the action's other option, else
 *  nothing. {keys, pad: ''} or {keys: [], pad}; both empty when nothing is set. Whether a hint exists depends only on
 *  the settings, never on the device, so a device change never adds or removes a line. */
export function hintOption(device: HintDevice, keys: string[], pad: string): {keys: string[]; pad: string} {
  if (pad !== '' && (device === 'controller' || keys.length === 0)) return {keys: [], pad};
  return {keys, pad: ''};
}

/** The option as plain text: "Ctrl+Shift+F8" or "View" ('' for none), for an aria-label or a title. */
export function hintText(option: {keys: string[]; pad: string}): string {
  return option.pad || option.keys.join('+');
}

export interface KeyHintProps {
  /** The action's key, one entry per key (["Ctrl", "Shift", "F8"]); [] for not set. */
  keys: string[];
  /** The action's controller button as one keycap ("L3"); "" for not set. */
  pad: string;
  /** The last input device. */
  device: HintDevice;
  /** What the option does, after its keycaps ("opens the report"). */
  hint: string;
}

export function KeyHint({keys, pad, device, hint}: KeyHintProps): ReactElement | null {
  const option = hintOption(device, keys, pad);
  if (!option.keys.length && !option.pad) return null;  // nothing set: no hint (its row is not drawn either)
  return (
    <>
      {/* no empty chord item with the button alone (the row's gap would push the button off the left edge) */}
      {option.keys.length ? (
        <>
          <span className="pl-chord">
            {option.keys.map((key, i) => (
              <span key={i}>
                {i ? <span className="pl-plus">+</span> : null}
                <kbd className="pl-key">{key}</kbd>
              </span>
            ))}
          </span>{' '}
        </>
      ) : null}
      {option.pad ? <><kbd className="pl-key pl-pad">{option.pad}</kbd>{' '}</> : null}
      <span className="pl-hint">{hint}</span>
    </>
  );
}
