// The one game label of every match row and card: "Ranked 3v3", "Ranked 2v2", "Casual 3v3". Other playlists keep
// their name and add the mode ("Ranked Hoops 2v2", "Private Match 2v2", "Tournament 3v3"). Never "0v0", never "other",
// never "Doubles"/"Standard" or a bare "Ranked" for a standard playlist. The engine's twin: report_fmt.playlist_label.
// The engine sends `mode` from matches.mode_of (backpost/matches.py: the playlist id first, then the team size, then the
// live mode); this helper reads the same playlist ids, so an older payload without a mode still gets one.
// No imports: tests/test_launch_rocket_league.py runs this file under Node's type stripping.

/** The fields of a match row or card the label reads (MatchRow, SessionCard, LatestCard in bridge.ts). */
export interface GameLabelRow {
  playlist_id?: number | null;
  /** "Ranked 3v3" (report_fmt.playlist_label); older stored payloads name it ("Ranked Standard"). */
  playlist?: string | null;
  mode?: string | null;
}

/** The team size of each fixed-size playlist id (matches.PLAYLIST_MODES). */
export const PLAYLIST_MODES: Readonly<Record<number, string>> = {
  1: '1v1', 2: '2v2', 3: '3v3', 4: '4v4', 10: '1v1', 11: '2v2', 13: '3v3', 27: '2v2', 28: '3v3', 29: '3v3', 30: '3v3',
};

/** The ranked playlist of a Progress page mode (matches.MMR_PLAYLISTS): "1v1" -> 10, "2v2" -> 11, "3v3" -> 13. */
export const RANKED_PLAYLIST_ID: Readonly<Record<string, number>> = {'1v1': 10, '2v2': 11, '3v3': 13};

/** The standard playlists: id -> kind ("Ranked" / "Casual"); their label is the kind and the mode. */
const STANDARD_KIND: Readonly<Record<number, string>> = {1: 'Casual', 2: 'Casual', 3: 'Casual', 10: 'Ranked', 11: 'Ranked', 13: 'Ranked'};
/** The same playlists by name, for a row without a playlist id. */
const STANDARD_NAME = /^(Ranked|Casual) (Duels?|Doubles|Standard)\b/;
const NAME_MODE: Readonly<Record<string, string>> = {Duel: '1v1', Duels: '1v1', Doubles: '2v2', Standard: '3v3'};
const MODE = /\b([1-4])v\1\b/;

function validMode(text: string | null | undefined): string | null {
  const found = MODE.exec(String(text ?? '').toLowerCase());
  return found ? found[0] : null;
}

/** The mode of a row: the playlist id first, then the row's mode, then a mode written in the playlist name. */
export function modeOf(row: GameLabelRow): string | null {
  const byId = row.playlist_id != null ? PLAYLIST_MODES[row.playlist_id] : undefined;
  if (byId) return byId;
  const named = STANDARD_NAME.exec(row.playlist ?? '');
  return validMode(row.mode) ?? validMode(row.playlist) ?? (named ? NAME_MODE[named[2]] ?? null : null);
}

/** "Ranked 3v3", "Casual 2v2", "Ranked Hoops 2v2", "Private Match"; "" when the row names nothing. */
export function gameLabel(row: GameLabelRow): string {
  const mode = modeOf(row);
  // a row with an unknown id and no known name reads "Other" (report_fmt.playlist_label's unknown id)
  const rawName = (row.playlist ?? '').trim();
  const name = (rawName ? rawName.replace(/^Playlist \d+\b/i, 'Other') : '') || (typeof row.playlist_id === 'number' ? 'Other' : '');
  const named = STANDARD_NAME.exec(name);
  const kind = (row.playlist_id != null ? STANDARD_KIND[row.playlist_id] : undefined) ?? (named ? named[1] : undefined);
  if (kind) return mode ? `${kind} ${mode}` : kind;
  const bare = name.replace(MODE, '').replace(/\s+/g, ' ').trim();
  return [bare, mode].filter(Boolean).join(' ');
}
