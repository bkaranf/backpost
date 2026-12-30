// The Progress page: one playlist's sessions from api.progress(playlist, range), the stat list and the trend.
/* eslint-disable @typescript-eslint/no-explicit-any */
import {bridgeUp, replayDownloadOf} from '../bridge';
import {ask, fault, need, pageHidden, SH, update} from './core';
import {drawSession, HS, latestResult, MX, openMatch, pickTargetRank, SX, targetError} from './controller';

type A = any;

// The fault this guards against ("none of the stats change ... using any of the buttons", then "Couldn't load
// progress."): each click asked the engine again while the earlier answers were still on their way. pywebview runs
// each call on a thread of its own and the engine answers many reads at once far slower than one by one (22 calls in
// flight: 23 to 30 s each measured), so the page kept the old answer while the buttons moved, and the 30 s
// timer (bridge.ts TIMEOUT_MS) then drew the error card. Now each of the page's three reads (the page, the stat list, a
// trend) has at most one call in flight: a click while one waits only changes what the page wants; the answer to an
// older wish is dropped and the newest wish is asked when it lands.
// The page opens on 90 days, the range it shows selected (Progress.tsx DEFAULT_RANGE) and the engine's default.
// `game` changes when a playlist's cache is dropped (dropProgressCache), an open page reloads for a match or stat revision (loadProgress(true)), or late stat rows of the newest match come (askProgress); an
// answer to a call sent before the last change is dropped and asked again, like one for a playlist or range left.
// `bands` the rank band picked for each playlist (none: the default, the own rank), kept for the app's life as the
// playlist and the range are; `own` the own rank's band each playlist's last answer named, so the compare row shows its
// tag and its default at once on a later visit; `source` counts the accounts and data folders the page has shown
// (dropProgress); `bandLoad`: the load in flight is a band pick (the page does not dim:
// only the parts that follow the pick, Progress.tsx pg-band-busy). The band is part of each wish and each trend key.
// `wait`: what each playlist's newest match still waits for: the last answer's stats_wait as text ('': nothing),
// NEW_MATCH from a match or stored-stat revision change to the page's answer, or NOT_READ when that answer failed. While it is set the 5 s
// poll asks the page again.
const NEW_MATCH = 'new match', NOT_READ = 'not read';
const PG_RANGES = ['last20', '30d', '90d', 'all'] as const;
// The other ranges are asked 3 s after the page's last answer, once the user stops clicking: a call asked
// sooner competes with the next click's call on the engine and lands after it.
const PREFETCH_DELAY_MS = 3000;
export const PG: A = {playlist: null, range: '90d', flying: '', data: undefined, busy: false, kept: false, game: 0, source: 0,
  bands: {} as Record<string, string>, own: {} as Record<string, string | null>, bandLoad: false,
  wait: {} as Record<string, string>, forceList: {} as Record<string, boolean>,
  cache: new Map<string, A>(), bgQueue: [] as {pl: string; range: string; band: string | null; key: string}[],
  bgTimer: 0 as ReturnType<typeof setTimeout> | 0, bgFlying: ''};
export const pgPlaylist = (): string => PG.playlist || pgDefault();
const pgBand = (): string | null => PG.bands[pgPlaylist()] || null;
const pgKey = (pl: string, range: string, band: string | null): string => `${pl}|${range}|${band || ''}`;
const pgWish = (): string => pgKey(pgPlaylist(), PG.range, pgBand());
function pgDefault(): string {  // the playlist of the newest game, else 2v2
  const latest = latestResult && latestResult.latest, mode = latest ? String(latest.mode || latest.playlist || '') : '';
  const m = /\b(1v1|2v2|3v3)\b/.exec(mode);
  return m ? m[1]! : '2v2';
}
function takeProgressData(key: string, d: A): void {
  if (!d || d.ok === false) return;
  PG.cache.set(key, d);
  if (typeof d.playlist === 'string') {
    if ('own_band' in d) PG.own[d.playlist] = d.own_band || null;
  }
}
export function dropProgressCache(playlist?: string | null): void {
  PG.game++;  // a call sent before the new game or its late rows is stale: it cannot put an old answer back in the cache
  clearTimeout(PG.bgTimer);
  PG.bgTimer = 0;
  PG.bgQueue = [];
  // Only the player's rank can change with a match. Keep the player's comparison.
  if (playlist) delete PG.own[playlist]; else PG.own = {};
  if (!playlist) {
    PG.cache.clear();
    PT.lists.clear();
    PTC.cache.clear();
    PTC.got.clear();
    PTC.asking.clear();
    return;
  }
  const prefix = `${playlist}|`;
  for (const k of [...PG.cache.keys()]) if (k.startsWith(prefix)) PG.cache.delete(k);
  for (const k of [...PTC.cache.keys()]) if (k.startsWith(prefix)) PTC.cache.delete(k);
  PT.lists.delete(playlist);
  if (PTC.for.startsWith(prefix)) { PTC.got.clear(); PTC.asking.clear(); }
}
// The answers come from another account or data folder now: Progress starts over, and no answer on its way is drawn.
export function dropProgress(): void {
  dropProgressCache();
  PG.source++;
  PG.wait = {};
  PG.forceList = {};
  ++PT.seq;
  Object.assign(PG, {data: undefined, busy: false, kept: false, bandLoad: false});
  Object.assign(PT, {list: undefined, listFor: '', trend: undefined, busy: false, held: null});
  SX.own = {};
}
// A click on a rank of the compare row: the own rank (null) clears the pick. The page asks again at once; the
// pick shows at the click (the row reads PG.bands), never after the answer.
function pickBand(band: string | null): void {
  const pl = pgPlaylist();
  const next = band && band !== PG.own[pl] ? band : null;
  if ((PG.bands[pl] || null) === next) return;
  delete SX.own[pl];
  if (next) PG.bands[pl] = next; else delete PG.bands[pl];
  // a band pick while a playlist, range or retry load is in flight joins that load (its switch and its boxes stay):
  // only a load that is a band pick from its start takes the band pick's look
  PG.bandLoad = !PG.busy || PG.bandLoad;
  drawSession();
  loadProgress();
}
// The stat trend: the picker's list (api.progress_stats, asked at each visit and new game) and one stat's trend
// (api.progress_trend) for the page's playlist and range; the picked key stays for the app's life.
// The list follows the page's playlist (its stats and game counts are that playlist's): `listFor` is the playlist
// it was asked for; a new playlist asks it again and keeps the old list on screen until the answer lands.
// `listQuiet`: the list call in flight is a quiet one (no normal load waits for it); `held`: a new user's first
// list with stats, kept off the screen ("No stats yet" stays) until its trend answer is in.
export const PT: A = {list: undefined, listFor: '', lists: new Map<string, A>(), key: '', trend: undefined, busy: false,
  seq: 0, listFlying: '', listQuiet: false, held: null};
const hasStats = (list: A): boolean => !!(list && Object.keys(list.stats || {}).length);
function openMatchFromProgress(id: number): void {
  MX.backTo = 'progress';
  openMatch(id, 'overview', undefined, true);
}
export function drawProgress(): void {
  const pl = pgPlaylist();
  update('progress', {source: PG.source, data: PG.data, playlist: pl, range: PG.range, busy: PG.busy && !PG.bandLoad,
    kept: PG.kept,
    onPlaylist: (p: string) => {
      PG.forceReload = p === PG.playlist; PG.playlist = p; PG.bandLoad = false; loadProgress(false, true);
    },
    onRange: (r: string) => {
      PG.forceReload = r === PG.range; PG.range = r; PG.bandLoad = false; loadProgress();
    },
    onRetry: () => { PG.forceReload = true; PG.bandLoad = false; loadProgress(); },
    onRevert: revertProgress,
    statList: PT.list, statKey: PT.key, trend: PT.trend, trendBusy: PT.busy,
    onStat: (key: string) => { PT.key = key; loadTrend(); },
    onTrendRetry: () => { if (PT.list === null) loadStatList(); else loadTrend(); },
    onOpenMatch: openMatchFromProgress,
    band: pgBand(), ownBand: pl in PG.own ? PG.own[pl] : undefined, bandBusy: PG.busy && PG.bandLoad, onBand: pickBand,
    onTargetRank: pickTargetRank, targetError,
    replayDownload: replayDownloadOf(HS.replays)});
}
// A switch failed and the page went back to the view it drew before (Progress.tsx DrawnView). The controller goes
// back with it: a later click then starts from the playlist, range, rank and stat on the screen, not the failed ones.
function revertProgress(view: A): void {
  PG.data = view.data;
  PG.playlist = view.playlist;
  PG.range = view.range;
  if (view.band) PG.bands[view.playlist] = view.band; else delete PG.bands[view.playlist];
  // The list of this playlist can land after the click: the view then holds no list, or another playlist's
  const list = PT.lists.get(view.playlist);
  PT.list = list || view.statList;
  PT.listFor = list ? view.playlist : '';
  PT.key = view.statKey;
  if (list && !(list.stats && list.stats[PT.key])) {
    PT.key = (list.default || [])[0] || Object.keys(list.stats || {})[0] || '';
  }
  PT.trend = view.trend;
  // A failed list or trend keeps its Try again. Any other view waits for its own line
  const failed = PT.list === null || PT.trend === null;
  PT.busy = !failed && !!PT.key;
  PT.held = null;
  ++PT.seq;  // a trend in flight belongs to the failed choice; its answer is not drawn
  if (PT.listFlying) PT.listQuiet = true;  // so does a list call; if it fails, the list of this view stays
  drawSession();
  drawProgress();
  if (!list && PT.list !== null) loadStatList();
  else if (hasStats(list) && !failed) loadTrend();  // the kept answer, or a new call when it never came
}
function scheduleRangePrefetch(pl: string, currentRange: string, band: string | null, game: number): void {
  clearTimeout(PG.bgTimer);
  PG.bgTimer = 0;
  if (SH.page !== 'progress') { PG.bgQueue = []; return; }
  PG.bgQueue = PG_RANGES.filter(r => r !== currentRange)
    .map(range => ({pl, range, band, key: pgKey(pl, range, band)}))
    .filter(item => !PG.cache.has(item.key));
  if (!PG.bgQueue.length) return;
  PG.bgTimer = setTimeout(() => { PG.bgTimer = 0; runRangePrefetch(game); }, PREFETCH_DELAY_MS);
}
function runRangePrefetch(game: number): void {
  if (!bridgeUp() || pageHidden() || SH.page !== 'progress' || PG.flying || PG.bgFlying || PG.game !== game) return;
  const pl = pgPlaylist(), band = pgBand();
  while (PG.bgQueue.length) {
    const item = PG.bgQueue.shift()!;
    if (item.pl !== pl || item.band !== band) { PG.bgQueue = []; return; }
    if (PG.cache.has(item.key)) continue;
    PG.bgFlying = item.key;
    (item.band ? ask('progress', item.pl, item.range, item.band) : ask('progress', item.pl, item.range))
      .then(need).then((d: A) => d || null, () => null).then((d: A) => {
        PG.bgFlying = '';
        if (PG.game === game && d && d.ok !== false) takeProgressData(item.key, d);
        if (PG.busy && !PG.flying) { askProgress(); return; }
        if (PG.bgQueue.length) PG.bgTimer = setTimeout(() => { PG.bgTimer = 0; runRangePrefetch(game); }, 0);
      }).catch(fault('runRangePrefetch'));
    return;
  }
}
// Kept answers draw immediately with kept=true, busy=false and refresh quietly in the background, each time: they can be
// older than a match of this playlist (a poll drops playlists whose games changed, invalidates the open playlist when
// its newest-match stats_wait changes, and reloads an open page quietly on a stat-only write without evicting unrelated
// kept trends), a corrected result or
// the end of the engine's start. Uncached answers keep the old data on screen with busy=true until the new answer lands.
// `visit`: the page opens or changes its playlist. `game`: a match ended while the page is open. The stat list counts the
// same matches as the page, so both ask it again too: after a match only once the page's answer is in (askProgress).
export function loadProgress(game = false, visit = false): void {
  const background = !!PG.bgLoad;
  const forceReload = !!PG.forceReload;
  PG.bgLoad = false;
  PG.forceReload = false;
  if (!PG.playlist) PG.playlist = pgDefault();
  if (!bridgeUp()) { drawProgress(); return; }
  if (game) PG.game++;
  if (game || visit || forceReload) PTC.for = '';  // A visit, new game or explicit reload asks each trend again
  clearTimeout(PG.bgTimer);
  PG.bgTimer = 0;
  PG.bgQueue = [];
  const pl = PG.playlist, range = PG.range, band = pgBand(), wish = pgKey(pl, range, band);
  const hit = !game && !forceReload ? PG.cache.get(wish) : undefined;
  if (hit) {
    PG.data = hit;
    PG.kept = true;
    PG.busy = false;
    PG.bandLoad = false;
    const cachedList = PT.lists.get(pl);
    if (cachedList && hasStats(cachedList)) {
      PT.list = cachedList;
      PT.listFor = pl;
      if (!PT.key || !(cachedList.stats && cachedList.stats[PT.key])) {
        PT.key = (cachedList.default || [])[0] || Object.keys(cachedList.stats || {})[0] || '';
      }
    }
    const cachedTrend = PT.key ? PTC.cache.get(`${wish}|${PT.key}`) : undefined;
    if (cachedTrend) { PT.trend = cachedTrend; PT.busy = false; }
    // The line on the screen is another choice's: the card shows that it waits, and a failed call shows its error
    const waits = !cachedTrend && !!PT.key && hasStats(PT.list);
    if (waits) PT.busy = true;
    drawProgress();
    askProgress();  // it schedules the other ranges when it lands
    if (!hasStats(PT.list) || PT.listFor !== pl) loadStatList(!waits);
    else if (visit) loadStatList(true);  // its answer asks the trend
    else loadTrend(!waits);
    return;
  }
  PG.kept = false;
  if (!game || PG.busy) {
    if (!background) {
      PG.busy = true;
      if (PT.key) PT.busy = true;
      drawProgress();
    }
  }
  if (game) {
    if (!PG.wait[pl] || PG.wait[pl] === NOT_READ) PG.wait[pl] = NEW_MATCH;
    else PG.forceList[pl] = true;  // preserve an active newest-match stats_wait while still refreshing the stat list
  }
  askProgress();
  if (game) return;
  const cachedList = !forceReload ? PT.lists.get(pl) : undefined;
  if (hasStats(PT.list) && PT.listFor === pl) {
    if (visit) loadStatList(); else loadTrend(background);
  } else if (cachedList && hasStats(cachedList)) {
    PT.list = cachedList;
    PT.listFor = pl;
    if (!PT.key || !(cachedList.stats && cachedList.stats[PT.key])) {
      PT.key = (cachedList.default || [])[0] || Object.keys(cachedList.stats || {})[0] || '';
    }
    drawProgress();
    if (visit) loadStatList(); else if (PT.key) loadTrend(background);
  } else loadStatList(background);
}
// One api.progress call at a time; stores valid answers in PG.cache and schedules background
// prefetch of the other ranges of the active playlist and band.
// An answer is quiet only while no click waits for it (PG.busy read when it lands, not when it was asked): a click
// that comes while a background refresh is out waits for that refresh, so its answer, same or failed, ends the wait.
// The stat rows of a new match can land between two reads. So the list (then its trend) is asked only after an answer
// that shows the match or more of its rows (PG.wait): a list asked beside that answer can be older than it.
export function askProgress(): void {
  if (PG.flying) return;  // the call in flight asks again for the newest wish when it lands
  const pl = pgPlaylist(), range = PG.range, band = pgBand();
  const wish = PG.flying = pgKey(pl, range, band);
  let game = PG.game;
  const landed = (d: A): void => {
    PG.flying = '';
    if (PG.game === game) {
      const good = d && d.ok !== false, was = PG.wait[pl] || '';
      const wait = good ? String(d.stats_wait ?? '') : was === NEW_MATCH ? NOT_READ : was;
      const news = !!was && was !== wait;
      const forceList = good && !!PG.forceList[pl];
      PG.wait[pl] = wait;
      if (good) delete PG.forceList[pl];
      if (news && was !== NEW_MATCH) { dropProgressCache(pl); game = PG.game; }  // kept answers miss the new rows
      if (good) takeProgressData(wish, d);
      if ((news || forceList) && pgPlaylist() === pl) loadStatList(true);
    }
    if (pgWish() !== wish || PG.game !== game) { askProgress(); return; }
    const busy = !!PG.busy;
    if (!(d && d.ok !== false)) {
      if (!busy && ((PG.data && PG.data.ok !== false) || SH.page !== 'progress')) return;
      PG.data = d;
      PG.busy = false;
      PG.bandLoad = false;
      drawProgress();
      return;
    }
    const same = !busy && PG.data && JSON.stringify(PG.data) === JSON.stringify(d);
    if (!same) PG.data = d;
    PG.busy = false;
    PG.bandLoad = false;
    if (!same) drawProgress();
    scheduleRangePrefetch(pl, range, band, game);
  };
  (band ? ask('progress', pl, range, band) : ask('progress', pl, range))
    .then(need).then((d: A) => d || null, () => null).then(landed).catch(fault('askProgress'));
}
export function warmProgress(): void {
  if (!bridgeUp() || PG.data !== undefined || PG.flying) return;
  PG.bgLoad = true;
  loadProgress();
}
function loadStatList(game = false): void {
  if (!bridgeUp()) return;
  // Quiet only while no normal load of the page or the list waits
  const quiet = game && !PG.busy && !(PT.listFlying && !PT.listQuiet);
  PT.held = null;
  ++PT.seq;  // a trend in flight belongs to the list asked before; its answer is not drawn
  if (!quiet) {
    PT.listQuiet = false;
    if (!hasStats(PT.list)) { PT.list = undefined; drawProgress(); }
  }
  if (PT.listFlying) return;  // One call at a time; the call in flight asks again when the playlist moved on
  PT.listQuiet = quiet;
  askStatList();
}
function askStatList(): void {
  const playlist = PT.listFlying = PG.playlist || pgDefault(), game = PG.game;
  const landed = (d: A): void => {
    PT.listFlying = '';
    const list = d && d.ok !== false ? d : null;
    if (PG.game === game && list) PT.lists.set(playlist, list);
    if ((PG.playlist || pgDefault()) !== playlist || PG.game !== game) { askStatList(); return; }
    const quiet = PT.listQuiet;
    PT.listQuiet = false;
    // A failed answer keeps the drawn list of this playlist (only of this playlist); its trend waits for no other call
    if (!list && PT.list && PT.listFor === playlist) {
      if (PT.key && hasStats(PT.list)) loadTrend(true); else PT.busy = false;
      return;
    }
    const key = list && !(PT.key && list.stats && list.stats[PT.key])
      ? (list.default || [])[0] || Object.keys(list.stats || {})[0] || '' : PT.key;
    // A first list with stats waits off the screen for its trend: the drawn "No stats yet" (or the list's
    // error) stays, no boxes
    if (quiet && list && key && PT.list !== undefined && !hasStats(PT.list)) {
      PT.held = {list, for: playlist};
      PT.key = key;
      loadTrend(true);
      return;
    }
    PT.list = list;
    PT.listFor = playlist;
    PT.key = key;
    // the card shows the list's Try again (a failed list) or "No stats yet" (no key): no trend is asked, nothing waits
    if (!PT.list || !PT.key) PT.busy = false;
    drawProgress();
    if (PT.list && PT.key) loadTrend(quiet);
  };
  ask('progress_stats', playlist).then(need).then((d: A) => d, () => null).then(landed).catch(fault('askStatList'));
}
// Trend answers kept in PTC.cache across playlist/range/band switches until a new game or its late stat rows drop them.
export const PTC: A = {for: '', got: new Map<string, A>(), cache: new Map<string, A>(), asking: new Map<string, Promise<A>>(),
  ahead: 0, gate: Promise.resolve()};
class Stale extends Error {}
// The picked band is part of the key: a band pick asks each trend again (the band's strip)
const trendFor = (): string => `${PG.playlist || pgDefault()}|${PG.range}|${pgBand() || ''}`;
function askTrend(key: string, ahead = false): Promise<A> {
  const at = trendFor();
  if (PTC.for !== at) { PTC.for = at; PTC.got.clear(); PTC.asking.clear(); }
  const held = PTC.asking.get(key);
  if (held) return held;
  const playlist = PG.playlist || pgDefault(), range = PG.range, band = pgBand(), game = PG.game;
  const mine = (): boolean => PTC.for === at && PTC.asking.get(key) === call;
  const call: Promise<A> = PTC.gate.then(() => {
    if (PTC.for !== at) throw new Stale('the page left this playlist and range');
    if (!ahead && key !== PT.key) throw new Stale('a newer click replaced this stat');
    return (band ? ask('progress_trend', playlist, range, key, band) : ask('progress_trend', playlist, range, key)).then(need);
  }).then((d: A) => {
    if (PG.game === game && d && d.ok !== false) PTC.cache.set(`${at}|${key}`, d);
    if (mine()) { PTC.asking.delete(key); if (d && d.ok !== false) PTC.got.set(key, d); }
    return d;
  }, (e: unknown) => { if (mine()) PTC.asking.delete(key); throw e; });
  PTC.asking.set(key, call);
  PTC.gate = call.then(() => undefined, () => undefined);
  return call;
}
const onIdle = (f: () => void): void => {
  const w = window as A;
  if (typeof w.requestIdleCallback === 'function') w.requestIdleCallback(f, {timeout: 1000}); else setTimeout(f, 50);
};
function trendAhead(): void {
  const at = trendFor(), run = ++PTC.ahead;
  const next = (): void => {
    if (run !== PTC.ahead || PTC.for !== at || SH.page !== 'progress' || pageHidden()) return;
    const busy = [...PTC.asking.values()][0];
    if (busy) { busy.then(() => onIdle(next), () => onIdle(next)); return; }
    const key = ((PT.list && PT.list.default) || [])
      .find((k: string) => !PTC.got.has(k) && !PTC.cache.has(`${at}|${k}`));
    if (key) askTrend(key, true).then(() => onIdle(next), () => {});
  };
  onIdle(next);
}
// PTC.got holds the answers since the page's last visit, switch or new game: they are drawn as they are. A trend kept from
// before that (PTC.cache) is drawn at once and asked again quietly. `game`: ask again, quietly when nothing waits.
function loadTrend(game = false): void {
  if (!bridgeUp() || !PT.key) return;
  const seq = ++PT.seq;
  const at = trendFor();
  if (game) { PTC.got.clear(); PTC.asking.clear(); }  // calls sent before the game no longer fill the cache (mine())
  const got = !game && PTC.for === at ? PTC.got.get(PT.key) : undefined;
  const kept = game ? undefined : got ?? PTC.cache.get(`${at}|${PT.key}`);
  if (kept) {
    PT.trend = kept;
    PT.busy = false;
    drawProgress();
    if (got) return;
  }
  const quiet = (game || !!kept) && !PT.busy;
  if (!quiet) { PT.busy = true; drawProgress(); }
  const landed = (d: A): void => {
    if (seq !== PT.seq || at !== trendFor()) return;
    if (PT.held) { PT.list = PT.held.list; PT.listFor = PT.held.for; PT.held = null; PT.trend = undefined; }
    if (d && d.ok !== false) { PT.trend = d; PT.busy = false; drawProgress(); trendAhead(); return; }
    if (PT.busy || !PT.trend) { PT.trend = null; PT.busy = false; drawProgress(); }  // quiet: a good drawn trend stays
  };
  askTrend(PT.key).then(landed, (e: unknown) => { if (!(e instanceof Stale)) landed(null); })
    .catch(fault('loadTrend'));
}
