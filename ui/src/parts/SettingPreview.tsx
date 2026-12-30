// Real-footage preview panel for the seven previewable Settings rows.
// Draws Backpost's own overlay components (Pill, Lobby, Sheet, JournalNotice) and the app's tab band on top of
// short looping Rocket League clips (../previews/<name>.mp4 and .jpg), scaled onto a 1920 x 1080 stage. A clip's files
// hold only the part of the stage its pictures can show (CLIP_BOXES).
// Every drawn overlay is inert: aria-hidden, inert, no focus stop, no id, no pointer events, no bridge call.
import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type CSSProperties,
  type ReactElement,
  type RefObject,
} from 'react';
import {flushSync} from 'react-dom';
import type {BackupInfo, LobbyRecords} from '../bridge';
import {APP_NAME} from '../shell/words';
import {highlightsOf} from '../surfaces/Highlight';
import {JournalNotice, type JournalNoticeData} from '../surfaces/JournalNotice';
import {Lobby, type LobbyData} from '../surfaces/Lobby';
import {Pill, type PillProps, type PillRing} from '../surfaces/Pill';
import {Sheet, type SheetPayload} from '../surfaces/Sheet';
import './setting-preview.css';

export type PreviewKey =
  | 'overlay'
  | 'pause_rl_on_sheet'
  | 'lobby_overlay'
  | 'lobby_hide_at_kickoff'
  | 'lobby_records'
  | 'backup'
  | 'backup_dir'
  | 'journal_enabled'
  | 'journal_reminders';

type ClipName = 'podium' | 'freeplay' | 'freeplay-paused' | 'lineup' | 'countdown';
type OverlayKind = 'none' | 'sheet' | 'lobby-all' | 'lobby-session' | 'lobby-hidden' | 'lobby-fade' | 'notice';
/** [x, y, width] on the 1920 x 1080 stage, 16:9; or [x, y, width, height] for a crop wider than 16:9. */
type Crop = readonly [number, number, number] | readonly [number, number, number, number];

/** Where each clip and its still lie on the stage, [x, y, width, height]: the clip's `crop` in
 * tools/preview_clips.json. A box holds every crop below that shows the clip. A picture box in the side layout may show
 * more height than its crop: the text column holds a wide box to a narrower shape (wideBoxStyle), 16:9 at most, and
 * whole pixels round it. So the box of a wide crop goes down to that crop's 16:9 height, and every box a few px
 * further. A larger crop needs a larger box there and new files (preview_clips.py --source, then --check). */
const CLIP_BOXES: Record<ClipName, readonly [number, number, number, number]> = {
  podium: [368, 0, 1552, 992],
  freeplay: [448, 112, 1472, 864],
  'freeplay-paused': [448, 112, 1472, 864],
  lineup: [880, 112, 1040, 592],
  countdown: [912, 112, 1008, 576],
};

function mediaStyle(clip: ClipName): CSSProperties {
  const [left, top, width, height] = CLIP_BOXES[clip];
  return {left, top, width, height};
}

interface PreviewOption {
  value: boolean | LobbyRecords;
  label: string;
  caption: string;
  clip?: ClipName;
  /** The part of the stage the picture shows. A crop with a height gives its picture box its own shape. */
  crop?: Crop;
  overlay?: OverlayKind;
  /** The picture plays the steps after a match (OverlaySteps): the game at `crop`, then the pill at this crop, then
   *  the report (`overlay`) at `crop`, in a loop. */
  pillCrop?: Crop;
  band?: 'off' | 'on';
}

interface PreviewSpec {
  rowLabel: string;
  column: 'left' | 'right';
  /** Facts panel (no figures or clips). */
  info?: 'backup' | 'backup_dir';
  options: readonly PreviewOption[];
}

// Product timing from backpost/lobby.py (COUNTDOWN_HIDE_AT_S = 1.5).
export const COUNTDOWN_HIDE_AT_S = 1.5;

// The pill's place on the stage (backpost/debrief_ui.py PILL_READY_COMPACT: 360 x 96, 24 px from the top and the right
// edge). The pill step's crop holds it with the same 24 px of the game on its left, so its 14 px rows draw at 8 px or
// more in the smallest picture box (249 px wide, the 1000 x 700 window).
const PILL_CROP: Crop = [1512, 0, 408];

export const PREVIEW_SPECS: Record<PreviewKey, PreviewSpec> = {
  // On plays what happens after a match: the game alone on the report's crop (the Off picture), then the pill pops up
  // over the game, drawn large on its own crop; then the shortcut opens the report, docked right, and the pill is gone
  // (OverlaySteps). The report's crop: the game on the left, the whole report on the right with the 24 px it keeps from
  // the screen's right edge also above and below it. Off keeps that crop.
  overlay: {
    rowLabel: 'In-game overlay',
    column: 'left',
    options: [
      {
        value: false,
        label: 'Off',
        clip: 'podium',
        crop: [376, 106, 1544],
        overlay: 'none',
        caption: 'The end of the match, nothing over it',
      },
      {
        value: true,
        label: 'On',
        clip: 'podium',
        crop: [376, 106, 1544],
        overlay: 'sheet',
        pillCrop: PILL_CROP,
        caption: 'The result pops up, then the report',
      },
    ],
  },
  pause_rl_on_sheet: {
    rowLabel: 'Pause Free Play when the report opens',
    column: 'left',
    options: [
      {
        value: false,
        label: 'Off',
        clip: 'freeplay',
        crop: [448, 126, 1472],
        overlay: 'sheet',
        caption: 'The report opens; Free Play keeps running',
      },
      {
        value: true,
        label: 'On',
        clip: 'freeplay-paused',
        crop: [448, 126, 1472],
        overlay: 'sheet',
        caption: "The report opens; the game's pause menu is up",
      },
    ],
  },
  // A band wider than 16:9 over the top right: the three far name tags, the ball and the card. At the same box height
  // the picture is wider, so the card's text draws larger.
  lobby_overlay: {
    rowLabel: 'Pregame overlay',
    column: 'left',
    options: [
      {
        value: false,
        label: 'Off',
        clip: 'lineup',
        crop: [893, 120, 1027, 439],
        overlay: 'none',
        caption: 'The cars lined up, nothing over the game',
      },
      {
        value: true,
        label: 'On',
        clip: 'lineup',
        crop: [893, 120, 1027, 439],
        overlay: 'lobby-all',
        caption: 'Both teams on a card, top right',
      },
    ],
  },
  // The same wide band: the countdown's digit near the left edge, the card top right
  lobby_hide_at_kickoff: {
    rowLabel: 'Hide during the countdown',
    column: 'left',
    options: [
      {
        value: false,
        label: 'Off',
        clip: 'countdown',
        crop: [924, 112, 996, 426],
        overlay: 'lobby-all',
        caption: 'At 1 the card is still up',
      },
      {
        value: true,
        label: 'On',
        clip: 'countdown',
        crop: [924, 112, 996, 426],
        overlay: 'lobby-fade',
        caption: 'At 1 the card is gone',
      },
    ],
  },
  // The card whole and as large as the small boxes of three pictures allow: 16:9 close round it
  lobby_records: {
    rowLabel: 'With and Vs records',
    column: 'left',
    options: [
      {
        value: 'all_time',
        label: 'All time',
        clip: 'lineup',
        crop: [1516, 128, 404],
        overlay: 'lobby-all',
        caption: 'Every ranked match with each player',
      },
      {
        value: 'session',
        label: 'Session only',
        clip: 'lineup',
        crop: [1516, 128, 404],
        overlay: 'lobby-session',
        caption: "This session's ranked matches",
      },
      {
        value: 'hidden',
        label: 'Off',
        clip: 'lineup',
        crop: [1516, 128, 404],
        overlay: 'lobby-hidden',
        caption: 'Names only; your session line stays',
      },
    ],
  },
  backup: {
    rowLabel: 'Back up every night',
    column: 'right',
    info: 'backup',
    options: [],
  },
  backup_dir: {
    rowLabel: 'Backup folder',
    column: 'right',
    info: 'backup_dir',
    options: [],
  },
  journal_enabled: {
    rowLabel: 'Journal',
    column: 'right',
    options: [
      {
        value: false,
        label: 'Off',
        band: 'off',
        caption: 'No Journal tab',
      },
      {
        value: true,
        label: 'On',
        band: 'on',
        caption: 'The Journal tab, between Progress and Setup',
      },
    ],
  },
  // The top right of the screen, where the notice opens: the notice whole, two thirds of the picture's width, so its
  // text draws near its own size at 150 %. Off keeps the same crop, so the two compare.
  journal_reminders: {
    rowLabel: 'Journal reminders',
    column: 'right',
    options: [
      {
        value: false,
        label: 'Off',
        clip: 'podium',
        crop: [1440, 100, 480],
        overlay: 'none',
        caption: 'The end of the first match, nothing over it',
      },
      {
        value: true,
        label: 'On',
        clip: 'podium',
        crop: [1440, 100, 480],
        overlay: 'notice',
        caption: 'The journal notice, top right',
      },
    ],
  },
};

export function isPreviewKey(key: string): key is PreviewKey {
  return Object.prototype.hasOwnProperty.call(PREVIEW_SPECS, key);
}

// ---- Fixed made-up overlay data (no real player name, no owner name)

const EMPTY_SIDE = {games: 0, wins: 0, losses: 0};

function makeLobbyData(records: LobbyRecords): LobbyData {
  const all = records === 'all_time';
  const blue = [
    {name: 'kestrel', owner: true, met: null},
    {
      name: 'mossridge',
      owner: false,
      met: {
        with: all ? {games: 23, wins: 14, losses: 9} : {games: 3, wins: 2, losses: 1},
        against: EMPTY_SIDE,
        last: 'Today',
      },
    },
    {name: 'fernwick', owner: false, met: null},
  ];
  const orange = [
    {
      name: 'lanternfish',
      owner: false,
      met: {
        with: EMPTY_SIDE,
        against: all ? {games: 8, wins: 3, losses: 5} : {games: 1, wins: 1, losses: 0},
        last: 'Today',
      },
    },
    {
      name: 'Okapi Rush',
      owner: false,
      met: all ? {with: EMPTY_SIDE, against: {games: 3, wins: 1, losses: 2}, last: 'Today'} : null,
    },
    {name: 'Tidal Mule', owner: false, met: null},
  ];
  return {
    label: 'Ranked 3v3',
    owner_team: 0,
    state: 'ready',
    records,
    session: {wins: 2, losses: 1},
    session_mmr: 9,
    teams: [
      {team: 0, players: blue},
      {team: 1, players: orange},
    ],
    keys: ['F9'],
    pad: '',
    device: 'keyboard',
  };
}

const LOBBY_ALL = makeLobbyData('all_time');
const LOBBY_SESSION = makeLobbyData('session');
const LOBBY_HIDDEN = makeLobbyData('hidden');

const NOTICE_DATA: JournalNoticeData = {
  kind: 'popup',
  title: 'Journal: last reminder',
  line: 'Fill it in now, or this session has no journal entry.',
  hint: `Open ${APP_NAME}, Journal`,
};

const SHEET_PAYLOAD: SheetPayload & {moved: Record<string, unknown>} = {
  result: {word: 'Win', own: 4, opp: 1, owner_team: 0, ended_early: true},
  meta: {playlist: 'Ranked', mode: '3v3', map: 'Neo Tokyo', length: 'Ended early'},
  when: 'Dec 4, 12:36 AM',
  verdict: {sub: '1 goal · 1 save · 2 shots'},
  highlights: [
    {
      key: 'movement.percent_high_air', label: 'Percent high in the air', short: 'High in the air',
      unit: '%', precision: 0, direction: 'higher', value: 7, value_text: '7%',
      own_mean: 4, own_mean_text: '4%', own_n: 20, own_diff: 3, own_diff_text: '+3',
    },
    {
      key: 'movement.percent_supersonic_speed', label: 'Percent at supersonic speed', short: 'Supersonic',
      unit: '%', precision: 0, direction: 'higher', value: 18, value_text: '18%',
      own_mean: 15, own_mean_text: '15%', own_n: 20, own_diff: 3, own_diff_text: '+3',
    },
    {
      key: 'positioning.avg_distance_to_ball', label: 'Average distance to the ball', short: 'Distance to ball',
      unit: 'm', precision: 1, direction: 'lower', value: 21.4, value_text: '21.4 m',
      own_mean: 24, own_mean_text: '24.0 m', own_n: 20, own_diff: -2.6, own_diff_text: '\u22122.6 m',
    },
  ],
  moved: {
    state: 'ready',
    toward_label: 'Moved the way SSL sits',
    away_label: 'Moved away from SSL',
    same_label: 'About the same as your usual',
    toward: [
      {key: 'movement.percent_high_air', short: 'High in the air', ssl_word: 'Higher', value_text: '7%', usual_text: '4%', change_text: '+3'},
      {key: 'movement.percent_supersonic_speed', short: 'Supersonic', ssl_word: 'Higher', value_text: '18%', usual_text: '15%', change_text: '+3'},
      {key: 'positioning.percent_neutral_third', short: 'Neutral third', ssl_word: 'Lower', value_text: '31%', usual_text: '33%', change_text: '\u22122'},
      {key: 'boost.amount_stolen', short: 'Boost stolen', ssl_word: 'Higher', value_text: '540', usual_text: '610', change_text: '\u221270'},
      {key: 'movement.count_powerslide', short: 'Powerslides', ssl_word: 'Lower', value_text: '58', usual_text: '52', change_text: '+6'},
    ],
    away: [
      {key: 'positioning.avg_distance_to_ball', short: 'Distance to ball', ssl_word: 'Lower', value_text: '21.4 m', usual_text: '24.0 m', change_text: '\u22122.6 m'},
    ],
    same: [],
  },
  goals_for: [
    {num: 1, clock: '3:42', scorer: 'kestrel'},
    {num: 2, clock: '2:10', scorer: 'mossridge'},
    {num: 4, clock: '0:58', scorer: 'mossridge'},
    {num: 5, clock: '0:31', scorer: 'fernwick'},
  ],
  goals: [{num: 3, clock: '1:25', scorer: 'lanternfish'}],
  text: {tag_for: 'For', tag_against: 'Against'},
  session: {line: 'Session · Match 3 · 2W 1L so far'},
};

const SHEET_CHORDS = {hide: ['F8'], report: ['Ctrl', 'F8']};

// The pill of the same match, as the overlay page builds it from the report (ui/src/overlay-host.ts pillProps): the
// result, the mode and the early end as muted marks, the match's first stat highlight, and the shortcut that opens the
// report with the page's words for it.
const PILL_PROPS: Omit<PillProps, 'ring'> = {
  word: 'Win',
  own: 4,
  opp: 1,
  title: '',
  marks: ['3v3', 'Ended early'],
  highlight: highlightsOf(SHEET_PAYLOAD.highlights)?.[0] ?? null,
  line: '',
  keys: SHEET_CHORDS.hide,
  hint: 'opens the report',
  pad: '',
  device: 'keyboard',
  seq: 0,
};

// ---- media query hook

export function useReducedMotion(): boolean {
  const [reduced, setReduced] = useState(() =>
    typeof window !== 'undefined' && typeof window.matchMedia === 'function'
      ? window.matchMedia('(prefers-reduced-motion: reduce)').matches
      : false,
  );
  useEffect(() => {
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;
    const mq = window.matchMedia('(prefers-reduced-motion: reduce)');
    const onChange = (): void => setReduced(mq.matches);
    setReduced(mq.matches);
    mq.addEventListener('change', onChange);
    return () => mq.removeEventListener('change', onChange);
  }, []);
  return reduced;
}

// ---- scaled stage viewports

const FULL_STAGE: Crop = [0, 0, 1920];
// The side layout's text column keeps at least this width beside its picture, as the panel's layout keeps it beside
// a 16:9 box (Settings.tsx)
const SIDE_TEXT_MIN = 120;

/** The picture box's size for a crop with a height (wider than 16:9): its own shape. Beside the text (side layout) at
 * the figure height the panel gives, held to the row's width less the gap and the text column; across, the column's
 * width. Undefined for a 16:9 crop, which keeps the given size. */
function wideBoxStyle(crop: Crop | undefined, figureH: number | null): CSSProperties | undefined {
  if (!crop || crop.length !== 4) return undefined;
  const [, , w, h] = crop;
  if (figureH === null) return {aspectRatio: `${w} / ${h}`};
  return {
    width: Math.round((figureH * w) / h),
    maxWidth: `calc(100% - var(--spacing-5) - ${SIDE_TEXT_MIN}px)`,
    height: figureH,
  };
}

/** The width of a picture box, drawn in the frame it changes in. After each commit (the page laid the panel out
 * again) the box is read before the paint; a resize the page did not draw is read by the observer, which runs after
 * layout and before the paint, and drawn at once. No frame shows the box's fill past its scaled stage. */
function useBoxWidth(ref: RefObject<HTMLElement | null>): number {
  const [width, setWidth] = useState(0);
  const drawn = useRef(0);
  useLayoutEffect(() => {
    drawn.current = width;
    const el = ref.current;
    if (el && el.clientWidth !== width) setWidth(el.clientWidth);
  });
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver !== 'function') return;
    const ro = new ResizeObserver(() => {
      const now = el.clientWidth;
      if (now !== drawn.current) {
        drawn.current = now;
        flushSync(() => setWidth(now));
      }
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [ref]);
  return width;
}

/** The box's size in device pixels, as the page lays it out (its content box on the screen's pixel grid), so a canvas
 * of this size maps one to one onto the screen. {w: 0, h: 0} until the first read. */
function useDevicePixels(ref: RefObject<HTMLElement | null>): {w: number; h: number} {
  const [size, setSize] = useState({w: 0, h: 0});
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver !== 'function') return;
    const ro = new ResizeObserver(entries => {
      const entry = entries[entries.length - 1];
      const box = entry.devicePixelContentBoxSize?.[0];
      const w = box ? box.inlineSize : Math.round(entry.contentRect.width * window.devicePixelRatio);
      const h = box ? box.blockSize : Math.round(entry.contentRect.height * window.devicePixelRatio);
      flushSync(() => setSize(now => (now.w === w && now.h === h ? now : {w, h})));
    });
    ro.observe(el, {box: 'device-pixel-content-box'});
    return () => ro.disconnect();
  }, [ref]);
  return size;
}

/** One frame of the clip's crop (stage px; the clip lies on the stage at its CLIP_BOXES box), shrunk to w x h: halved
 * step by step (each step a 2 x 2 average), then drawn at w x h. False when a step has no 2D context. */
function drawShrunk(
  g: CanvasRenderingContext2D,
  video: HTMLVideoElement,
  clip: ClipName,
  crop: readonly [number, number, number],
  w: number,
  h: number,
  steps: HTMLCanvasElement[],
): boolean {
  const [boxX, boxY, boxW] = CLIP_BOXES[clip];
  const k = video.videoWidth / boxW;
  let [sx, sy, sw] = [(crop[0] - boxX) * k, (crop[1] - boxY) * k, crop[2] * k];
  let sh = (sw * h) / w;
  let from: CanvasImageSource = video;
  for (let i = 0; sw / 2 >= w; i += 1) {
    const step = steps[i] ?? (steps[i] = document.createElement('canvas'));
    const tw = Math.round(sw / 2);
    const th = Math.round(sh / 2);
    if (step.width !== tw || step.height !== th) {
      step.width = tw;
      step.height = th;
    }
    const sg = step.getContext('2d', {alpha: false});
    if (!sg) return false;
    sg.imageSmoothingEnabled = true;
    sg.imageSmoothingQuality = 'low';
    sg.drawImage(from, sx, sy, sw, sh, 0, 0, tw, th);
    from = step;
    [sx, sy, sw, sh] = [0, 0, tw, th];
  }
  g.imageSmoothingEnabled = true;
  g.imageSmoothingQuality = 'low';
  g.drawImage(from, sx, sy, sw, sh, 0, 0, w, h);
  return true;
}

/** The playing clip's frames, drawn into the canvas at the box's device pixels. The page draws a shrunk video with no
 * filtering, so where the crop is two or more times the box's width the game's small text and lines break up; each
 * frame is drawn here through drawShrunk instead. Returns whether the canvas holds a frame, so the stage's video can
 * step back under it while the overlay stays on top. */
function useFilteredFrames(
  canvasRef: RefObject<HTMLCanvasElement | null>,
  videoRef: RefObject<HTMLVideoElement | null>,
  on: boolean,
  size: {w: number; h: number},
  clip: ClipName,
  crop: Crop,
): boolean {
  const [framed, setFramed] = useState(false);
  const [cropX, cropY, cropW] = crop;
  useLayoutEffect(() => {
    const canvas = canvasRef.current;
    const video = videoRef.current;
    if (!on || !canvas || !video || typeof video.requestVideoFrameCallback !== 'function') return;
    const g = canvas.getContext('2d', {alpha: false});
    if (!g) return;
    canvas.width = size.w;
    canvas.height = size.h;
    const steps: HTMLCanvasElement[] = [];
    const draw = (): void => {
      if (video.readyState < HTMLMediaElement.HAVE_CURRENT_DATA) return;
      if (drawShrunk(g, video, clip, [cropX, cropY, cropW], size.w, size.h, steps)) setFramed(true);
    };
    // Once per new frame of the playing clip, after a seek (a paused clip shows no new frame), and now for the frame it
    // holds
    let next = 0;
    const onFrame = (): void => {
      draw();
      next = video.requestVideoFrameCallback(onFrame);
    };
    draw();
    next = video.requestVideoFrameCallback(onFrame);
    video.addEventListener('seeked', draw);
    return () => {
      video.cancelVideoFrameCallback(next);
      video.removeEventListener('seeked', draw);
      setFramed(false);
    };
  }, [canvasRef, videoRef, on, size.w, size.h, clip, cropX, cropY, cropW]);
  return framed;
}

// The game window draws the pill's and the report's pages on a black form (backpost/debriefwin.py _dark_backing), so the
// game never shows through them: here their backing is drawn whole, with nothing of the clip through it.
const OVERLAY_BACKING = {'--ov-o': '1'} as CSSProperties;

function StageOverlay({kind, faded}: {kind: OverlayKind; faded: boolean}): ReactElement | null {
  if (kind === 'none') return null;
  if (kind === 'sheet') {
    return (
      <div
        className="pv-over pv-over-sheet"
        data-ui-surface="sheet"
        data-astryx-theme="neutral"
        data-theme="dark"
        style={OVERLAY_BACKING}
      >
        <Sheet payload={SHEET_PAYLOAD} chords={SHEET_CHORDS} open={false} hint="" seq={0} inert />
      </div>
    );
  }
  if (kind === 'notice') {
    return (
      <div className="pv-over pv-over-lobby" data-ui-surface="lobby" data-astryx-theme="neutral" data-theme="dark">
        <JournalNotice notice={NOTICE_DATA} inert />
      </div>
    );
  }
  const data = kind === 'lobby-session' ? LOBBY_SESSION : kind === 'lobby-hidden' ? LOBBY_HIDDEN : LOBBY_ALL;
  const fadeClass = kind === 'lobby-fade' ? (faded ? ' pv-fade-out' : ' pv-fade-in') : '';
  return (
    <div
      className={`pv-over pv-over-lobby${fadeClass}`}
      data-ui-surface="lobby"
      data-astryx-theme="neutral"
      data-theme="dark"
    >
      <Lobby data={data} seq={0} inert />
    </div>
  );
}

interface ViewportProps {
  option: PreviewOption;
  isNow: boolean;
  open: boolean;
  reducedMotion: boolean;
  playSeq: number;
  sizeStyle?: CSSProperties;
}

/** A picture's clip: its <video> plays from the start each time the panel opens or shows another row and pauses when
 * the panel closes; its media pipeline is given back when it unmounts or falls back to the still (reduced motion, or a
 * clip that failed to load). */
function useClip(
  clip: ClipName,
  open: boolean,
  reducedMotion: boolean,
  playSeq: number,
): {videoRef: RefObject<HTMLVideoElement | null>; failed: boolean; fail: () => void} {
  const videoRef = useRef<HTMLVideoElement>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
  }, [clip]);

  useEffect(() => {
    if (reducedMotion || failed) return;
    const video = videoRef.current;
    if (!video) return;
    if (open) {
      try {
        video.currentTime = 0;
      } catch {
        // media not yet seekable; plays from 0 once loaded
      }
      const p = video.play();
      if (p && typeof p.catch === 'function') {
        p.catch(() => undefined);
      }
    } else {
      video.pause();
    }
  }, [open, reducedMotion, failed, clip, playSeq]);

  // Explicitly release the media pipeline when the video unmounts or falls back to the still.
  useEffect(() => {
    const video = videoRef.current;
    return () => {
      if (!video) return;
      video.pause();
      video.removeAttribute('src');
      video.load();
    };
  }, [reducedMotion, failed]);

  return {videoRef, failed, fail: () => setFailed(true)};
}

/** The stage's transform that shows `crop` in a picture box `width` CSS px wide. */
function cropStyle(crop: Crop, width: number): CSSProperties {
  const [cropX, cropY, cropW] = crop;
  const scale = width > 0 ? width / cropW : 0.14;
  return {transform: `scale(${scale}) translate(${-cropX}px, ${-cropY}px)`};
}

function ClipViewport({option, isNow, open, reducedMotion, playSeq, sizeStyle}: ViewportProps): ReactElement {
  const vpRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const width = useBoxWidth(vpRef);
  const device = useDevicePixels(vpRef);
  const [faded, setFaded] = useState(reducedMotion && option.overlay === 'lobby-fade');
  const clip = option.clip!;
  const {videoRef, failed, fail} = useClip(clip, open, reducedMotion, playSeq);

  const crop = option.crop ?? FULL_STAGE;
  const cropW = crop[2];
  // A still is drawn by the page through its own smaller copies, so only a playing clip takes the canvas.
  const filtered = !reducedMotion && !failed && device.w > 0 && cropW >= 2 * device.w;
  const framed = useFilteredFrames(canvasRef, videoRef, filtered, device, clip, crop);
  const posterSrc = `../previews/${clip}.jpg`;
  const videoSrc = `../previews/${clip}.mp4`;

  useEffect(() => {
    if (option.overlay !== 'lobby-fade') {
      setFaded(false);
      return;
    }
    if (reducedMotion || failed) {
      setFaded(true);
      return;
    }
    setFaded(false);
  }, [option.overlay, reducedMotion, failed, playSeq]);

  const stageStyle = cropStyle(crop, width);

  return (
    <div
      ref={vpRef}
      className={isNow ? 'pv-vp is-now' : 'pv-vp'}
      role="img"
      aria-label={option.caption}
      data-frame={framed ? 'filtered' : undefined}
      style={sizeStyle}
    >
      {filtered ? <canvas ref={canvasRef} className="pv-frame" aria-hidden="true" /> : null}
      <div className="pv-stage" data-preview-stage="" aria-hidden="true" inert={true} style={stageStyle}>
        {reducedMotion || failed ? (
          <img className="pv-media" src={posterSrc} alt="" style={mediaStyle(clip)} />
        ) : (
          <video
            ref={videoRef}
            className="pv-media"
            style={mediaStyle(clip)}
            src={videoSrc}
            poster={posterSrc}
            muted
            loop
            playsInline
            preload="none"
            onError={fail}
            onTimeUpdate={
              option.overlay === 'lobby-fade'
                ? event => {
                    const t = event.currentTarget.currentTime;
                    setFaded(t >= COUNTDOWN_HIDE_AT_S);
                  }
                : undefined
            }
          />
        )}
        <StageOverlay kind={option.overlay ?? 'none'} faded={faded} />
      </div>
    </div>
  );
}

// ---- the steps after a match: the "In-game overlay" On picture

// The pill shows 10 s on screen (backpost/debrief_ui.py PILL_SHOW_S) and its ring fills over them; the report opens by
// the shortcut only.
const PILL_SHOW_MS = 10000;
// One loop: the game alone, the pill from PILL_AT_MS, the report from REPORT_AT_MS, the game again at LOOP_MS.
const PILL_AT_MS = 700;
const REPORT_AT_MS = 4500;
const LOOP_MS = 9000;
const RING_RUNS: PillRing = {total: PILL_SHOW_MS, left: PILL_SHOW_MS, running: true, run: 0};

type OverlayStep = 'game' | 'pill' | 'report';

/** The step on screen. The loop starts at the game when the panel opens or shows another row, and when the page is
 * shown again, from the first frame drawn (a panel opened again never shows the step it closed on); while the panel is
 * closed or the page is hidden no timer runs. */
function useOverlaySteps(on: boolean, playSeq: number): OverlayStep {
  const [step, setStep] = useState<OverlayStep>('game');
  useLayoutEffect(() => {
    if (!on) return;
    let timers: number[] = [];
    const stop = (): void => {
      timers.forEach(id => window.clearTimeout(id));
      timers = [];
    };
    const start = (): void => {
      stop();
      setStep('game');
      timers = [
        window.setTimeout(() => setStep('pill'), PILL_AT_MS),
        window.setTimeout(() => setStep('report'), REPORT_AT_MS),
        window.setTimeout(start, LOOP_MS),
      ];
    };
    const follow = (): void => {
      if (document.visibilityState === 'hidden') stop();
      else start();
    };
    follow();
    document.addEventListener('visibilitychange', follow);
    return () => {
      stop();
      document.removeEventListener('visibilitychange', follow);
    };
  }, [on, playSeq]);
  return step;
}

/** The pill at its place on the stage, its ring running. It pops up at once, as the game window shows it (no entry
 * and no exit). Pill keeps the ids the overlay page reads; an inert picture holds none, so they are taken off at each
 * commit. */
function StagePill(): ReactElement {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    ref.current?.querySelectorAll('[id]').forEach(node => node.removeAttribute('id'));
  });
  return (
    <div ref={ref} className="pv-over pv-over-pill">
      <div data-ui-surface="pill" data-astryx-theme="neutral" data-theme="dark" style={OVERLAY_BACKING}>
        <Pill {...PILL_PROPS} ring={RING_RUNS} />
      </div>
    </div>
  );
}

/** The "In-game overlay" On picture: the steps after a match in a loop (useOverlaySteps). Two layers fill the picture
 * box. Under: the report's crop, the clip drawn by the canvas at the box's device pixels (whatever the shrink, as this
 * layer has no <video>) and the report docked right. Over it: the pill's crop, the clip's one <video> and the pill.
 * The game step is the report's crop with nothing over it, the Off picture. The pill's layer shows at the pill step
 * only, at once. The report shows at the report step only: the pill goes at once and the report fades in (data-step,
 * setting-preview.css), never drawn with the pill; at the loop it goes at once. No zoom. With reduced motion every step
 * swaps at once. */
function OverlaySteps({option, isNow, open, reducedMotion, playSeq, sizeStyle}: ViewportProps): ReactElement {
  const vpRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const width = useBoxWidth(vpRef);
  const device = useDevicePixels(vpRef);
  const clip = option.clip!;
  const {videoRef, failed, fail} = useClip(clip, open, reducedMotion, playSeq);
  const step = useOverlaySteps(open, playSeq);
  const still = reducedMotion || failed;
  const drawn = !still && device.w > 0;
  const framed = useFilteredFrames(canvasRef, videoRef, drawn, device, clip, option.crop ?? FULL_STAGE);
  const posterSrc = `../previews/${clip}.jpg`;

  return (
    <div
      ref={vpRef}
      className={`pv-vp${isNow ? ' is-now' : ''}${reducedMotion ? '' : ' pv-steps-fade'}`}
      role="img"
      aria-label={option.caption}
      data-step={step}
      data-frame={framed ? 'filtered' : undefined}
      style={sizeStyle}
    >
      <div className="pv-layer">
        {drawn ? <canvas ref={canvasRef} className="pv-frame" aria-hidden="true" /> : null}
        <div
          className="pv-stage"
          data-preview-stage=""
          aria-hidden="true"
          inert={true}
          style={cropStyle(option.crop ?? FULL_STAGE, width)}
        >
          {/* Until the canvas holds the clip's first frame the game is its poster: a still picture is an <img>, as in
              ClipViewport; a playing one draws it as a background, so the page holds no <img> while it plays. */}
          {framed ? null : still ? (
            <img className="pv-media" src={posterSrc} alt="" style={mediaStyle(clip)} />
          ) : (
            <div
              className="pv-media pv-poster"
              style={{...mediaStyle(clip), backgroundImage: `url(${posterSrc})`}}
            />
          )}
          <StageOverlay kind={option.overlay ?? 'none'} faded={false} />
        </div>
      </div>
      <div className="pv-layer pv-layer-pill" data-shown={step === 'pill' ? '' : undefined}>
        <div
          className="pv-stage"
          data-preview-stage=""
          aria-hidden="true"
          inert={true}
          style={cropStyle(option.pillCrop ?? FULL_STAGE, width)}
        >
          {still ? (
            <img className="pv-media" src={posterSrc} alt="" style={mediaStyle(clip)} />
          ) : (
            <video
              ref={videoRef}
              className="pv-media"
              style={mediaStyle(clip)}
              src={`../previews/${clip}.mp4`}
              poster={posterSrc}
              muted
              loop
              playsInline
              preload="none"
              onError={fail}
            />
          )}
          {step === 'pill' ? <StagePill /> : null}
        </div>
      </div>
    </div>
  );
}

const BAND_TABS_ON = ['Home', 'Session', 'Matches', 'Progress', 'Journal', 'Setup'] as const;
const BAND_TABS_OFF = ['Home', 'Session', 'Matches', 'Progress', 'Setup'] as const;
const BAND_STAGE_W = 540;

function BandViewport({
  option,
  isNow,
  sizeStyle,
}: {
  option: PreviewOption;
  isNow: boolean;
  sizeStyle?: CSSProperties;
}): ReactElement {
  const boxRef = useRef<HTMLDivElement>(null);
  const width = useBoxWidth(boxRef);
  const scale = width > 0 ? Math.min(1, width / BAND_STAGE_W) : 0.5;
  const tabs = option.band === 'on' ? BAND_TABS_ON : BAND_TABS_OFF;
  return (
    <div
      ref={boxRef}
      className={isNow ? 'pv-band is-now' : 'pv-band'}
      role="img"
      aria-label={option.caption}
      style={sizeStyle}
    >
      <div
        className="pv-band-stage"
        data-preview-stage=""
        aria-hidden="true"
        inert={true}
        style={{transform: `scale(${scale})`}}
      >
        <div className="pv-tbar">
          <span className="pv-wm">
            <svg viewBox="0 0 256 256" width="16" height="16" aria-hidden="true">
              <path
                fill="currentColor"
                fillRule="evenodd"
                d="M64 40h34v128H64zM64 182h34v34H64zM112 40h30c29 0 46 15 46 43 0 18-8 31-22 39 17 8 28 23 28 45 0 30-19 49-50 49h-32v-33h26c15 0 22-7 22-21s-7-21-22-21h-26v-31h24c13 0 20-6 20-19s-7-18-20-18h-24z"
              />
            </svg>
            <span>{APP_NAME}</span>
          </span>
          <span className="pv-seg">
            {tabs.map(name => (
              <span key={name} className={name === 'Session' ? 'pv-tab is-cur' : 'pv-tab'}>
                {name}
              </span>
            ))}
          </span>
        </div>
        <div className="pv-band-page">Session</div>
      </div>
    </div>
  );
}

// ---- backup facts panels (read-only facts from the engine, no figures)

function resolveBackupFacts(info: BackupInfo | null | undefined) {
  return {
    folder: info?.folder || 'Not chosen',
    taskTime: info?.task_time || '3:00 AM',
    taskHourShort: info?.task_hour_short || '3:00',
    catchUpHours: info?.catch_up_hours ?? 24,
    copies: info?.copies ?? [],
  };
}

/** What stands in place of this PC's copies when it has none, with `others` from another PC. No period: Settings adds
 * its own. */
export function noCopiesText(others = 0): string {
  if (others === 0) return 'No copies yet';
  return `${others === 1 ? '1 copy' : `${others} copies`} from another PC or data folder`;
}

export interface PreviewCut {
  facts: number;
  copies: number;
}

function factCutAttrs(idx: number, kept: number | null): {'data-cut'?: ''; 'data-col-end'?: ''} {
  if (kept === null) return {};
  if (idx >= kept) return {'data-cut': ''};
  if (idx === kept - 1) return {'data-col-end': ''};
  return {};
}

function BackupNightInfo({backup, cut}: {backup?: BackupInfo | null; cut?: PreviewCut | null}): ReactElement {
  const f = resolveBackupFacts(backup);
  const newest = f.copies[0] ?? null;
  const kept = cut ? Math.floor(cut.facts / 2) : null;
  return (
    <div className="pv-info">
      <div className="pv-pi">
        <div className="pv-pi-row" {...factCutAttrs(0, kept)}>
          <span className="pv-pi-k">Last copy</span>
          <span className="pv-pi-v">
            {newest ? (
              <>
                <span className="pv-pi-strong">{newest.time}</span>
                <span className="pv-mu"> · {newest.size}</span>
              </>
            ) : (
              'None yet'
            )}
          </span>
        </div>
        <div className="pv-pi-row" {...factCutAttrs(1, kept)}>
          <span className="pv-pi-k">Runs</span>
          <span className="pv-pi-v">At {f.taskTime} each night, and after Rocket League closes</span>
        </div>
        <div className="pv-pi-row" {...factCutAttrs(2, kept)}>
          <span className="pv-pi-k">PC off at {f.taskHourShort}</span>
          <span className="pv-pi-v">The night copy runs when the PC is next on</span>
        </div>
        <div className="pv-pi-row" {...factCutAttrs(3, kept)}>
          <span className="pv-pi-k">At app start</span>
          <span className="pv-pi-v">A new copy when the newest is over {f.catchUpHours} hours old</span>
        </div>
        <div className="pv-pi-row" {...factCutAttrs(0, kept)}>
          <span className="pv-pi-k">One copy</span>
          <span className="pv-pi-v">Matches, Journal entries, reports and settings</span>
        </div>
        <div className="pv-pi-row" {...factCutAttrs(1, kept)}>
          <span className="pv-pi-k">Checked</span>
          <span className="pv-pi-v">A copy counts only after its database passes a check</span>
        </div>
        <div className="pv-pi-row" {...factCutAttrs(2, kept)}>
          <span className="pv-pi-k">Kept</span>
          <span className="pv-pi-v">The newest, one a day old, one a week old</span>
        </div>
        <div className="pv-pi-row" {...factCutAttrs(3, kept)}>
          <span className="pv-pi-k">Off</span>
          <span className="pv-pi-v">No copies and no nightly task. Earlier copies stay.</span>
        </div>
      </div>
    </div>
  );
}

function BackupFolderInfo({backup, cut}: {backup?: BackupInfo | null; cut?: PreviewCut | null}): ReactElement {
  const f = resolveBackupFacts(backup);
  const keptFacts = cut ? cut.facts : null;
  return (
    <div className="pv-info">
      <div className="pv-tree">
        <div className="pv-tree-path">{f.folder}</div>
        {f.copies.length > 0 ? (
          <div className="pv-tree-list">
            {f.copies.map((copy, idx) => {
              const isNewest = idx === 0;
              const isLast = f.copies.length > 1 && idx === f.copies.length - 1;
              return (
                <div key={copy.name} data-cut={cut && idx >= cut.copies ? '' : undefined}>
                  <div className={isNewest ? 'pv-tree-row is-newest' : 'pv-tree-row'}>
                    <span>{copy.name}</span>
                    <span className="pv-mu">{copy.time}</span>
                    {isNewest ? (
                      <span className="pv-now">Newest</span>
                    ) : isLast ? (
                      <span className="pv-mu">Oldest shown</span>
                    ) : null}
                  </div>
                  {isNewest && copy.parts.length > 0 ? (
                    <div className="pv-tree-sub">
                      {copy.parts.map(part => (
                        <span key={part}>{part}</span>
                      ))}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        ) : (
          <div className="pv-tree-empty">{noCopiesText(backup?.other_copies_here)}</div>
        )}
      </div>
      <div className="pv-pi">
        <div className="pv-pi-row" {...factCutAttrs(0, keptFacts)}>
          <span className="pv-pi-k">Any folder</span>
          <span className="pv-pi-v">This PC, another drive, your network or a cloud folder</span>
        </div>
        <div className="pv-pi-row" {...factCutAttrs(1, keptFacts)}>
          <span className="pv-pi-k">Folder gone</span>
          <span className="pv-pi-v">No copy until its drive or folder is back</span>
        </div>
        <div className="pv-pi-row" {...factCutAttrs(2, keptFacts)}>
          <span className="pv-pi-k">Damaged database</span>
          <span className="pv-pi-v">Its stop screen has a button that opens Restore a backup</span>
        </div>
      </div>
    </div>
  );
}

// ---- floating panel

export interface SettingPreviewPanelProps {
  previewKey: PreviewKey;
  currentValue: boolean | LobbyRecords;
  open: boolean;
  /** Twin mode (2 columns): covers the partner card exactly, figures stacked on the left. */
  twin: boolean;
  positionStyle: CSSProperties;
  innerWidth?: number | null;
  /** Twin figure box size (whole pixels), computed from the partner card's rectangle. */
  figureSize?: {w: number; h: number} | null;
  /** One-column facts panel: the normal layout, or the tight one when the normal fits on neither side. */
  fit?: 'normal' | 'tight' | null;
  /** Whole-row cut of a tight facts panel when it does not fit its room; null when uncut. */
  cut?: PreviewCut | null;
  backup?: BackupInfo | null;
  playSeq: number;
  panelRef?: RefObject<HTMLDivElement | null>;
}

export function SettingPreviewPanel({
  previewKey,
  currentValue,
  open,
  twin,
  positionStyle,
  innerWidth,
  figureSize,
  fit,
  cut,
  backup,
  playSeq,
  panelRef,
}: SettingPreviewPanelProps): ReactElement {
  const spec = PREVIEW_SPECS[previewKey];
  const reducedMotion = useReducedMotion();
  const [phase, setPhase] = useState<'entering' | 'open' | 'closing'>(() =>
    reducedMotion ? (open ? 'open' : 'closing') : open ? 'entering' : 'closing',
  );

  useEffect(() => {
    if (reducedMotion) {
      setPhase(open ? 'open' : 'closing');
      return;
    }
    if (!open) {
      setPhase('closing');
      return;
    }
    if (phase === 'open') return;
    let frame1 = 0;
    let frame2 = 0;
    frame1 = requestAnimationFrame(() => {
      frame2 = requestAnimationFrame(() => setPhase('open'));
    });
    return () => {
      cancelAnimationFrame(frame1);
      cancelAnimationFrame(frame2);
    };
  }, [open, reducedMotion, phase]);

  const three = spec.options.length === 3;
  const isSide = twin && !spec.info;
  const figSizeStyle: CSSProperties | undefined =
    isSide && figureSize ? {width: figureSize.w, height: figureSize.h} : undefined;

  const isCut = !twin && Boolean(spec.info) && (fit ?? 'tight') === 'tight' && cut != null;
  const activeCut = isCut ? cut : null;

  const body = spec.info === 'backup' ? (
    <BackupNightInfo backup={backup} cut={activeCut} />
  ) : spec.info === 'backup_dir' ? (
    <BackupFolderInfo backup={backup} cut={activeCut} />
  ) : (
    <div className={isSide ? 'pv-pair is-side' : three ? 'pv-pair is-across is-three' : 'pv-pair is-across'}>
      {spec.options.map(option => {
        const isNow = option.value === currentValue;
        const Clip = option.pillCrop ? OverlaySteps : ClipViewport;
        const viewport = option.band ? (
          <BandViewport option={option} isNow={isNow} sizeStyle={figSizeStyle} />
        ) : (
          <Clip
            option={option}
            isNow={isNow}
            open={open}
            reducedMotion={reducedMotion}
            playSeq={playSeq}
            sizeStyle={
              wideBoxStyle(option.crop, isSide && figureSize ? figureSize.h : null) ?? figSizeStyle
            }
          />
        );
        const labelEl = (
          <figcaption className="pv-lab">
            <span>{option.label}</span>
            {isNow ? <span className="pv-now">Now</span> : null}
          </figcaption>
        );
        const capEl = <p className="pv-cap">{option.caption}</p>;
        return (
          <figure className="pv-fig" key={`${previewKey}-${String(option.value)}`}>
            {isSide ? (
              <>
                {viewport}
                <div className="pv-txt">
                  {labelEl}
                  {capEl}
                </div>
              </>
            ) : (
              <>
                {labelEl}
                {viewport}
                {capEl}
              </>
            )}
          </figure>
        );
      })}
    </div>
  );

  return (
    <div
      ref={panelRef}
      className={twin ? 'pv pv-twin' : 'pv pv-one'}
      aria-hidden="true"
      inert={true}
      data-preview-key={previewKey}
      data-state={phase}
      data-layout={spec.info ? 'info' : isSide ? 'side' : 'across'}
      data-fit={!twin && spec.info ? (fit ?? 'tight') : undefined}
      data-shown-rows={activeCut ? activeCut.facts : undefined}
      data-shown-copies={activeCut && spec.info === 'backup_dir' ? activeCut.copies : undefined}
      style={positionStyle}
    >
      {twin ? (
        <div className="pv-k">
          <div className="pv-c">
            <p className="pv-title">{spec.rowLabel}</p>
            <div className="pv-body">{body}</div>
          </div>
        </div>
      ) : (
        <div className="pv-in" style={innerWidth ? {width: innerWidth} : undefined}>
          <p className="pv-title">{spec.rowLabel}</p>
          <div className="pv-body">{body}</div>
        </div>
      )}
    </div>
  );
}
