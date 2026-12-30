// The lobby window's host contract (the overlay host's fourth window, #surface=lobby). backpost/debriefwin.py
// calls window.backpost.load(data) with the page's data, window.__repaint() after each placement and reads window.__painted
// (the drawn frame) and window.backpost.card() (the card's height on the 1920 x 1080 stage, which sizes the window). No
// keys, no clicks: the window is click-through and never takes the focus. The overflow guard leaves its line in
// window.__overflow ("debrief: overflow <list>"), as the overlay host does.
import {update} from './mount';
import type {LobbyData} from './surfaces/Lobby';

const WIDTH = 312;  // The lobby box on the stage (backpost/debrief_ui.py LOBBY)

export function startLobby(): void {
  document.body.dataset.surface = 'lobby';
  const root = document.documentElement;
  const zoom = (): void => { root.style.zoom = String(innerWidth / WIDTH); };
  addEventListener('resize', zoom);
  zoom();
  let data: LobbyData | null = null;
  let seq = 0, done = 0, waits: {seq: number; go(): void}[] = [];
  const committed = (n: number): void => {
    done = Math.max(done, n);
    const ready = waits.filter(item => item.seq <= done);
    waits = waits.filter(item => item.seq > done);
    fit();
    ready.forEach(item => item.go());
  };
  const commit = (): Promise<void> => new Promise(go => { if (done >= seq) go(); else waits.push({seq, go}); });
  let reported = '';
  function fit(): void {
    const still: string[] = [];
    // A cut name (ellipsis) is by design; a row (its value column never shrinks) and the head must never be cut;
    // nor the key hint's line (its keycaps and words never shrink; one option, the longest line fits whole,
    // so a line over its box here is a fault)
    for (const node of document.querySelectorAll('.lb-nm, .lb-row, .lb-head, .lb-title, .lb-mmr, .lb-hint')) {
      if (node.getClientRects().length && (node.scrollWidth > node.clientWidth + 1) && !node.classList.contains('lb-nm')) {
        const name = `.${String(node.className).trim().split(/\s+/).join('.')}`;
        if (!still.includes(name)) still.push(name);
      }
    }
    document.body.dataset.overflow = still.join(',');
    window.__overflow = still.length && still.join(',') !== reported ? `debrief: overflow ${still.join(',')}` : '';
    reported = still.join(',');
  }
  function render(): void {
    seq++;
    update('lobby', {data, seq, onCommit: committed});
  }
  let paints = 0;
  function painted(): void {
    const mine = ++paints;
    window.__painted = false;
    const frame = (): Promise<number> => new Promise(go => requestAnimationFrame(go));
    if (!data) return;  // No data yet is never a painted frame
    requestAnimationFrame(() => {
      void commit().then(frame).then(() => document.fonts.ready).then(() => requestAnimationFrame(() => requestAnimationFrame(() => {
        if (mine === paints) window.__painted = true;
      })));
    });
  }
  window.__repaint = painted;
  function load(p: unknown): void {
    if (!p || typeof p !== 'object') return;
    data = p as LobbyData;
    render();
    painted();
  }
  function card(): number | null {
    const node = document.querySelector('.lb, .jn');  // The journal notice and the red one are drawn in this window too
    if (!node || !node.getClientRects().length) return null;
    const box = node.getBoundingClientRect();
    return box.width > 0 ? Math.round(box.height * WIDTH / box.width * 100) / 100 : null;
  }
  window.backpost = {load, op: () => undefined, card};
  void document.fonts.ready.then(fit);
  render();
}
