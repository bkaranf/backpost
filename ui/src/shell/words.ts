// The engine-bar words that need no state. No imports: tests run this file with node directly
// (node strips the types), so the words the bar shows are checked as they run.

// The product name. Every visible string in ui/src takes it from here (a later rename changes one line).
// Stored and bridge names (window.backpost, backpostUi, BACKPOST_* env names, backpost.db, the state folder) are data, not this name.
export const APP_NAME = 'Backpost';

// The message bar shows plain words only. The engine's raw line (clock, module, exception, file path)
// stays in the engine log and the diagnostics zip; it never reaches the bar, its Home status card row or a Details
// control (the bar has none).

// A data folder that can't be read or found (frozen.SETTINGS_PROBLEM, frozen.ROOT_NOT_FOUND, frozen.ROOT_NO_CONFIG,
// app_engine's "not found: choose a data folder" line). Picking the folder in Settings starts watching (app.py change
// root). The engine's lines name the folder's path: the bar does not.
export const DATA_FOLDER_TEXT = `${APP_NAME} can't find your data folder. Pick your data folder again in Settings.`;
export const DATA_FOLDER_UNREADABLE_TEXT = `${APP_NAME} couldn't read your data folder setting. Pick your data folder again in Settings.`;
export const DATA_FOLDER_NOT_FOUND_TEXT = `${APP_NAME} can't find your data folder. Connect its drive, or pick the folder again in Settings.`;
export const DATA_FOLDER_NO_SETTINGS_TEXT = `Your data folder has no ${APP_NAME} settings file. Pick your data folder again in Settings.`;
export const dataFolderProblem = (line: string): boolean => /data folder/i.test(line || '');

/** The bar's sentence for a data folder problem (`line`: the engine's last line), in plain words, never the line. */
export function dataFolderText(line: string): string {
  const text = String(line || '');
  if (/couldn't be read/i.test(text)) return DATA_FOLDER_UNREADABLE_TEXT;
  if (/has no config\.yaml/i.test(text)) return DATA_FOLDER_NO_SETTINGS_TEXT;
  if (/not found/i.test(text)) return DATA_FOLDER_NOT_FOUND_TEXT;
  return DATA_FOLDER_TEXT;
}

// The words for a stop state that is not a database state and not a data folder problem
// ("Home, stopped"). Each names what happened and the bar's one action.
export const FALLBACK_TEXT = 'Something went wrong. Copy diagnostics from Settings to report it.';

// The replay words, one set on every surface. The engine sends them (backpost/brand.py REPLAY_*);
// a page uses these only where the answer has none. tests/test_replay_words.py keeps the two sets equal.
export const REPLAY = {
  coming: 'Replay coming',
  reading: 'Reading replay',
  none: 'No replay',
  skipped: 'Skipped',
  downloading: 'Downloading your replays',
  failed: "Couldn't read every replay. The stats below use the matches that worked.",
};

// One verb for getting replays from Epic, "download". The engine's Download now messages are
// backpost/brand.py DOWNLOAD_* (running, failed, busy: the same words); tests/test_replay_words.py keeps them equal.
export const DOWNLOAD = {
  now: 'Download now',
  running: 'Downloading…',
  failed: 'Download failed. Try again in a minute.',
  busy: 'Another download is running. Try again in a minute.',
};
// A config error is a mistake in the settings text (no Settings row names a key any more): Settings' own
// bar opens the file (Fix settings); the engine reads it only at its start, so this bar's one action stays Try again
export const CONFIG_ERROR_TEXT = 'There is a mistake in your settings file. Fix it in Settings, then Try again.';
// On the Settings page the player is already there, and the page's own bar holds Fix settings
export const CONFIG_ERROR_ON_SETTINGS_TEXT = 'Press Fix settings, then Try again.';
// On Settings while the page shows no bar of its own (the text reads well now, or
// the page's answer is not there yet), there is no Fix settings to name
export const CONFIG_ERROR_RETRY_TEXT = 'Press Try again.';
const STOP_TEXT: Record<string, string> = {crashed: 'Matches you play now are not counted. Press Restart.',
  locked: `Close the other ${APP_NAME}, then Try again.`, config_error: CONFIG_ERROR_TEXT};

/** The engine bar's sentence `text` as the page `page` shows it: on Settings the config error's sentence names the
 *  page's Fix settings only while the page shows its own bar with it (`fixShown`), else it says "Press Try again."; it
 *  never names the page the player is on. Every other sentence and page keeps `text`. */
export function barTextOn(page: string, text: string, fixShown: boolean): string {
  if (page !== 'settings' || text !== CONFIG_ERROR_TEXT) return text;
  return fixShown ? CONFIG_ERROR_ON_SETTINGS_TEXT : CONFIG_ERROR_RETRY_TEXT;
}

/** The bar's sentence for the engine stop state `state` (`line`: the engine's last line). An engine that could not
 *  start (app_engine "engine start failed") or a state this file does not know reads the fallback; never the line. */
export function stopText(state: string, line: string): string {
  if (state === 'config_error' && /engine start failed/i.test(String(line || ''))) return FALLBACK_TEXT;
  return STOP_TEXT[state] || FALLBACK_TEXT;
}

// The Epic-only sentence when Api.status says steam_only before the checks answer; the Setup check's own text
// (backpost/steam.py EPIC_ONLY_TEXT) is the one shown when it is there, and the two are the same words.
export const EPIC_ONLY_TEXT = `${APP_NAME} works with the Epic Games version of Rocket League only.`;
// The short heading of that card and the tab bar chip's text on such a PC (the sentence is the card's body)
export const EPIC_ONLY_TITLE = 'Epic Games version only';

// The database stop states. Each has a plain title, plain words and exactly one action, never a raw engine line.
// The action is a bridge call or a page move: restart (Try again), open_folder data (Explorer, nothing changes),
// restore (opens Settings' Restore a backup page, read-only until the player confirms), or restart_to_update
// (only while an update is ready). No action deletes, resets or overwrites the database.
export type DbAction = 'restart' | 'open_data' | 'restore' | 'update';
export interface DbStop {
  title: string;
  text: string;
  button: string;
  action: DbAction;
}
export const DB_STOP_STATES: readonly string[] = ['database_error', 'schema_newer', 'schema_backup_failed', 'database_unavailable'];
const NO_CHANGE = `${APP_NAME} made no change to it.`;
// Guided restore copies the damaged database and its side files into a safety folder before swapping in a backup
const RESTORE_COPY = `A good backup copy is available. ${APP_NAME} keeps your current files as a copy when you restore one.`;
const TRY_AGAIN = 'Try again';
const OPEN_DATA = 'Open the data folder';

/** The words and the one action of a database stop state (`state`), from the engine's last line (`line`: which
 *  kind, whether a good backup exists) and whether an update is ready. Null for any other state. */
export function dbStop(state: string, line: string, updateReady: boolean): DbStop | null {
  const text = String(line || '');
  if (state === 'database_error') {
    return /fullest good backup/i.test(text)
      ? {title: 'Match database damaged', text: `Your match database is damaged. ${NO_CHANGE} ${RESTORE_COPY}`,
          button: 'Restore a backup', action: 'restore'}
      : {title: 'Match database damaged', text: `Your match database is damaged. ${NO_CHANGE} No good backup copy was found.`,
          button: OPEN_DATA, action: 'open_data'};
  }
  if (state === 'schema_newer') {
    const base = `Your match database is from a newer ${APP_NAME}. ${NO_CHANGE}`;
    return updateReady
      ? {title: `Match database from a newer ${APP_NAME}`, text: `${base} The new version is ready.`, button: 'Update now', action: 'update'}
      : {title: `Match database from a newer ${APP_NAME}`, text: base, button: OPEN_DATA, action: 'open_data'};
  }
  if (state === 'schema_backup_failed') {
    return {title: 'Database upgrade stopped',
      text: `${APP_NAME} makes a backup copy before it upgrades your match database, and the copy failed. ${NO_CHANGE}`,
      button: TRY_AGAIN, action: 'restart'};
  }
  if (state === 'database_unavailable') {
    const kind = /not opened: (\w+)/.exec(text)?.[1] ?? 'open';
    if (kind === 'locked') {
      return {title: 'Match database in use', text: `Another program is using your match database. ${NO_CHANGE}`,
        button: TRY_AGAIN, action: 'restart'};
    }
    if (kind === 'full') {
      return {title: 'Disk full', text: `The disk with your match database is full. ${NO_CHANGE}`, button: TRY_AGAIN, action: 'restart'};
    }
    return {title: 'Match database not opened', text: `${APP_NAME} can't open your match database. ${NO_CHANGE}`,
      button: TRY_AGAIN, action: 'restart'};
  }
  return null;
}
