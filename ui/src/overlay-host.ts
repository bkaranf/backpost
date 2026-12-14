// The overlay page's host contract (it replaces backpost/static/debrief/debrief.js). Every overlay window loads
// debrief.html, which loads this bundle; the window draws the one surface its hash names (#surface=pill|sheet|scrim).
// This file keeps what backpost/debriefwin.py reads and calls: window.backpost (load, op, card), window.__painted,
// window.__repaint, window.__overflow and body[data-overflow], body[data-state] and body[data-mood]; the report and
// the ops the host sends; the keys and clicks that close the sheet. The surfaces draw every line as React text
// (a name, a playlist or a stat label made of tags shows as its own characters).
import {update} from './mount';
import {callWith} from './bridge';
import {highlightsOf} from './surfaces/Highlight';
import {modeOf} from './gameLabel';
import {hintDevice} from './surfaces/KeyHint';

/* eslint-disable @typescript-eslint/no-explicit-any */
type A = any;

declare global {
  interface Window {
    backpost?: {load(p: unknown): void; op(msg: unknown): void; card(): number | null};
    __painted?: boolean;
    __repaint?: () => void;
    __overflow?: string;
  }
}

export function startOverlay(): void {
  const surface = new URLSearchParams(location.hash.slice(1)).get('surface') || 'pill';
  document.body.dataset.surface = surface;
  const el = (id: string): HTMLElement | null => document.getElementById(id);
  let payload: A = null, sheetOpen = false;
  // `reportPad`, the open-in-app button, and `device`, the last input device, ride on the chords op too
  let chords: A = {report: null, hide: null, pad: '', reportPad: '', device: 'keyboard'}, lastPill: A = {state: 'ready'};  // The sheet opens by the chord only
  const root = document.documentElement;
  function zoom(): void {
    root.style.zoom = String(surface === 'scrim' ? 1 : innerWidth / (surface === 'sheet' ? 720 : 360));  // The brand boxes
  }
  addEventListener('resize', zoom);
  zoom();
  // The background opacity (0.90-1.00) is the card alpha; it rides on the chords op
  function look(msg: A): void {
    if (typeof msg.opacity === 'number') root.style.setProperty('--ov-o', Math.max(0.9, Math.min(1, msg.opacity)).toFixed(3));
  }
  // The overflow guard: whatever runs over its box outside the pill's host is listed in body[data-overflow] (empty
  // when clean), and debriefwin logs it as "debrief: overflow <list>". The pill fits its own lines and reports what
  // is still cut (pillOver).
  const shown = (node: Element): boolean => node.getClientRects().length > 0;
  const scrolls = (node: Element): boolean => /auto|scroll/.test(getComputedStyle(node).overflowY) && node.scrollWidth <= node.clientWidth + 1;
  const over = (node: Element): boolean => node.scrollWidth > node.clientWidth + 1 || node.scrollHeight > node.clientHeight + 1;
  const inPill = (node: Element): boolean => !!node.closest?.('[data-ui-surface="pill"]');
  let pillSeq = 0, pillDone = 0, pillWait: {seq: number; go(): void}[] = [], pillOver: string[] = [];
  function pillCommitted(seq: number, list: unknown): void {
    pillDone = Math.max(pillDone, seq);
    pillOver = Array.isArray(list) ? list : [];
    const ready = pillWait.filter(item => item.seq <= pillDone);
    pillWait = pillWait.filter(item => item.seq > pillDone);
    fit();
    ready.forEach(item => item.go());
  }
  const pillCommit = (): Promise<void> => new Promise(go => { if (pillDone >= pillSeq) go(); else pillWait.push({seq: pillSeq, go}); });
  let reported: string | null = null;
  function fit(): void {
    const still: string[] = [];
    for (const node of document.querySelectorAll('body *')) {
      if (inPill(node)) continue;
      if (!shown(node) || getComputedStyle(node).display === 'inline' || !node.textContent?.trim() || !over(node)) continue;
      if (scrolls(node)) continue;  // A goal list longer than its box scrolls; that is not overflow
      const name = node.id ? `#${node.id}` : `.${String(node.className).trim().split(/\s+/).join('.')}`;
      if (!still.includes(name)) still.push(name);
    }
    const ready = el('ready');
    if (ready && shown(ready)) for (const name of pillOver) if (!still.includes(name)) still.push(name);
    document.body.dataset.overflow = still.join(',');
    window.__overflow = still.length && still.join(',') !== reported ? `debrief: overflow ${still.join(',')}` : '';
    reported = still.join(',');
  }
  addEventListener('resize', fit);
  void document.fonts.ready.then(fit);
  document.fonts.addEventListener?.('loadingdone', () => fit());
  // The host calls painted() again (window.__repaint) after each placement of a hidden surface; only the newest
  // call's frame chain may set the flag. The chain waits for the newest render's commit (the surface reports it with
  // its faces loaded and its fit done), then fonts.ready and two frames.
  let paints = 0;
  function painted(): void {
    const mine = ++paints;
    window.__painted = false;
    const frame = (): Promise<number> => new Promise(go => requestAnimationFrame(go));
    const commit = (): Promise<unknown> => (surface === 'pill' ? pillCommit() : uiCommit()).then(frame);
    // A pill with no report yet is never a painted frame; the load of the report starts this chain again
    if (surface === 'pill' && !pillHasReport()) return;
    requestAnimationFrame(() => {
      void commit().then(() => document.fonts.ready).then(() => requestAnimationFrame(() => requestAnimationFrame(() => {
        if (mine === paints) window.__painted = true;
      })));
    });
  }
  window.__repaint = painted;
  function layers(state: string): void {
    document.body.dataset.state = state;
    document.querySelectorAll<HTMLElement>('[data-layer]').forEach(node => {
      if (!node.closest('[data-ui-surface]')) node.classList.toggle('active', (node.dataset.layer || '').split(' ').includes(state));
    });
    fit();
    painted();
  }
  const chordKeys = (name: string): string[] => (Array.isArray(chords[name]) ? chords[name]
    : String(chords[name] || '').split('+').filter(Boolean).map((key: string) => key.charAt(0).toUpperCase() + key.slice(1)));
  // The pill is the result (overtime and an early end marked), one line of the report and
  // the chord that opens the sheet. Stats only: the line is the match's first stat highlight; without one, the
  // live report's own counts (pill_fact, "2 goals · 3 saves"); else no line. An abandoned match has no line.
  const PILL_HINT = 'opens the report';
  function resultData(value: A): A {
    if (typeof value === 'string') {
      const match = value.match(/^(win|loss|draw)\s+(\d+)[–-](\d+)/i);
      return match ? {word: match[1], own: Number(match[2]), opp: Number(match[3]), ended_early: /Ended early/.test(value)} : null;
    }
    return value && typeof value === 'object' && value.word != null && value.own != null && value.opp != null ? value : null;
  }
  // The first muted mark is the mode, "1v1" to "4v4", from the report's meta.mode (the engine already falls back
  // to the playlist's mode); else from the playlist id or label (gameLabel.modeOf). Never "0v0" or "other".
  function modeMark(meta: A): string {
    if (!meta || typeof meta !== 'object') return '';
    const mode = typeof meta.mode === 'string' && /^[1-4]v[1-4]$/.test(meta.mode) ? meta.mode : null;
    return mode || modeOf({playlist_id: typeof meta.playlist_id === 'number' ? meta.playlist_id : null,
      playlist: typeof meta.playlist === 'string' ? meta.playlist : null}) || '';
  }
  // The ring that fills over the pill's on-screen time. The engine sends {op: 'pill_timer', ms, total_ms} each
  // time the count starts or resumes (only on-screen time counts); a hide or the sheet stops it where it is.
  let ring = {total: 10000, left: 10000, running: false, at: 0, run: 0};
  function ringStop(): void {
    if (!ring.running) return;
    ring = {...ring, left: Math.max(0, ring.left - (performance.now() - ring.at)), running: false};
  }
  const ringProps = (): A => ({total: ring.total, left: Math.round(ring.left), running: ring.running, run: ring.run});
  // true once the loaded payload has something for line 1; until then the pill window reports no painted frame
  const pillHasReport = (): boolean => !!payload && (!!payload.result?.abandoned || !!resultData(payload.result));
  function pillProps(): A {
    const abandoned = !!payload?.result?.abandoned, data = abandoned ? null : resultData(payload?.result);
    const word = data ? String(data.word) : '';
    const marks: string[] = [];
    const mode = data ? modeMark(payload?.meta) : '';
    if (mode) marks.push(mode);
    if (data && (data.overtime === true || payload?.result?.overtime === true)) marks.push('Overtime');
    if (data && data.ended_early === true) marks.push('Ended early');
    const shownWord = word ? word.charAt(0).toUpperCase() + word.slice(1).toLowerCase() : '';
    const first = abandoned ? null : (highlightsOf(payload?.highlights) ?? [])[0] ?? null;
    const fact = !abandoned && typeof payload?.pill_fact === 'string' ? payload.pill_fact : '';
    const replayHint = !abandoned && payload?.unsaved_replay === true && typeof payload?.replay_hint === 'string'
      ? payload.replay_hint
      : '';
    return {word: shownWord, own: data ? Number(data.own) : null, opp: data ? Number(data.opp) : null,
      title: abandoned ? 'Match abandoned' : '', marks, highlight: first, line: first ? '' : fact, replayHint,
      keys: chordKeys('hide'), hint: PILL_HINT, pad: typeof chords.pad === 'string' ? chords.pad : '', device: chords.device, ring: ringProps(), seq: pillSeq,
      onCommit: pillCommitted};
  }
  // The engine hides the pill window after its 10 s on screen, at once: the page plays no exit.
  function renderPill(msg: A): void {
    lastPill = msg;
    if (msg.state === 'ready' && surface === 'pill') {
      pillSeq++;
      update('pill', pillProps());
    }
    layers(msg.state);
  }
  // The sheet and the scrim. renderSheet hands the sheet everything it draws from; the surface owns the goal list.
  let uiSeq = 0, uiDone = 0, uiWait: {seq: number; go(): void}[] = [];
  function uiCommitted(seq: number, state?: string): void {
    uiDone = Math.max(uiDone, seq);
    if (surface === 'sheet' && sheetOpen && state) document.body.dataset.state = state;
    const ready = uiWait.filter(item => item.seq <= uiDone);
    uiWait = uiWait.filter(item => item.seq > uiDone);
    fit();
    ready.forEach(item => item.go());
  }
  const uiCommit = (): Promise<void> => new Promise(go => { if (uiDone >= uiSeq) go(); else uiWait.push({seq: uiSeq, go}); });
  let hint = '', hadFocus = false;
  function renderSheet(): void {
    if (surface !== 'sheet') return;
    uiSeq++;
    update('sheet', {payload, chords: {hide: chordKeys('hide'), report: chordKeys('report')},
      pads: {sheet: chords.pad, report: chords.reportPad}, device: chords.device, open: sheetOpen, hint, seq: uiSeq, onCommit: uiCommitted,
      onClose: () => pageClose('esc')});
  }
  function renderScrim(): void {
    if (surface !== 'scrim') return;
    uiSeq++;
    update('scrim', {seq: uiSeq, onCommit: uiCommitted});
  }
  function load(p: unknown): void {
    if (!p || typeof p !== 'object') return;
    // A new match starts its ring empty (the warm host keeps this page from one match to the next)
    if ((p as A).match_guid !== payload?.match_guid) ring = {total: 10000, left: 10000, running: false, at: 0, run: ring.run + 1};
    payload = p;
    const ownBlue = payload.result?.owner_team === 0;
    root.style.setProperty('--you', ownBlue ? 'var(--blue)' : 'var(--orange)');
    root.style.setProperty('--them', ownBlue ? 'var(--orange)' : 'var(--blue)');
    renderSheet();
    if (sheetOpen) painted(); else renderPill(lastPill);
    fit();
  }
  function op(msg: A): void {
    if (!msg || typeof msg !== 'object') return;
    switch (msg.op) {
      case 'pill':
        sheetOpen = false; renderSheet();
        renderPill(msg);
        break;
      case 'pill_timer':  // The ring fills from the time already shown to full at the hide
        if (typeof msg.ms === 'number' && isFinite(msg.ms) && typeof msg.total_ms === 'number' && msg.total_ms > 0) {
          const total = msg.total_ms, left = Math.max(0, Math.min(total, msg.ms));
          ring = {total, left, running: left > 0, at: performance.now(), run: ring.run + 1};
          if (surface === 'pill' && lastPill.state === 'ready') { pillSeq++; update('pill', pillProps()); }
        }
        break;
      case 'chords':
        chords = {report: msg.report, hide: msg.hide, pad: typeof msg.pad === 'string' ? msg.pad : '',
          reportPad: typeof msg.report_pad === 'string' ? msg.report_pad : '', device: hintDevice(msg.device)};
        look(msg); renderSheet();
        if (surface === 'pill' && !sheetOpen) renderPill(lastPill); else fit();  // The pill names the sheet chord
        break;
      case 'sheet':
        if (surface === 'pill' && msg.open) { ringStop(); renderPill(lastPill); }  // The sheet covers the pill
        if (!sheetOpen) { hint = ''; hadFocus = document.hasFocus(); }
        sheetOpen = !!msg.open;
        renderSheet();
        if (sheetOpen) painted();
        break;
      case 'hint':  // Windows refused the sheet the focus: one line on how to get the mouse
        hint = String(msg.text || '');
        renderSheet();
        break;
      case 'hide': case 'quit':
        sheetOpen = false; renderSheet();
        if (surface === 'pill' && ring.running) { ringStop(); renderPill(lastPill); }  // The count pauses
        break;
    }
  }
  // While the sheet holds the focus, Esc (or the sheet's Close), any driving key or a click outside the card asks
  // the host to close it (pywebview js_api page_close); modifier keys alone never close. A blur is only reported ('blur'): the sheet stays open until the owner closes it.
  const MODIFIERS = new Set(['Control', 'Shift', 'Alt', 'AltGraph', 'Meta', 'OS', 'CapsLock', 'NumLock', 'Fn']);
  function pageClose(reason: string): void {
    if (surface !== 'sheet' || !sheetOpen) return;
    sheetOpen = false; hadFocus = false; renderSheet();
    void callWith({log: false}, 'page_close', reason);  // The wrapper; no bridge: the chord still closes it
  }
  addEventListener('focus', () => { if (sheetOpen) hadFocus = true; });
  addEventListener('blur', () => {
    if (surface !== 'sheet' || !sheetOpen || !hadFocus) return;
    void callWith({log: false}, 'page_close', 'blur');  // The wrapper; no bridge: nothing to report
  });
  addEventListener('keydown', event => {
    if (surface !== 'sheet' || !sheetOpen) return;
    if (MODIFIERS.has(event.key) || event.ctrlKey || event.altKey || event.metaKey) return;
    event.preventDefault();
    hadFocus = true;
    pageClose(event.key === 'Escape' ? 'esc' : 'key');
  }, true);
  document.addEventListener('pointerdown', event => {
    if (sheetOpen && !(event.target as Element | null)?.closest?.('.sheet')) pageClose('outside');
  }, true);
  // The shown pill card's height on the 1920 x 1080 stage; debriefwin sizes the pill window to it
  function card(): number | null {
    const node = [...document.querySelectorAll('.pill')].find(n => n.getClientRects().length);
    if (!node) return null;
    const box = node.getBoundingClientRect();
    return box.width > 0 ? Math.round(box.height * 360 / box.width * 100) / 100 : null;
  }
  window.backpost = {load, op, card};
  if (surface === 'pill') renderPill(lastPill);
  else { renderSheet(); renderScrim(); layers('ready'); }
}
