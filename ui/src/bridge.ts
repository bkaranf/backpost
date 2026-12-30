// The typed bridge: the shape of window.pywebview.api for the calls the first surfaces need,
// the one wrapper every bridge call goes through (`call`, at the end of this file), and the Window typings for
// the mount registry (mount.ts).
// Shapes are read from backpost/app.py (Api.status, Api.matches, Api.match) and backpost/matches.py
// (match_list, _summary, live_fields, match_detail). Only the fields that the app controller
// (ui/src/shell/controller.ts and its parts) reads today are named; the deep models of the match view stay `unknown`
// until the change that draws them types them.

/** Api.status (backpost/app.py). */
export interface Status {
  state: string;
  label: string;
  rl_connected: boolean;
  last_line: string | null;
  restart_in: number | null;
  rl_closed_at: string | null;
  first_run: boolean;
  /** The low-disk state of the data drive; null when none could be read. */
  disk?: DiskState | null;
  /** RocketLeague.exe runs (a cached process read, refreshed in the background); null before the first read. */
  rl_running?: boolean | null;
  /** This PC has only the Steam version, which Backpost does not work with (the checks hold one rl_install
   *  row, level "problem"). */
  steam_only?: boolean;
  /** The user's Off stands (the On/Off switch itself; the chip reads it, never the state name). */
  off?: boolean;
  data_change?: DataChange;
  /** The engine watches, but its overlay stopped after faults: the chip says it and offers Restart. */
  overlay_stopped?: boolean;
}

/** The number of the data folder in use (backpost/app.py Api._data_change): 0 at the app's start, 1 more at each change.
 *  An answer with a higher number makes the pages drop the old folder's answers (controller.ts rootChanged). A write
 *  carries the number of the folder that the page shows; the app refuses one of an earlier folder. */
export type DataChange = number;

/** Api.status()["disk"] (backpost/app.py disk_state): low under 10 GB free, clear again at 11 GB. */
export interface DiskState {
  low: boolean;
  free_gb: number;
  drive: string;
  /** What Backpost keeps on the drive: "data", "replays", "backup", joined with a comma. */
  role?: string;
  threshold_gb: number;
}

export type MatchResult = 'Win' | 'Loss' | 'Abandoned' | (string & {});

/** The owner's scoreboard line at the moment a match was lost (live.py; matches.lost_fields `lost_line`). */
export interface LostLine {
  score?: number | null;
  goals?: number | null;
  assists?: number | null;
  saves?: number | null;
  shots?: number | null;
}

/**
 * A match that ended without a normal end (Rocket League closed, the link dropped, ...): matches.lost_fields.
 * Result "Abandoned", won null, in no W-L count; no rows, no report.
 */
export interface LostFields {
  lost?: boolean;
  /** "game_exited", "link_lost", "superseded", "owner_left", "engine_restart" (matches.LOST_WORDS). */
  lost_reason?: string | null;
  /** "Live stats not read to the end: Rocket League closed at 2:41" (matches.lost_text). */
  lost_text?: string | null;
  /** The game clock at the cut ("2:41", "+0:42"); null without a reading. */
  lost_clock?: string | null;
  lost_line?: LostLine | null;
}

/** One row of a session in Api.matches: a game with a replay, or a live-only match (`replay: false`). */
export interface MatchRow extends LostFields {
  replay: boolean;
  match_guid: string | null;
  game_id: number | null;
  played_at: string;
  time: string;
  /** Live-only rows: "Wed" and the local date "2026-11-11" of the match end. */
  weekday?: string | null;
  date?: string | null;
  /** Game number in the session; null when the playlist is not tracked. */
  n: number | null;
  playlist: string;
  playlist_id: number;
  /** "1v1", "2v2", "3v3" (matches.mode_of); never "0v0" or "other"; null when unknown. Label: gameLabel(row). */
  mode: string | null;
  result: MatchResult;
  own: number;
  opp: number;
  score: string;
  /** The match's first stat highlight (kept stats only); null for a live-only or lost row and with none. */
  highlight?: StatHighlight | null;
  report_url: string | null;
  overtime?: boolean | null;
  band_label?: string | null;
  /** Live-only rows' note under the row, or an abandoned replay row's note (matches.py ABANDONED_LINE). */
  note?: string;
  /** Live-only rows: whether no replay can come. */
  missing?: boolean;
  /** Live-only rows: decided by the score after a teammate left. */
  ended_early?: boolean;
  /** Live-only rows: the live sheet's rows, goals and headline (matches.live_card), shown under an open row. */
  live_metrics?: LiveMetric[] | null;
  goals_live?: LiveGoal[] | null;
  live_headline?: {line?: string | null; sub?: string | null} | null;
  /** The player's team on a live-only match ("blue" or "orange"); identity only. */
  team?: string | null;
}

/** One row of a live-only match's sheet (matches.live_card `live_metrics`). */
export interface LiveMetric {
  label: string;
  value: string | number;
  ref?: string | number | null;
  ref_label?: string | null;
  /** Parts joined with " · " in Python ("-12 · below"). */
  delta?: string | null;
  bar?: number | null;
  tick?: number | null;
}

/** One goal of a live-only match (matches.live_card `goals_live`). */
export interface LiveGoal {
  kind?: 'for' | 'against' | (string & {});
  /** "2:41 left". */
  clock?: string | null;
  scorer?: string | null;
  assister?: string | null;
  speed_kmh?: number | null;
}

export interface MatchSession {
  label: string;
  /** Counted games in the session (games + tracked live matches; all rows when session is false). */
  count?: number;
  wins: number;
  losses: number;
  /** Abandoned games in the session (included in count, outside wins/losses). */
  abandoned?: number;
  /** Lost matches in the session ("No result"; outside count and wins/losses). */
  lost?: number;
  span: string;
  /** The span of each playlist size's own matches ("1v1", "2v2", "3v3"); absent when one size holds them all. */
  spans?: Record<string, string>;
  rows: MatchRow[];
  /** False for a day group of matches outside every Rocket League run. */
  session: boolean;
  /** The run's id, as Api.session takes it; absent on a day group outside every run. */
  run_id?: number;
}

export interface MatchSummary {
  games: number;
  wins: number;
  losses: number;
  form: MatchResult[];
}

export interface MatchBand {
  playlist_id: number;
  mode: string;
  label: string;
}

/** Api.matches (matches.match_list). */
export interface MatchList {
  ok: boolean;
  sessions: MatchSession[];
  summary: MatchSummary | null;
  /** True when older sessions remain after this page; false at the end. */
  has_more?: boolean;
  /** Time cursor to pass to Api.matches(before) for the next older page; null at the end. */
  next_cursor?: string | null;
  empty?: Record<string, string>;
  text?: Record<string, string>;
  bands?: MatchBand[];
  /** Set with `ok: false`. */
  error?: string;
}

export interface ScoreboardPlayer {
  name: string;
  score: number;
  goals: number;
  assists: number;
  saves: number;
  shots: number;
  owner: boolean;
  mvp: boolean;
}

/** Api.match when the game exists (matches.match_detail). */
export interface MatchDetail {
  ok: true;
  game_id: number;
  hero: {result: MatchResult; score: string; [key: string]: unknown};
  /** The match's stat highlights (matches.stat_highlights); null when they cannot be built. */
  highlights?: StatHighlight[] | null;
  empty: Record<string, string>;
  text: Record<string, string>;
  goals: unknown[];
  flow: unknown;
  scoreboard: {teams: {players: ScoreboardPlayer[]; [key: string]: unknown}[]; mvp: string | null};
  report_url: string;
  /** The match view's rank choice (matches._rank_block); null with no rank numbers (casual). */
  rank?: MatchRank | null;
  /** Your rank as the match started, which is then the own rank of `rank`; null without a valid record of the match. */
  kickoff?: MatchKickoff | null;
  /** The Boost, Positioning and Speed tab models (report_data.tab_model). */
  boost?: unknown;
  positioning?: unknown;
  speed?: unknown;
}

/** matches._rank_block: the match view's rank choice; null with no rank numbers (casual). */
export interface MatchRankStep {
  band: string;
  step: string;
  label: string;
  own: boolean;
  used: boolean;
  replays?: number | null;
  dates?: {from?: string | null; to?: string | null} | null;
}

/** rank_benchmarks.kickoff_rank: your rank before the match and the MMR before and after it. */
export interface MatchKickoff {
  /** The rank's slug ("diamond-3"; the whole rank in 1v1). */
  band: string;
  /** "Diamond III". */
  label: string;
  before: number;
  after: number;
  change: number;
}

/** The rank row's choice that is no rank (lobby_baseline.choice): the other players of your ranked matches this
 * season. */
export interface LobbyChoice {
  /** "lobbies", the pick's key beside the rank keys. */
  key: string;
  /** "Your lobbies". */
  label: string;
  /** False under `need` matches: the button is off. */
  numbers: boolean;
  matches: number;
  need: number;
  players: number;
  /** The season's start, a local date "YYYY-MM-DD". */
  since: string;
}

export interface MatchRank {
  /** Your rank's slug (exact step in 2v2/3v3 Gold..GC when known): your rank at kickoff when MatchDetail.kickoff is
   *  set, else your last rank reading; null with neither. */
  own: string | null;
  /** "Grand Champion I", the name of that same rank; null with neither. */
  own_label?: string | null;
  /** The rank the answer is against, or "lobbies". */
  used: string;
  /** "Platinum", "Champion I". */
  used_label: string;
  /** "3v3". */
  playlist_label?: string | null;
  /** Replay count of `used` when under 500, else null. */
  replays?: number | null;
  /** First and last replay dates of `used`. */
  dates?: {from?: string | null; to?: string | null} | null;
  /** "Your lobbies"; null or absent: no such button. */
  lobbies?: LobbyChoice | null;
  /** The 8 ranks in ladder order, `label` in full ("Grand Champion", "SSL"), with optional Gold..GC steps. */
  picker: {
    band: string;
    label: string;
    own: boolean;
    used: boolean;
    replays?: number | null;
    dates?: {from?: string | null; to?: string | null} | null;
    steps?: MatchRankStep[];
  }[];
}

export interface ApiError {
  ok: false;
  error: string;
}

/** One player row of Api.match_stats: a player, a team ("Blue team") or the match itself. */
export interface StatPlayer {
  id: string;
  name: string;
  team: number | null;
  owner: boolean;
  kind: 'player' | 'team' | 'match' | (string & {});
}

/** The registry's words for one stat key (a key it does not list: its module and its own name). */
export interface StatInfo {
  label: string;
  /** The tile name (stat_list.short_name); absent in older answers (the tile falls back to `label`). */
  short?: string;
  /** The display unit ("%", "s", ""); the stored value times `scale` is shown. */
  unit: string;
  scale: number;
  /** Decimals; null: the value decides (whole numbers bare, else up to 2). */
  precision: number | null;
  group: string;
}

/** Api.match_stats (backpost/stat_list.py match_stat_list): every stored stat of one match. */
export interface MatchStats {
  ok: true;
  game_id: number;
  players: StatPlayer[];
  /** In display order. */
  groups: {key: string; label: string}[];
  stats: Record<string, StatInfo>;
  /** Player id to {stat key: stored value}. */
  values: Record<string, Record<string, number>>;
  /** The owner's band median per stat of the match's playlist (site units), and its legend. */
  baseline?: Record<string, number>;
  baseline_label?: string | null;
  /** The band cell's replay count, only when it is under 500 ("N replays" beside the baseline). */
  baseline_replays?: number | null;
}

/** One stat tile of Home's latest card (session_data.py _home_stats over debrief's stat cards). */
export interface LatestStat {
  /** The stat's site key (matches.TILE_KEYS); a highlight of that key or measure hides the tile. */
  site_key?: string | null;
  label: string;
  value: string;
  /** The reference value, percent values whole ("71%"). */
  ref?: string | null;
  ref_label?: string | null;
  /** The comparison band's id ("grand-champion"), for its colour: the own band, Champion without a rank reading;
   *  absent when the band has no medians. */
  ref_band?: string | null;
  /** The legend's name for the reference ("Grand Champion · 3v3 median"). */
  ref_legend?: string | null;
  /** The playlist's label ("1v1", "2v2", "3v3"), set with a comparison band. */
  ref_mode?: string | null;
  /** False when no rank reading exists and Champion is shown as fallback. */
  ref_known?: boolean;
  /** The player's value and the reference, each 0..1 of the meter. */
  bar?: number | null;
  tick?: number | null;
  /** "your last 10: 2.5". */
  delta?: string | null;
}

/**
 * `latest` of Api.latest_report: a game with a replay (app.py _latest_card, _replay_card) or a live-only match
 * (`replay: false`, matches.live_fields). Only the fields the match card reads are named.
 */
export interface LatestCard extends LostFields {
  game_id?: number | null;
  match_guid?: string | null;
  /** False on a live-only match; absent on a game with a replay. */
  replay?: boolean;
  url?: string | null;
  own?: number | null;
  opp?: number | null;
  /** Null or absent on a draw, an abandoned match or an unparsed date. */
  won?: boolean | null;
  /** "Wed"; also on a live-only card. */
  weekday?: string | null;
  /** The local date "2026-11-11" (show the weekday only for a game of an older day). */
  date?: string | null;
  time?: string | null;
  played?: string | null;
  playlist_id?: number | null;
  /** "Ranked 3v3" (report_fmt.playlist_label; older payloads: "Ranked Standard"). Label: gameLabel(card). */
  playlist?: string | null;
  /** "3v3" (matches.mode_of). */
  mode?: string | null;
  /** The match went to overtime (replay card: the published debrief; live card: the live client). Null: unknown. */
  overtime?: boolean | null;
  /** Live-only card: decided by the score after a teammate left. */
  ended_early?: boolean;
  band_label?: string | null;
  /** False when no rank reading exists for this playlist. */
  rank_known?: boolean;
  stats?: LatestStat[] | null;
  /** The replay stats of the last game (matches.home_insights); the card reads its `highlights`. Replay card only; null on error. */
  insights?: HomeInsights | null;
  /** Live-only: the note under the row ("Replay coming", "Reading replay", "No replay", "Skipped: <reason>"). */
  note?: string | null;
  missing?: boolean;
  text?: Record<string, string | null>;
  /** The lead stats this game set as the owner's highest, and the tag's word ("New highest"). */
  records_new?: {items: NewHighest[]; label: string} | null;
  /** The card's stat rows (matches.stat_table of matches.CARD_KEYS); null on error. */
  table?: StatTable | null;
  [key: string]: unknown;
}

/** One row of the stat table (matches.stat_table: the match view's table, Home's card rows); numbers are in
 * display units, already rounded; a missing reference or usual is null. */
export interface StatTableRow {
  key: string;
  label: string;
  short?: string;
  unit?: string;
  value?: number | null;
  value_text: string;
  /** Each 0..1 of the meter. */
  bar?: number | null;
  band_text?: string | null;
  band_tick?: number | null;
  band_diff_text?: string | null;
  band_median?: number | null;
  /** The stat's better side in the playlist (stat_list.better_side); null: none. */
  better?: 'higher' | 'lower' | null;
  usual_text?: string | null;
  usual_tick?: number | null;
  usual_diff_text?: string | null;
  usual_n?: number | null;
  /** The usual's games oldest first, this match last (stored units), and their mean: the trend line. */
  usual_series?: (number | null)[] | null;
  usual_mean?: number | null;
}

/** The one stat table: one reference (your rank band), one own baseline (your usual, `window` games). */
export interface StatTable {
  rows?: StatTableRow[] | null;
  band?: string | null;
  /** The band in full: "Grand Champion". */
  band_label?: string | null;
  /** Your rank with its division: "Grand Champion I". */
  own_label?: string | null;
  mode?: string | null;
  /** The games of your usual: "3v3", or "Casual 3v3" off the ranked playlists. */
  scope?: string | null;
  window?: number | null;
}

/** One replay stat of Home's last game against the reference (matches.home_insights `stats`). */
export interface InsightStat {
  /** "percent_behind_ball", "percent_zero_boost", "percent_supersonic_speed", "avg_speed", "percent_defensive_half",
   * "bcpm" (this order; goals, score, shots, saves and boost stolen are never in it). */
  metric: string;
  /** The stat's site key (matches.TILE_KEYS). */
  key?: string | null;
  /** "Time behind the ball". */
  label: string;
  /** The player's value in display units (percent, km/h, per minute); value_text as shown ("79%", "50 km/h"). */
  value: number;
  value_text: string;
  /** The reference median in display units and as shown; null without a reference. */
  ref: number | null;
  ref_text: string | null;
  /** The reference's name: the rank band ("Champion"), else "GC avg". */
  ref_label: string | null;
  /** The shown difference ("+6%", "−4 km/h"); null without a reference. */
  gap_text: string | null;
  higher_is_better: boolean;
  /** The player's own average in their wins of this playlist (at least 20 wins, else null), and the win count. */
  wins_avg: number | null;
  wins_text: string | null;
  wins_n: number;
}

/** One stat highlight (highlights.match_highlights): a kept site key with its registry label.
 * Numbers in display units rounded to `precision`; a reference that does not exist gives null in its fields.
 * Direction is the stat's better side (stat_list.better_side), band_good and good its colour
 * flag against the band median (true: better side, false: the other, null: no side, no band or a shown 0); own_good
 * is always null (the usual has no colour). */
export interface StatHighlight {
  key: string;
  /** The keys of the same measure (highlights.SAME_MEASURE), key included: no surface shows them again. */
  measure_keys?: string[];
  label: string;
  short: string;
  /** Display unit: "%", "km/h", "/min", "s", "m", "km" or "". */
  unit: string;
  precision: number;
  direction: 'higher' | 'lower' | null;
  value: number;
  value_text: string;
  /** The own mean of the last 20 games on the playlist before this match; own_n = games behind it. */
  own_mean: number | null;
  own_mean_text: string | null;
  own_n: number;
  own_diff: number | null;
  own_diff_text: string | null;
  own_good: boolean | null;
  /** The reference rank band ("champion", "Champion"), its median and the date of the stored median. */
  band: string | null;
  band_label: string | null;
  band_median: number | null;
  band_median_text: string | null;
  band_diff: number | null;
  band_diff_text: string | null;
  band_good: boolean | null;
  /** band_good. */
  good: boolean | null;
}

/** LatestCard.insights (matches.home_insights). */
export interface HomeInsights {
  /** The band's name ("Champion"); "GC avg" without band data; null without any reference. */
  ref_label: string | null;
  ref_kind: 'band' | 'gc' | null;
  mode: string | null;
  stats: InsightStat[];
  /** The match's stat highlights (matches.stat_highlights); null when they cannot be built. */
  highlights?: StatHighlight[] | null;
}

/** Api.latest_report (backpost/app.py): Home's latest card. `latest` is null before the first match. */
export interface LatestReport {
  latest: LatestCard | null;
  /** Revision of stored ranked games per playlist and stat_values writes (app.py _progress_rev); changes also when an older replay finishes. */
  progress_rev?: string | null;
  empty?: Record<string, string>;
  text?: Record<string, string | null>;
}

/** One setup check of Api.checks (app_settings.Check): Setup lists them. */
export interface CheckItem {
  name?: string;
  level: 'ok' | 'warning' | 'problem' | 'off' | 'checking' | 'pending' | (string & {});
  label?: string;
  text?: string;
  /** The tooltip of a Setup check row (the ini path, the encoder). */
  title?: string;
  /** What the row offers: "stats_api" (Turn on), a fix of the Backup folder row (Setup.tsx BackupButtons), else empty. */
  fix?: string;
  /** That fix can be put back; Settings' Help card shows its Restore row (Api.stats_api_undo). */
  undo?: boolean;
}

/** Api.checks (backpost/app.py). */
export interface ChecksReply {
  running?: boolean;
  items?: CheckItem[];
  problems?: number;
}

/** Replay download state from the engine (app_settings.replay_download_state). */
export type ReplayDownloadState = 'off' | 'on' | 'expired';

/** Api.replays_status (backpost/app.py): Home, Settings and Match view read the Epic sign-in and replay state. */
export interface ReplaysStatus {
  signed_in?: boolean;
  expired?: boolean;
  replay_download?: ReplayDownloadState;
  name?: string | null;
  /** The `.replay` files in the replay folder; null when the folder is missing. */
  count?: number | null;
  /** Setup's replay folder check answer (app.py _replay_folder): missing and empty are level "empty". */
  replays?: {state?: string; level?: string; text?: string} | null;
  [key: string]: unknown;
}

/** Resolves the Replay download state from a ReplaysStatus answer (reads replay_download only; missing or unknown is off). */
export function replayDownloadOf(r: ReplaysStatus | null | undefined): ReplayDownloadState | null {
  if (!r) return null;
  if (r.replay_download === 'on' || r.replay_download === 'off' || r.replay_download === 'expired') {
    return r.replay_download;
  }
  return 'off';
}

/** One player the user may be (backpost/roster.py): `platform` "Epic" (Epic ids only); `source` where it came from. */
export interface RosterPlayer {
  id: string;
  name: string;
  platform?: string;
  source?: string;
}

/** Api.roster (backpost/app.py): the pick list while config.yaml has no account (`needs_account`), plus every
 * currently saved account (`saved`) and candidates (`players`) for Setup's Change tick list. With no account and one
 * Epic sign-in the engine takes that account itself (needs_account false). */
export interface RosterReply {
  ok?: boolean;
  players?: RosterPlayer[];
  saved?: RosterPlayer[];
  needs_account?: boolean;
  account?: RosterPlayer | null;
}

/** Api.pick_account / Api.set_accounts: saved (and watching restarts) or refused with the reason. */
export interface PickReply {
  ok: boolean;
  message?: string;
}

/** Api.update_status (backpost/app.py). `running` is the version that runs now ("0.1.1+abc1234"). */
export interface UpdateStatus {
  ready?: boolean;
  version?: string | null;
  applying?: boolean;
  /** The install of `version` failed in this run: no automatic try again until the next start (the button
   * still tries). */
  failed?: boolean;
  /** The last check or its download failed (until the next check): the sentence for a Check for updates note
   * that said "downloading". */
  check_error?: string | null;
  running?: string | null;
}

/** One playlist's rank change over a session (Api.session `mmr`). `change` is null when no start value was read. */
export interface SessionRank {
  mode: string;
  /** "Ranked 2v2" (report_fmt.playlist_label); the chip's title reads it through gameLabel. */
  playlist?: string | null;
  playlist_id?: number | null;
  rank_label?: string | null;
  band_label?: string | null;
  before?: number | null;
  after?: number | null;
  change?: number | null;
}

export interface TargetRankInfo {
  key: string;
  label: string;
}

/** Api.session (backpost/app.py): the fields Home's Last session card reads. */
export interface SessionDetail {
  ok: boolean;
  id?: number | string;
  target?: TargetRankInfo | null;
  /** "Thu 15 Oct, 21:10". */
  date?: string | null;
  matches?: number | null;
  wins?: number;
  losses?: number;
  mmr?: SessionRank[] | null;
  /** The mean per game of the owner's stored stats over the run (stat_list.owner_summary). */
  stats?: OwnerStats | null;
  [key: string]: unknown;
}

export interface OwnerStatsMode extends OwnerStats {
  mode: string;
  playlist_id?: number | null;
}

/** The owner's stored stats over one game (the sheet) or a run's games (Home, Session), through the registry
 * (backpost/stat_list.py owner_summary). */
export interface OwnerStats {
  /** The games that hold any stat (N). */
  games: number;
  /** Mixed-session per-mode summaries (present when a session holds 2+ playlists). */
  by_mode?: OwnerStatsMode[] | null;
  /** The short default set (stat_list.DEFAULT_KEYS) the surface shows first. */
  default: string[];
  groups: {key: string; label: string}[];
  stats: Record<string, StatInfo>;
  /** The stored value (one game) or the mean per game over the games that hold it. */
  values: Record<string, number>;
  /** The matches that hold each stat (K; a run's tile says "Average of K of N matches" where K is under N). */
  counts?: Record<string, number>;
  /** The own band's median per stat (site units, as `values`), only for stats the baseline file holds. */
  baseline?: Record<string, number>;
  /** "Champion · 2v2 median"; null when no stat has a baseline. */
  baseline_label?: string | null;
  /** The band cell's replay count, only when it is under 500 ("N replays" beside the baseline). */
  baseline_replays?: number | null;
  /** The stat's better side (stat_list.better_side) for each key with a baseline. */
  better?: Record<string, 'higher' | 'lower' | null>;
  /** A run only (session_data._stats_card_fill): n of the m games that can hold stat rows hold them; `filling`: more
   * may come (the page keeps asking). Absent when all are in. */
  fill?: {n: number; m: number; filling: boolean} | null;
  /** True when the engine's stats read failed (the answer then holds no other key): the surface says so in place. */
  error?: boolean;
}

/** A rank band to draw behind a trend (progress.rank_bands, the seam); null for the MMR line or a band the
 * baseline does not hold. */
export interface RankBand {
  label: string;
  /** The rank's name alone ("Grand Champion"), for the band's gutter on the plot. */
  rank?: string;
  /** The ends of the range; the plot draws equal ends as one line. Your lobbies hold their average in both. A rank's
   * range can have equal ends too. */
  lo: number;
  hi: number;
}

/** Api.progress_stats (stat_list.owner_stat_keys): every stat key the owner's rows hold. In the asked
 * playlist's analysed games ("2v2" / "3v3"); `playlist` echoes it (null: every playlist). */
export interface ProgressStatList {
  ok: boolean;
  playlist?: string | null;
  default: string[];
  groups: {key: string; label: string}[];
  /** With `n`, the matches that hold it. */
  stats: Record<string, StatInfo & {n: number}>;
}

/** Api.progress_trend (progress.stat_trend): one stored stat of the owner over time. */
export interface ProgressTrend {
  ok: boolean;
  playlist: string;
  range: string;
  key: string;
  info: StatInfo;
  /** Analysed games in the range; `n` of them hold the stat; `total` games hold it all time. */
  games: number;
  n: number;
  total: number;
  /** [epoch ms, stored value, won, game_id?], oldest first. */
  points: [number, number, boolean | null, (number | null)?][];
  /** [epoch ms, mean of the last 10 values]. */
  rolling: [number, number][];
  /** Indexes in the points before thinning that a long series keeps beside the even pick (progress._thin). */
  keep?: number[];
  recent: number | null;
  mean: number | null;
  first: string | null;
  last: string | null;
  bands?: RankBand[] | null;
  /** The stat's better side in the playlist (stat_list.better_side); null: none. */
  better?: 'higher' | 'lower' | null;
  /** The picked rank band the bands are of (progress.picked_band); null: the own band. */
  band?: string | null;
  error?: string;
}

/** One match of a session (session_data.py session_detail `cards`, oldest first): a game with a replay or a live-only
 * match. */
export interface SessionCard extends LostFields {
  game_id: number | null;
  match_guid?: string | null;
  time?: string | null;
  /** "Wed" and the local date "2026-11-11". */
  weekday?: string | null;
  date?: string | null;
  replay: boolean;
  playlist_id?: number | null;
  playlist?: string | null;
  /** "3v3" (matches.mode_of), also on live-only cards (was null). */
  mode?: string | null;
  result: MatchResult;
  own?: number | null;
  opp?: number | null;
  score: string;
  overtime?: boolean | null;
  report_url?: string | null;
  /** The row of another of the player's accounts in a match that has its row: its own stats, no number of its own. The
   * game id of the match's row; null on that row and on every other. */
  again?: number | null;
  /** The match's stat highlights (matches.stat_highlights, session_data.session_detail); null or absent: none to show. */
  highlights?: StatHighlight[] | null;
  /** Live-only matches. */
  counted?: boolean;
  note?: string | null;
  ended_early?: boolean;
  live_metrics?: LiveMetric[] | null;
  goals_live?: LiveGoal[] | null;
}

/** The close pipeline's line (session_data.py session_detail `progress`). */
export interface SessionProgress {
  text: string;
  done?: number | null;
  total?: number | null;
  stalled?: boolean;
  /** As SessionStrip.again, for a close with no strip. */
  again?: string;
}

/** One eligible match of a closing run and the real state of its replay (backpost/session_strip.py). */
export interface StripCell {
  /** The number of its row in the matches list; null: no row yet. */
  n: number | null;
  result: MatchResult | null;
  score: string | null;
  state: 'coming' | 'late' | 'none' | 'downloading' | 'downloaded' | 'reading' | 'read' | 'skipped';
  word: string;
  game_id: number | null;
  /** Upper case, no hyphens. */
  match_guid: string | null;
}

/** The match strip while a run closes; every text is drawn as sent. */
export interface SessionStrip {
  read: number;
  total: number;
  /** "2 of 3 replays read". */
  count: string;
  /** What happens now. */
  head: string;
  /** The next check, or the time left; "" when none is known. */
  eta: string;
  /** That Rocket League can open again, once its list of matches is in; "" before. While a full list of 20 downloads, it
   *  adds to stay in the menu until the last file is here; else, while the list misses the last match, what an open
   *  costs. */
  again: string;
  /** Newest first. */
  cells: StripCell[];
}

/** How many replays wait while the run plays, near Rocket League's limit (backpost/replay_count.py). */
export interface ReplayCount {
  /** "Replays waiting: 15 of 20", or "at least 15" when a match may be missing from the count. */
  text: string;
  note: string;
}

/** Api.session_progress: the strip alone, for the short poll while a run closes. */
export interface SessionProgressReply {
  ok: true;
  id: number;
  state: string;
  strip: SessionStrip | null;
}

/** A lead stat a game set as the owner's highest (backpost/stat_views.py new_highest). */
export interface NewHighest {
  key: string;
  label: string;
  /** The value as shown ("1,123", "58 km/h"). */
  text: string;
  game_id: number;
}

/** One row of "This session and your usual" (stat_views.session_usual); numbers in display units. */
export interface UsualRow {
  key: string;
  label: string;
  unit: string;
  tonight: number | null;
  usual: number | null;
  sd: number;
  /** The usual range: the usual mean minus and plus one standard deviation. */
  lo: number;
  hi: number;
  change: number | null;
  tonight_text: string | null;
  usual_text: string | null;
  change_text: string | null;
  z: number;
  /** This session's place on the usual's scale ((session mean - usual mean) / sd, signed). */
  pos?: number | null;
  /** The compared rank's median or your lobbies' average (display units, its text) and its place on the scale; null:
   * no rank value. */
  band_value?: number | null;
  band_text?: string | null;
  band_pos?: number | null;
  /** "toward", "past", "away", "at" (with its words), and the gap to the band ("0.01 s to go"); null: none. */
  direction?: 'toward' | 'past' | 'away' | 'at' | null;
  direction_text?: string | null;
  gap_text?: string | null;
  dots: {value: number; text?: string | null; won: boolean | null; game_id: number}[];
  /** The gap to the band's side. */
  side?: 'better' | 'worse' | null;
}

/** The rank the Session table compares with: the picked one, else the player's own (stat_views._picked_band). The
 * lobbies carry no replay count and no dates. */
export interface UsualBand {
  key: string;
  label: string;
  /** The player's own rank with its division; null with no rank reading. */
  own_label: string | null;
  mode: string;
  n_replays: number | null;
  /** The baseline's replay dates ("2025-06-01"). */
  from: string | null;
  to: string | null;
}

/** Api.session `usual` (stat_views.session_usual); null or absent: no card. */
export interface SessionUsual {
  ok?: boolean;
  target?: TargetRankInfo | null;
  modes?: SessionUsual[] | null;
  /** "ready": rows; "thin": fewer than `need` usual games (the card's plain line); "filling"
   * (session_data._usual_filling): no game of the session holds its stat rows yet, the card shows its fill line
   * only. */
  state: 'ready' | 'thin' | 'filling' | (string & {});
  mode: string;
  /** The usual games (the playlist's last 20 games before the session, however old). */
  n: number;
  need: number;
  games: number;
  /** The session's games of the playlist won and lost. */
  won?: number;
  lost?: number;
  /** The picked or own rank; null when no rank reading exists and no rank was picked. */
  band?: UsualBand | null;
  /** Rank picker entries for this playlist (including steps and dates). */
  bands?: ProgressBand[];
  /** Own rank key (exact step when known), or null when no rank reading exists. */
  own_band?: string | null;
  /** The session's account is not the one that Progress shows. */
  other_account?: boolean;
  /** "Your lobbies"; null (1v1) or absent: no such button. */
  lobbies?: LobbyChoice | null;
  /** The half width of the shared scale (at least 2.25). */
  axis?: number;
  rows: UsualRow[];
  /** The session's games of the other playlists, not in the card. */
  left_out?: {mode: string; games: number}[];
  /** The session's matches of the card's playlist with no replay, left out of the card
   * (session_data._session_usual). */
  no_replay?: number;
  new: NewHighest[];
  /** debrief.TEXT words of the card. */
  words: Record<string, string>;
  /** n of the m analysed games hold stat rows (session_data._stats_fill); `filling`: more may come (the page keeps
   * asking). Absent or null when all are in. */
  fill?: {n: number; m: number; filling: boolean} | null;
}

/** One stat of "You and <band>" (stat_views.band_position); numbers in display units. Beside your lobbies the middle
 * half is unknown: `lo`, `hi`, their texts, `place` and `side` are null, and `median` holds their average. */
export interface BandStat {
  key: string;
  label: string;
  unit: string;
  mean: number;
  lo: number | null;
  median: number;
  hi: number | null;
  mean_text: string | null;
  lo_text: string | null;
  median_text: string | null;
  hi_text: string | null;
  place: 'above' | 'middle' | 'below' | (string & {}) | null;
  /** The stat's better side and the place's side. */
  better?: 'higher' | 'lower' | null;
  side?: 'better' | 'worse' | null;
}

/** Api.progress `band_position`; null: no block. */
export interface BandPosition {
  ok?: boolean;
  target?: TargetRankInfo | null;
  /** "ready", "none" (no analysed game in the range), "no_band" (no baseline of the band). */
  state: string;
  band: string | null;
  /** The band cell's replay count when it is under 500 (the page shows "N replays" beside its band values). */
  replays?: number | null;
  mode: string;
  games: number;
  above: number;
  middle: number;
  below: number;
  total: number;
  /** The first `lead` stats show; the rest behind "Show all N stats". */
  lead: number;
  stats: BandStat[];
  words: Record<string, string>;
}

/** One row of the Progress trend lists (progress.moving), stored units: shown through `info`. */
export interface ProgressMovingRow {
  key: string;
  /** The full name and the tile name (stat_list.full_name, short_name). */
  label: string;
  short: string;
  info: StatInfo;
  /** The mean of the last 10 games, of the 10 before them, their difference, the picked or own rank's median (your
   * lobbies: their average). */
  now: number;
  before: number;
  change: number;
  base: number;
  /** The stat's better side (stat_list.better_side); the change takes green toward it, red away from it,
   * primary white with none. */
  better?: 'higher' | 'lower' | null;
  n: number;
  /** The change of the distance to `base` in own middle-half widths (> 0 toward, < 0 away). */
  move: number;
}

/** Api.progress `moving`: the two trend lists; null: no block. */
export interface ProgressMoving {
  /** "ready"; "no_rank" (no rank reading); "no_band" (no numbers for the ranks); "few" (under `least` games). */
  state: 'ready' | 'no_rank' | 'no_band' | 'few' | (string & {});
  mode: string;
  own: string | null;
  own_label: string | null;
  base_band: string | null;
  /** The baseline rank's name ("SSL"): the page's rank (the picked one, else the owner's own). */
  base_label: string | null;
  top: boolean;
  games: number;
  last: number;
  least: number;
  away: ProgressMovingRow[];
  toward: ProgressMovingRow[];
}

/** Api.session (session_data.py session_detail): everything the Session page reads. */
export interface SessionPage extends SessionDetail {
  /** "This session and your usual"; null or absent: no card. */
  usual?: SessionUsual | null;
  /** "playing", "closing" (Rocket League closed, the run not yet ended by the engine), "fetching", "analysing",
   * "ready", "error". */
  state?: string;
  started_at?: string | null;
  ended_at?: string | null;
  /** "20:42 to 21:36" or "8:42 PM to 9:36 PM" (the Windows form). */
  span?: string | null;
  /** The run's day alone, "Wed 25 Nov" or "Wed, Nov 25" (session_data.py _session_day): no page cuts it out
   * of `date`. */
  day?: string | null;
  progress?: SessionProgress | null;
  /** The match strip while the run closes; null: no match known, no replay to come, or the run does not close. */
  strip?: SessionStrip | null;
  /** The strip's count, also when no strip shows (session_strip.py progress_of); null while the run plays. */
  replays?: {read: number; total: number} | null;
  /** While the run plays; null: too few replays wait, or the count is not known. */
  waiting?: ReplayCount | null;
  cards?: SessionCard[] | null;
  band_label?: string | null;
  history_note?: string | null;
  /** Set with `ok: false`. */
  error?: string;
}

/** One run in Api.sessions (app.py), newest first. */
export interface SessionListItem {
  id: number;
  state: string;
  [key: string]: unknown;
}

/** One exact rank step (I, II, III) of a ProgressBand. */
export interface ProgressBandStep {
  key: string;
  step: string;
  label: string;
  replays: number | null;
  dates?: {from?: string | null; to?: string | null} | null;
  numbers: boolean;
}

/** One rank of the Progress compare row (progress.compare_bands), in ladder order. */
export interface ProgressBand {
  key: string;
  /** The engine's rank name ("Grand Champion"). */
  label: string;
  /** The shipped cell's replay count, only when it is under 500 ("N replays" beside the picked rank). */
  replays: number | null;
  /** First and last replay dates of this cell. */
  dates?: {from?: string | null; to?: string | null} | null;
  /** False: no numbers for this rank and playlist (under 50 replays or no cell): the segment is off. */
  numbers: boolean;
  /** Exact steps (I, II, III) for Gold..Grand Champion in 2v2 and 3v3. */
  steps?: ProgressBandStep[];
}

/** The Rank card's "Top X%" line (progress.rank_top). */
export interface ProgressTop {
  /** The share in percent (1.355 is 1.355 %). */
  share: number;
  /** True at or over the top tier's floor: "Top < 0.054%". */
  floor: boolean;
  /** The share's digits (rank_percentile.share_text): "1.4", "0.22", "0.054". */
  text: string;
  /** The season of the rank table ("by the season 24 rank table"). */
  season: number | null;
}

/** Api.progress(playlist, range, band) (backpost/progress.py): one playlist's history over one range. */
export interface ProgressReply {
  ok?: boolean;
  playlist: string;
  /** "last20", "30d", "90d" or "all". */
  range: string;
  ranges?: string[];
  /** True while the playlist holds fewer than 5 games; `need` more games fill the page. */
  empty?: boolean;
  need?: number;
  total_games?: number;
  games?: number;
  with_replay?: number;
  /** Local dates "YYYY-MM-DD" of the range's first and last game. */
  first?: string | null;
  last?: string | null;
  sessions?: number;
  rank?: {value: number | null; label: string | null; readings: number; first: number | null;
    /** Local date "YYYY-MM-DD" of the first reading at or after a season start, or the first reading when it starts
     * after the range's first game, else null. */
    since?: string | null; delta: number | null;
    /** [epoch ms, MMR], oldest first. */
    series: [number, number][];
    /** Epoch ms of the newest ranked season start inside the range (unit of series times); null or absent: none. */
    season_start?: number | null;
    /** The season that starts at season_start, independent of the percentile table's season. */
    season?: number | null;
    /** Season of the first plotted reading, or null if it predates the calendar or there is no boundary. */
    first_season?: number | null;
    /** The share of the playlist's players at or above the newest reading; null or absent: no line. */
    top?: ProgressTop | null};
  /** The shown MMR at each queue start, from the game's own Launch.log (backpost/launchlog.py). */
  mmr_log?: {value: number | null; readings: number; delta: number | null; series: [number, number][]; bands?: RankBand[] | null};
  /** `rolling` is the win rate of the last `window` games at each game, `rolling_at` its epoch ms, `rolling_n`
   * its length before thinning, `rolling_keep` the indexes kept beside the even pick (progress._thin). */
  record?: {wins: number; losses: number; rate: number | null; rolling: number[]; rolling_at?: number[]; rolling_n?: number | null; rolling_keep?: number[]; window?: number};
  activity?: {unit: 'day' | 'week' | 'month' | (string & {}); buckets: {start: string; games: number; wins: number}[]};
  /** "You and <band>" for the page's playlist and range (session_data.py _progress_views). */
  band_position?: BandPosition | null;
  /** The two trend lists (progress.moving). */
  moving?: ProgressMoving | null;
  /** The picked rank band (null: the default), the own rank's band (null: no rank reading), the band in use
   * (null: the playlist has no band numbers) and the compare row's eight ranks ([] for a playlist with none). */
  band?: string | null;
  own_band?: string | null;
  compare?: string | null;
  bands?: ProgressBand[];
  /** "Your lobbies"; null or absent: no such button. */
  lobbies?: LobbyChoice | null;
  /** The kept stats the newest match holds while more can come, 0 too (progress._stats_wait); null or absent: no wait. */
  stats_wait?: number | null;
}

/** The Share ranked replays row (backpost/replay_share.py status): the engine words `text`. */
export interface ReplayShare {
  state: 'off' | 'on' | 'limit' | 'refused';
  text: string;
}

/** Api.replays_share_on and replays_share_off: the row after the change, or why it was not saved. */
export interface ReplayShareReply {
  ok: boolean;
  message?: string;
  share?: ReplayShare;
}

/** Api.replays_status: the rest of the answer, read by Settings. */
export interface ReplaysDetail extends ReplaysStatus {
  /** Null when the engine could not read the share file this time. */
  share?: ReplayShare | null;
  /** The replay source in words ("Built-in replay fetch (signed in to Epic)"). */
  source?: string;
  fetching?: boolean;
  fetch_message?: string;
  last_fetch?: {time: string; count: number; failed?: number; error?: string | null; table?: string | null} | null;
  /** The Epic sign-in is not an account config.yaml holds (Api._account_warning); Settings' Replay download card
   * shows the line. */
  account_warning?: string | null;
}

/** Api.replays_sign_in: the device code to type on Epic's page, or why the sign-in did not start. */
export interface SignInReply {
  ok: boolean;
  /** False when Epic's page did not open in a browser. */
  opened?: boolean;
  user_code?: string;
  url?: string;
  expires_in?: number;
  message?: string;
}

/** Api.replays_browser_sign_in: Epic's login page opened in the default browser. */
export interface BrowserSignInReply {
  ok: boolean;
  opened?: boolean;
  url?: string;
}

/** Api.replays_sign_in_code: `fallback` true when the browser way itself failed (offer the other way). */
export interface CodeSignInReply {
  status: 'done' | 'error' | (string & {});
  display_name?: string;
  message?: string;
  fallback?: boolean;
}

/** Api.replays_sign_in_poll. */
export interface SignInPoll {
  status: 'pending' | 'done' | 'expired' | 'error' | (string & {});
  message?: string;
}

/** With and Vs records scope on the lobby card (config lobby_records). */
export type LobbyRecords = 'all_time' | 'session' | 'hidden';

/** Where downloaded replays are saved (config replay_download_folder). */
export type ReplayDownloadFolder = 'game' | 'backpost';

/** Settings choices for Save downloaded replays in ("custom" uses config replay_download_dir). */
export type ReplayDownloadChoice = ReplayDownloadFolder | 'custom';

/** Chosen replay download folder status from Api.settings (backpost/app.py). */
export interface ReplayDownloadInfo {
  path: string;
  exists: boolean;
}

/** The form of Api.settings (app_settings.FORM_KEYS and app.py APPEARANCE_KEYS). */
export interface SettingsForm {
  demos_dir?: string;
  backup_dir?: string;
  /** The nightly backup and the copy after Rocket League closes (resolved: an owner with copies is on). */
  backup?: boolean;
  overlay?: boolean;
  /** Esc pauses Free Play when the report opens (config pause_rl_on_sheet, on by default). */
  pause_rl_on_sheet?: boolean;
  /** Window display size: "auto" for Auto-size, or an integer percent 50 to 200 in steps of 10. */
  display_scale?: 'auto' | number;
  /** Bring the app window to the front when Rocket League closes (config show_session_on_close, on by default). */
  show_session_on_close?: boolean;
  /** Where downloaded replays are written: "game" (default) or "backpost". */
  replay_download_folder?: ReplayDownloadFolder;
  /** Another folder for downloaded replays (config replay_download_dir); "" when unset. */
  replay_download_dir?: string;
  /** The lobby at the start of a ranked match (config lobby_overlay, on by default). */
  lobby_overlay?: boolean;
  /** The lobby hides at the first kickoff (on by default). */
  lobby_hide_at_kickoff?: boolean;
  /** With and Vs records on the lobby card: "all_time" (default), "session" or "hidden". */
  lobby_records?: LobbyRecords;
  /** The lobby's controller button: "off" (the default), "l3", "r3" or "back". */
  lobby_pad?: string;
  /** The report sheet's controller button, the same choices (default "off"). */
  sheet_pad?: string;
  /** The whole Journal (the tab, Setup's row, the reminders); on by default. */
  journal_enabled?: boolean;
  /** The journal notice over the game and the not-complete marks; on by default. */
  journal_reminders?: boolean;
}

/** Replay folder resolution from Api.settings (backpost/app.py). */
export interface ReplayFolderInfo {
  path: string;
  exists: boolean;
  configured: boolean;
}

/** Release notes for the running version from Api.settings (backpost/whats_new.py). */
export interface WhatsNewInfo {
  version: string;
  items: string[];
}

/** Reply from native folder pickers choose_backup_folder / choose_replay_folder. */
export interface FolderPickReply {
  ok: boolean;
  changed?: boolean;
  path?: string;
  message?: string;
  /** After a change of the backup folder: the copies that stay in the earlier one, as a sentence. */
  earlier?: string;
  after_match?: boolean;
  data_change?: DataChange;
}

/** One backup copy in the backup folder (backup.copies_info). */
export interface BackupCopyInfo {
  name: string;
  time: string;
  size_bytes: number;
  size: string;
  parts: string[];
}

/** Read-only backup facts from the engine (backup.copies_info). */
export interface BackupInfo {
  /** The backup folder; "" while none is chosen. */
  folder: string;
  /** What the player reads about that folder, or about choosing one. */
  line: string;
  /** No copy can be made now: the folder is gone, or backup is on with no folder. */
  warn: boolean;
  task_time: string;
  task_hour_short: string;
  catch_up_hours: number;
  copies: BackupCopyInfo[];
  /** Count of this PC's complete non-future copies that the Restore page lists (metadata-only). */
  total_copies?: number;
  /** Count of the copies that another PC or data folder made; the Restore page lists them too. */
  other_copies?: number;
  /** Those of `other_copies` that are in the backup folder itself. */
  other_copies_here?: number;
  /** Formatted weekday, date and clock of the newest complete copy, or empty when none exist. */
  newest_day_time?: string;
}

/** Where a copy to restore is: the backup folder or an old OneDrive place, the folder looked in, or the data folder's
 * own copy from before a restore. */
export type RestoreKind = 'backup' | 'folder' | 'safety';

/** Match and Journal counts read from a database (restore.db_counts). */
export interface RestoreCounts {
  matches: number;
  journal: number;
}

/** One backup copy row shown on the Restore a backup page (restore.list_copies). */
export interface RestoreCopy {
  id: string;
  /** "folder": a copy of the folder that the player looked in (Api.restore_look_in). */
  kind: 'backup' | 'folder';
  time: string;
  matches: number | null;
  journal: number | null;
  size_bytes: number;
  size: string;
  readable: boolean;
  /** Another PC or another data folder made it. */
  other?: boolean;
  /** Where it is, when that is not the backup folder; else "". */
  folder?: string;
}

/** Api.restore_list and Api.restore_look_in (backpost/app.py -> backpost/restore.py list_copies). */
export interface RestoreListReply {
  ok: boolean;
  /** Only restore_look_in: false after a cancelled folder window; `copies` is then absent. */
  changed?: boolean;
  message?: string;
  folder: string;
  data_change?: DataChange;
  current: {
    matches: number | null;
    journal: number | null;
    readable: boolean;
    /** It fails its check (its counts can still be readable): its kept copy cannot be restored. */
    damaged: boolean;
  };
  copies: RestoreCopy[];
  /** The folder of restore_look_in and how many copies it holds; null when none was picked. */
  looked_in?: {folder: string; copies: number} | null;
}

/** Api.restore_backup (backpost/app.py -> backpost/restore.py execute_restore). */
export interface RestoreBackupReply {
  ok: boolean;
  message?: string;
  kind?: RestoreKind;
  restored_id?: string;
  restored_time?: string;
  restored?: RestoreCounts;
  previous?: RestoreCounts | null;
  safety_id?: string;
  /** False when the kept copy cannot be restored: the data before was damaged. */
  can_undo?: boolean;
  /** With `ok` false: the restore did not finish, and the next start puts the data back. */
  changed?: boolean;
  /** The number after a restore that changed the data; a refusal after a folder change brings the folder's number. */
  data_change?: DataChange;
}

/** Api.settings (backpost/app.py). `form` is null and `error` set when config.yaml does not load. */
export interface SettingsReply {
  data_change?: DataChange;
  form: SettingsForm | null;
  error: string | null;
  path?: string;
  /** Read-only backup schedule constants and existing copies for the Backup hover panels. */
  backup_info?: BackupInfo | null;
  /** Replay folder path and whether it exists on disk. */
  replay_folder?: ReplayFolderInfo | null;
  /** Custom replay download folder path and whether it exists on disk; null when unset. */
  replay_download_info?: ReplayDownloadInfo | null;
  /** The six shortcut slots as the engine holds them (Settings' Shortcuts card reads only these and
   * `defaults`). */
  slots?: Record<BindingSlot, BindingSlotReply>;
  /** Each slot's default value; null: not set by default (the controller slots). */
  defaults?: Record<BindingSlot, string | null>;
  /** The release version for the version line ("0.1.1"; a dev run: the git short sha); null when
   * it cannot be read. */
  version?: string | null;
  /** Local release notes for the running version; null when unavailable. */
  whats_new?: WhatsNewInfo | null;
  /** What Setup's "Not now" dismissed ("controller": the Optional card, "backup": the Backup folder check). */
  setup_offers_dismissed?: string[];
  /** True while the engine has a support address (app.SUPPORT_URL): Help draws its Support link only then. */
  support?: boolean;
  /** Replay download state as reported by Api.settings ("off" | "on" | "expired"). */
  replay_download?: ReplayDownloadState;
}

/** Api.save_settings. `field` names the form key at fault when the engine knows it. No
 * restart flag; a change that needs it restarts watching by itself (after the match while one is live), and
 * `message` says so ("Saved." or "Saved. It applies when this match ends."). `after_match` (true only then): a live
 * match holds the restart, so the row shows `message`. */
export interface SaveReply {
  ok: boolean;
  message?: string;
  after_match?: boolean;
  field?: string;
}

/** The shortcut slots: three key or mouse button slots and three controller button slots. */
export type BindingSlot = 'toggle' | 'report' | 'lobby' | 'sheet_pad' | 'report_pad' | 'lobby_pad';
/** `refused` comes only in an Api.apply_bindings answer. */
export type BindingState = 'refused' | 'not_set' | 'working' | 'saved' | 'taken';
/** One slot: `value` a chord ("ctrl+shift+f8"), a mouse button ("mouse4"), a controller button ("l3") or null (not
 * set); `reason` the engine's sentence for `saved`, `taken` and `refused`. */
export interface BindingSlotReply {
  state: BindingState;
  reason: string | null;
  value: string | null;
  label: string;
}
/** Api.apply_bindings. All or nothing: `ok` false saved nothing; a refused slot says why. */
export interface BindingsReply {
  ok: boolean;
  slots: Record<BindingSlot, BindingSlotReply>;
}

/** Api.startup and Api.set_startup. `available` is false outside the installed app: the row has no switch then.
 * `enabled` is false while Windows itself keeps the shortcut off. `note` is the line under the name, as the engine
 * words it (empty: none). */
export interface StartupReply {
  available?: boolean;
  enabled?: boolean;
  note?: string;
  ok?: boolean;
  message?: string;
}

/** Api.copy_diagnostics. `path` is the zip in Downloads (empty when none was saved), `text` the line to
 *  show. `ok` is false too for a saved zip that can still show player names: it is not on the clipboard. */
export interface DiagnosticsReply {
  ok: boolean;
  path: string;
  text: string;
}

/** Api.check_updates (backpost/app.py): manual update check from Settings > Help. */
export interface CheckUpdatesReply {
  ok: boolean;
  state: 'dev' | 'none' | 'ready' | 'up_to_date' | 'error' | (string & {});
  message: string;
  version?: string | null;
}

/** The part of window.pywebview.api the first surfaces call. Every call returns a promise (pywebview). */
export interface Api {
  latest_report(): Promise<LatestReport>;
  status(): Promise<Status>;
  matches(before?: string | null, limit?: number | null): Promise<MatchList>;
  /** `band` is a rank slug ("platinum"); null or absent: your own rank. */
  match(gameId: number, band?: string | null): Promise<MatchDetail | ApiError>;
  /** Every stored stat of one match (the Match page's All stats tab). */
  match_stats(gameId: number, band?: string | null): Promise<MatchStats | ApiError>;
  sessions(): Promise<{ok: boolean; sessions?: SessionListItem[]}>;
  /** `band`: rank key or {mode: rank key} map. `follow`: the Session page shows the run now, so its strip reads the engine's status too. */
  session(sessionId: number, band?: string | Record<string, string> | null, sort?: string | null, follow?: boolean): Promise<SessionPage | ApiError>;
  session_progress(sessionId: number): Promise<SessionProgressReply | ApiError>;
  /** The Progress page. `range` is "last20", "30d", "90d" or "all" (anything else answers the 90 days). */
  progress(playlist: string, range: string, band?: string | null): Promise<ProgressReply>;
  /** The Progress page's stat picker. */
  progress_stats(playlist?: string): Promise<ProgressStatList>;
  /** One stored stat of the owner over time. `band` the picked rank band of its strip. */
  progress_trend(playlist: string, range: string, key: string, band?: string | null): Promise<ProgressTrend | ApiError>;
  /** The Setup page. */
  checks(): Promise<ChecksReply>;
  run_checks(): Promise<unknown>;
  stats_api_enable(): Promise<{ok: boolean; text: string}>;
  stats_api_undo(): Promise<{ok: boolean; text: string}>;
  replays_status(): Promise<ReplaysDetail>;
  replays_sign_in(): Promise<SignInReply>;
  replays_sign_in_poll(): Promise<SignInPoll>;
  replays_sign_in_cancel(): Promise<unknown>;
  replays_open_page(): Promise<boolean>;
  /** The browser sign-in (Epic's login page; the player pastes the code Epic shows). */
  replays_browser_sign_in(): Promise<BrowserSignInReply>;
  replays_sign_in_code(text: string): Promise<CodeSignInReply>;
  replays_clipboard_code(): Promise<{code: string}>;
  replays_sign_out(): Promise<{ok: boolean; message?: string}>;
  replays_fetch_now(change?: DataChange): Promise<unknown>;
  /** The yes to "Make your ranked replays public?", with the player's own ballchasing.com upload key. */
  replays_share_on(key: string): Promise<ReplayShareReply>;
  replays_share_off(): Promise<ReplayShareReply>;
  /** The page that shows the player's upload key, in the default browser. */
  replays_share_page(): Promise<{ok: boolean}>;
  copy_diagnostics(): Promise<DiagnosticsReply>;
  /** The Settings page. */
  settings(): Promise<SettingsReply>;
  save_settings(form: SettingsForm, change?: DataChange): Promise<SaveReply>;
  /** Restore a backup page (backpost/restore.py). */
  restore_list(): Promise<RestoreListReply>;
  restore_look_in(): Promise<RestoreListReply>;
  restore_backup(copyId: string, kind?: RestoreKind, change?: DataChange): Promise<RestoreBackupReply>;
  set_target_rank(rank: string, change?: DataChange): Promise<{ok: boolean; target_rank?: string; label?: string; error?: string; data_change?: DataChange}>;
  /** Settings' Shortcuts immediate save: one or more slots (a value, or null: not set), saved all or nothing. */
  apply_bindings(pending: Partial<Record<BindingSlot, string | null>>, change?: DataChange): Promise<BindingsReply>;
  /** Waits up to 10 s for a controller button and gives its name ("r3"); null when none came or a newer call took over. */
  capture_pad(): Promise<string | null>;
  data_folder(): Promise<{path: string; default?: string; configured?: boolean; data_change?: DataChange}>;
  /** `waiting`: the picked folder applies once Rocket League is closed. `superseded`: a newer pick took its place. */
  choose_data_folder(): Promise<{ok: boolean; message?: string; changed?: boolean; path?: string; waiting?: boolean;
    superseded?: boolean; data_change?: DataChange}>;
  choose_backup_folder(turnOn: boolean, change?: DataChange): Promise<FolderPickReply>;
  choose_replay_folder(change?: DataChange): Promise<FolderPickReply>;
  choose_replay_download_folder(change?: DataChange): Promise<FolderPickReply>;
  dismiss_setup_offer(offer: 'controller' | 'backup'): Promise<{ok: boolean; message?: string; dismissed?: string[]}>;
  startup(): Promise<StartupReply>;
  set_startup(on: boolean): Promise<StartupReply>;
  /** The methods the controller called untyped. */
  update_status(): Promise<UpdateStatus>;
  check_updates(): Promise<CheckUpdatesReply>;
  restart_to_update(): Promise<unknown>;
  /** The drawn title bar: "minimize", "maximize" (toggles maximize / restore) or "close" (hide to the tray). */
  window_control(action: 'minimize' | 'maximize' | 'close'): Promise<{maximized: boolean}>;
  /** Home's fault button (Try again / Restart). No pause or resume call. */
  restart(): Promise<boolean>;
  /** Restart beside the chip's "On, overlay stopped": the engine turns its overlay on again and goes on watching. */
  restart_overlay(): Promise<{ok: boolean}>;
  /** The status chip's On/Off button. false: Off (answers when the engine stopped); true: On.
   *  `on` is the switch after the call; ok false only for an argument that is not a boolean. */
  set_on(on: boolean): Promise<{ok: boolean; on: boolean}>;
  /** A database stop state's button or Settings' Logs folder: Explorer shows the data, backup or logs folder. */
  open_folder(which: 'data' | 'backup' | 'logs'): Promise<{ok: boolean; path: string}>;
  /** Settings' Help "Report a bug": opens the GitHub issue chooser in the default browser. */
  open_issues(): Promise<{ok: boolean; url: string}>;
  /** Settings' Help "Support Backpost": the support address in the default browser; ok false while there is none. */
  open_support(): Promise<{ok: boolean; url: string}>;
  /** Settings' "Settings as text" Open: config.yaml in the player's editor (Notepad when Windows has
   * no program for .yaml). */
  open_settings_file(): Promise<{ok: boolean; path: string}>;
  /** The THIRD_PARTY_NOTICES.md the release ships, in the player's editor. */
  open_notices(): Promise<{ok: boolean; path: string}>;
  /** The first-run card's "Got it". */
  first_run_done(): Promise<{ok: boolean}>;
  /** The "Your account" pick list (Setup), first-run pick, and multi-account save. */
  roster(): Promise<RosterReply>;
  pick_account(playerId: string, change?: DataChange): Promise<PickReply>;
  set_accounts(playerIds: string[], change?: DataChange): Promise<PickReply>;
  /** The overlay sheet asks the host to close it (debriefwin js_api); reason "esc", "key", "outside", "blur". */
  page_close(reason: string): Promise<unknown>;
  /** The journal (backpost/app_engine.py JournalApi). Today's entry, the list, the Setup dot. */
  journal_today(): Promise<JournalToday>;
  /** One field of today's entry; null removes the pick. The reply holds the stored entry, also on a fault. */
  journal_save(field: JournalField, value: number | (string | number)[] | null, change?: DataChange):
    Promise<JournalSaveReply>;
  journal_add_name(name: string, change?: DataChange): Promise<JournalNamesReply>;
  journal_rename_name(nameId: number, name: string, change?: DataChange): Promise<JournalNamesReply>;
  journal_remove_name(nameId: number, change?: DataChange): Promise<JournalNamesReply>;
  /** The journal stats over all ranked playlists in `range` ("30d", "90d", "all"); `playlist` only names the reply. */
  journal_stats(playlist: string | null, range: string): Promise<JournalStatsReply>;
  /** One page of the past entries: the page that starts "at" `session`, or the "older" or "newer" one beside it;
   * null: the newest page. Asked only while the list is open. */
  journal_past(session: number | null, way: JournalPastWay): Promise<JournalPastReply>;
  /** Targeted lookup for one live-only match by GUID across the whole history. */
  live_match(guid: string): Promise<{ok: boolean; game_id?: number; row?: MatchRow; session?: string; error?: string}>;
}

// ---- The journal (backpost/journal.py entry, names, stats; backpost/app_engine.py JournalApi)
export type JournalField = 'mood' | 'substances' | 'sleep';

/** journal.entry: one local day. `substances` null (no pick), ["none"] or the name ids (removed ones too). */
export interface JournalEntry {
  day: string;
  mood: number | null;
  substances: (string | number)[] | null;
  sleep: number | null;
  recorded: number;
  state: 'empty' | 'partial' | 'recorded' | (string & {});
  words: string;
  /** The play session's key ("s:<id>"), null for the next session's entry (`day` "next"). */
  session_key?: string | null;
  /** All three fields recorded. */
  complete?: boolean;
  /** Not complete while reminders are on (journal.entry). */
  incomplete?: boolean;
  /** The engine's warning sentence for an entry not complete, else null. */
  note?: string | null;
}

export interface JournalName {
  id: number;
  name: string;
}

export interface JournalToday {
  ok: boolean;
  entry?: JournalEntry;
  names?: JournalName[];
  moods?: string[];
  /** The Setup tab's dot: a day Rocket League ran while today is empty. */
  dot?: boolean;
  /** The last recorded night before today (the stepper's first press), or null. */
  last_sleep?: number | null;
  /** False while the Journal is off (Settings' Journal switch). */
  enabled?: boolean;
  /** Changes when a game the stats table can count comes (journal.games_mark). */
  games_mark?: string;
  code?: string;
  message?: string;
}

export interface JournalSaveReply {
  ok: boolean;
  entry?: JournalEntry | null;
  /** False while the Journal is off. */
  enabled?: boolean;
  code?: string;
  message?: string;
}

export interface JournalNamesReply {
  ok: boolean;
  names?: JournalName[] | null;
  code?: string;
  message?: string;
}

/** One column cell of a stats row: its own game count, the shown text and its look against the average. */
export interface JournalCell {
  games: number;
  mean: number | null;
  text: string | null;
  /** "hidden" (count-only row), "count" (under 5 games: the count shows), "muted", "plain", "above", "below". */
  look: string;
  arrow: 'up' | 'down' | null;
  colour: 'pr' | 'dg' | null;
}

export interface JournalRow {
  label: string;
  key: string | number | null;
  games: number;
  days: number;
  tier: 'count' | 'few' | 'full' | (string & {});
  cells: Record<string, JournalCell>;
}

export interface JournalStatsReply {
  ok: boolean;
  playlist?: number | null;
  range?: string;
  games_in_range?: number;
  /** The games with a complete entry, and the other games of the range. */
  games?: number;
  games_no_entry?: number;
  /** The row over every game with a complete entry, each game once. */
  base?: JournalRow;
  groups?: {mood: JournalRow[]; substances: JournalRow[]; sleep: JournalRow[]};
  sides?: Record<string, string | null>;
  /** JournalToday's games_mark as this answer was read. */
  games_mark?: string;
  code?: string;
  message?: string;
}

export type JournalPastWay = 'at' | 'older' | 'newer';

/** journal.past: the entry of one closed play session and its ranked games. */
export interface JournalPastRow {
  /** The session's id (rl_sessions), as api.session takes it. */
  session: number;
  /** The session's local start, ISO with its offset. */
  started_at: string;
  mood: number | null;
  sleep: number | null;
  /** The names (removed ones too), [] for the "None" pick, null for no pick. */
  substances: string[] | null;
  /** All three fields recorded: the stats table counts its games. */
  complete: boolean;
  games: number;
  wins: number;
  losses: number;
  /** The games whose rating change is known, and their sum ("+20"); null when none is. */
  mmr_games: number;
  mmr_text: string | null;
}

export interface JournalPastReply {
  ok: boolean;
  rows?: JournalPastRow[];
  /** A page lies on that side. */
  newer?: boolean;
  older?: boolean;
  enabled?: boolean;
  /** JournalToday's games_mark as this answer was read. */
  games_mark?: string;
  code?: string;
  message?: string;
}

/** window.backpostUi, set by mount.ts after DOMContentLoaded. The old page script asks it before it draws a surface. */
export interface BackpostUi {
  /** True when the surface is registered and an element [data-ui-surface="<id>"] is in the document. */
  owns(id: string): boolean;
  /** Mounts the surface on the first call, re-renders it on later calls. False for an id it does not own. */
  update(id: string, props: object): boolean;
  /** Every registered surface id. */
  ids(): string[];
  /** The props last handed to a surface (null before the first); page checks read what the controller hands over. */
  props(id: string): object | null;
}

declare global {
  interface Window {
    pywebview?: {api: Api};
    backpostUi?: BackpostUi;
  }
}

// ---- The one wrapper for every bridge call (the app bundle and the overlay bundle)
// Every call to window.pywebview.api goes through `call` (or `callWith`). The wrapper never throws: it races the call
// with a timer, checks the answer's shape, hands what happened to `settle` (the one rule for every outcome) and
// returns its typed result. A failure is logged to console.error once per method and kind (again only after that
// method answered ok).

/** Why a call gave no data. */
export type FailKind = 'timeout' | 'bridge_missing' | 'error' | 'bad_shape';

/** What a call returns: the data, or why there is none. `message` is for the log, never for the page. */
export type CallResult<T> = {ok: true; data: T} | {ok: false; kind: FailKind; message: string};

/**
 * What happened to one call, before the rule reads it:
 * - `resolved`: the method answered `value`; `shapeOk` is the method's shape check on it (SHAPES; true when the method
 *   has none). The value is not checked beyond that.
 * - `rejected`: the method threw or its promise rejected with `error` (anything: an Error, a string, undefined).
 * - `timer`: the timer of `afterMs` fired before any answer (a later answer is dropped).
 * - `absent`: there is no bridge (window.pywebview.api unset) or it has no function of that name; nothing was called.
 */
export type RawOutcome<T> =
  | {kind: 'resolved'; value: T; shapeOk: boolean}
  | {kind: 'rejected'; error: unknown}
  | {kind: 'timer'; afterMs: number}
  | {kind: 'absent'};

/**
 * The call the outcome belongs to:
 * - `method`: the Api method name ("latest_report").
 * - `elapsedMs`: ms from the call's start to the outcome (performance.now based).
 * - `failuresInRow`: failed results of this method in a row before this call (0 after an ok).
 * - `lastGoodAt`: Date.now() of this method's last ok result in this page; null before the first.
 */
export interface CallContext {
  method: string;
  elapsedMs: number;
  failuresInRow: number;
  lastGoodAt: number | null;
}

// The timeout and error rule. TIMEOUT_MS: how long each method may take before the timer outcome (a key "*"
// for the rest; 0 means no timer). settle: the CallResult of each RawOutcome.
// Contract: settle is pure, never throws, and gives ok only with data of the right shape.
// - Polls answer from a read-only database in well under a second (measured: under 0.9 s, also
//   while a replay parse holds the GIL): 4 s, so a dead engine shows before the next poll.
// - Calls that parse a replay (match: 0.7 to 2 s measured) or build a long view get 30 s.
// - The Epic calls go to the network with a 30 s socket timeout for each step (backpost/epic.py TIMEOUT_S) or wait on
//   its lock: 35 s. An answer can still come later: each caller takes that as a lost answer.
// - The folder dialog waits for the user: no timer (0); the user ends it.
export const TIMEOUT_MS: Readonly<Record<string, number>> = {
  '*': 8000,
  status: 4000, latest_report: 4000, replays_status: 4000, update_status: 4000, window_control: 4000,
  match: 30000, match_stats: 30000, live_match: 30000, session: 30000, sessions: 30000, matches: 30000, progress: 30000,
  capture_pad: 12000,
  progress_stats: 30000, progress_trend: 30000,
  journal_stats: 30000,  // The Progress page's games read again (progress._rows), as progress
  journal_past: 30000,  // The same games, for the sessions of one page
  restore_list: 600000,  // Reads every copy whole: a cloud-only one is downloaded first
  restore_look_in: 0,  // No timer: the folder window waits for the player
  // No timer: it copies and checks the whole data twice and always answers. A lost answer would hide Done and Undo
  restore_backup: 0,
  copy_diagnostics: 60000,  // Reads and redacts up to 25 MB of logs, then waits up to 2 s for the clipboard
  // app_settings.set_startup writes Startup\Backpost.lnk via in-process COM and saves startup.json; the switch shows "Saving…" meanwhile
  set_startup: 35000,
  replays_sign_in: 35000, replays_sign_in_poll: 35000, replays_sign_out: 35000,
  replays_share_on: 15000, replays_share_off: 15000,  // backpost/replay_share.py LOCK_WAIT_S
  // Off answers when the engine has stopped: up to 30 s for its own stop, then the kill and the tree's 5 s waits
  set_on: 45000,
  // The code sign-in makes three Epic calls in a row (launcher token, exchange code, EOS token)
  replays_sign_in_code: 95000,
  // Downloading a Velopack update package (.nupkg) exceeds the 8 s default
  check_updates: 120000,
  choose_data_folder: 0,
  choose_backup_folder: 0,
  choose_replay_folder: 0,
  choose_replay_download_folder: 0,
};
const MESSAGE_MAX = 300;
/** `text` cut to `max` UTF-16 units with "…", never through a surrogate pair. */
function cut(text: string, max: number): string {
  if (text.length <= max) return text;
  const end = /[\uD800-\uDBFF]/.test(text.charAt(max - 1)) ? max - 1 : max;
  return text.slice(0, end) + '…';
}
export function settle<T>(outcome: RawOutcome<T>, ctx: CallContext): CallResult<T> {
  const fail = (kind: FailKind, text: string): CallResult<T> => {
    let method = '?';
    let nth = 1;
    try {
      if (ctx && typeof ctx.method === 'string') method = cut(ctx.method, 60);
      if (ctx && Number.isFinite(ctx.failuresInRow) && ctx.failuresInRow > 0) nth = Math.floor(ctx.failuresInRow) + 1;
    } catch {
      /* a hostile ctx changes the log text only */
    }
    const message = `${method}: ${cut(text, MESSAGE_MAX)}${nth > 1 ? ` (failure ${nth} in a row)` : ''}`;
    return {ok: false, kind, message: cut(message, MESSAGE_MAX)};
  };
  // Always a string: an Error's message or name may be any value, and its toString may throw.
  const textOf = (error: unknown): string => {
    try {
      let text: unknown;
      if (error instanceof Error) text = error.message || error.name || 'Error';
      else if (typeof error === 'string') text = error || 'empty error text';
      else if (error === undefined || error === null) text = `rejected with ${String(error)}`;
      else {
        const own = (error as {message?: unknown}).message;
        text = typeof own === 'string' && own ? own : error;
      }
      return typeof text === 'string' ? text : String(text);
    } catch {
      return 'an error that has no readable text';
    }
  };
  try {
    if (!outcome || typeof outcome !== 'object') return fail('error', 'the call gave no outcome');
    switch (outcome.kind) {
      case 'absent':
        return fail('bridge_missing', 'no bridge, or the bridge has no such method');
      case 'timer':
        return fail('timeout', `no answer after ${Number.isFinite(outcome.afterMs) ? outcome.afterMs : '?'} ms`);
      case 'rejected':
        return fail('error', textOf(outcome.error));
      case 'resolved': {
        if (outcome.shapeOk !== true) {
          const v: unknown = outcome.value;
          const got = v === null ? 'null' : Array.isArray(v) ? 'an array' : typeof v;
          return fail('bad_shape', `the answer is ${got}, not the object the page reads`);
        }
        return {ok: true, data: outcome.value};
      }
      default:
        return fail('error', 'an outcome kind the rule does not know');
    }
  } catch (error) {
    return fail('error', `settle: ${textOf(error)}`);
  }
}

const isObject = (v: unknown): boolean => typeof v === 'object' && v !== null && !Array.isArray(v);

/** The shape each method's answer must have: a plain object for every method whose answer the page reads. */
const SHAPES: Partial<Record<keyof Api, (v: unknown) => boolean>> = {
  latest_report: isObject, status: isObject, matches: isObject, match: isObject, match_stats: isObject, sessions: isObject, session: isObject,
  progress: isObject, progress_stats: isObject, progress_trend: isObject, checks: isObject, stats_api_enable: isObject, stats_api_undo: isObject, replays_status: isObject, update_status: isObject, settings: isObject,
  data_folder: isObject, startup: isObject, set_startup: isObject,
  save_settings: isObject, set_target_rank: isObject, apply_bindings: isObject,
  restore_list: isObject, restore_look_in: isObject, restore_backup: isObject,
  choose_data_folder: isObject, choose_backup_folder: isObject, choose_replay_folder: isObject,
  choose_replay_download_folder: isObject,
  dismiss_setup_offer: isObject,
  replays_sign_in: isObject, replays_sign_in_poll: isObject, replays_sign_out: isObject,
  replays_browser_sign_in: isObject, replays_sign_in_code: isObject, replays_clipboard_code: isObject,
  replays_share_on: isObject, replays_share_off: isObject, replays_share_page: isObject,
  window_control: isObject, first_run_done: isObject, roster: isObject, pick_account: isObject, set_accounts: isObject,
  copy_diagnostics: isObject,
  open_folder: isObject, open_settings_file: isObject, open_notices: isObject, open_issues: isObject, open_support: isObject,
  check_updates: isObject,
  set_on: isObject, restart_overlay: isObject,
  journal_today: isObject, journal_save: isObject, journal_add_name: isObject, journal_rename_name: isObject,
  journal_remove_name: isObject, journal_stats: isObject, journal_past: isObject,
};

/** Per method: failed results in a row and the last ok time (the CallContext fields). */
const RUNS = new Map<string, {fails: number; lastGoodAt: number | null}>();
/** "method:kind" pairs already logged; a method's pairs clear at its next ok result. */
const LOGGED = new Set<string>();

export interface CallOptions {
  /** Overrides TIMEOUT_MS for this call (tests). */
  timeoutMs?: number;
  /** False: no console.error line for this call's failure (the overlay's page_close, which may run without a bridge). */
  log?: boolean;
}

type Answer<K extends keyof Api> = Awaited<ReturnType<Api[K]>>;

/** True once pywebview has set the bridge. */
export function bridgeUp(): boolean {
  return !!(window.pywebview && window.pywebview.api);
}

/** The timer of a call in ms, null for none. A TIMEOUT_MS entry of 0 is kept (`??`): no timer. Own keys only, so a
 * name such as "constructor" never reads Object.prototype. */
export function timeoutOf(name: string, opts: CallOptions = {}): number | null {
  const own = (key: string): number | undefined =>
    Object.prototype.hasOwnProperty.call(TIMEOUT_MS, key) ? TIMEOUT_MS[key] : undefined;
  const ms = opts.timeoutMs ?? own(name) ?? own('*');
  return typeof ms === 'number' && ms > 0 && Number.isFinite(ms) ? ms : null;
}

function outcomeOf<K extends keyof Api>(name: K, args: unknown[], ms: number | null): Promise<RawOutcome<Answer<K>>> {
  const api = window.pywebview && window.pywebview.api;
  const fn = api ? (api as unknown as Record<string, unknown>)[name] : undefined;
  if (typeof fn !== 'function') return Promise.resolve({kind: 'absent'});
  return new Promise(resolve => {
    let done = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const end = (o: RawOutcome<Answer<K>>): void => {
      if (done) return;
      done = true;
      if (timer !== undefined) clearTimeout(timer);
      resolve(o);
    };
    let answer: Promise<unknown>;
    try {
      answer = Promise.resolve((fn as (...a: unknown[]) => unknown).apply(api, args));
    } catch (error) {
      answer = Promise.reject(error);
    }
    if (ms !== null) timer = setTimeout(() => end({kind: 'timer', afterMs: ms}), ms);
    answer.then(
      value => {
        const shape = SHAPES[name];
        end({kind: 'resolved', value: value as Answer<K>, shapeOk: shape ? shape(value) : true});
      },
      error => end({kind: 'rejected', error}),
    );
  });
}

/** Calls one bridge method with options: `callWith({log: false}, 'page_close', 'esc')`. Never throws. */
export async function callWith<K extends keyof Api>(
  opts: CallOptions,
  name: K,
  ...args: Parameters<Api[K]>
): Promise<CallResult<Answer<K>>> {
  const t0 = performance.now();
  const run = RUNS.get(name) ?? {fails: 0, lastGoodAt: null};
  RUNS.set(name, run);
  let result: CallResult<Answer<K>>;
  try {
    const outcome = await outcomeOf(name, args, timeoutOf(name, opts));
    const ctx: CallContext = {method: name, elapsedMs: performance.now() - t0, failuresInRow: run.fails, lastGoodAt: run.lastGoodAt};
    result = settle(outcome, ctx);
    if (!result || typeof result.ok !== 'boolean') throw new Error('settle gave no result');
  } catch (error) {
    result = {ok: false, kind: 'error', message: `wrapper: ${error instanceof Error ? error.message : String(error)}`};
  }
  if (result.ok) {
    run.fails = 0;
    run.lastGoodAt = Date.now();
    for (const key of [...LOGGED]) if (key.startsWith(name + ':')) LOGGED.delete(key);
  } else {
    run.fails += 1;
    const key = `${name}:${result.kind}`;
    if (opts.log !== false && !LOGGED.has(key)) {
      LOGGED.add(key);
      console.error(`bridge ${name}: ${result.kind}: ${result.message}`);
    }
  }
  return result;
}

/** Calls one bridge method: `const r = await call('match', 12); if (r.ok) use(r.data)`. Never throws. */
export function call<K extends keyof Api>(name: K, ...args: Parameters<Api[K]>): Promise<CallResult<Answer<K>>> {
  return callWith({}, name, ...args);
}
