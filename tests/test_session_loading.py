"""The Session page's first load shows grey boxes (.backpost-skeleton) only after the page waited
200 ms on screen for its answer, then for 400 ms at least (ui/src/surfaces/sessionLoading.ts on ui/src/loading.ts).
The surface is drawn at the app's start with every page, long before the owner opens it, so the wait starts when the
page is on screen: a 30 ms load after a click on the Session tab never shows a box.

Run under Node's type stripping (tests/helpers_node_ts.py) with a fake clock (setTimeout, clearTimeout,
performance.now: no real sleep), a fake IntersectionObserver (show(true) is the page opening) and the small hook runner
of tests/test_loading_delay.py in place of React."""
from __future__ import annotations

import pytest

from helpers_node_ts import run_ts

# Each case: steps [time in ms, what happens, ...]; "show" / "hide" the page, "answer" (the first answer came),
# "read" only. The hook's value is recorded after each step.
SCRIPT = r"""
let t = 0, seq = 0, timers = [], observers = [];
globalThis.setTimeout = (fn, ms) => { const id = ++seq; timers.push({id, at: t + ms, fn}); return id; };
globalThis.clearTimeout = id => { timers = timers.filter(x => x.id !== id); };
Object.defineProperty(globalThis, 'performance', {value: {now: () => t}, configurable: true, writable: true});
class FakeObserver {
  constructor(cb) { this.cb = cb; this.els = []; observers.push(this); }
  observe(el) { this.els.push(el); }
  disconnect() { observers = observers.filter(o => o !== this); }
}
const onScreen = visible => { for (const o of [...observers]) o.cb(o.els.map(el => ({target: el, isIntersecting: visible}))); };
const advance = to => {
  for (;;) {
    timers.sort((a, b) => a.at - b.at || a.id - b.id);
    const next = timers[0];
    if (!next || next.at > to) break;
    timers.shift(); t = next.at; next.fn();
  }
  t = to;
};
function mount(hook, props) {
  const slots = []; let at = 0, queue = [], rendering = false, again = false, value, cur = props;
  const render = () => {
    if (rendering) { again = true; return; }
    rendering = true;
    do {
      again = false; at = 0; queue = [];
      value = hook(cur);
      const run = queue;
      for (const k of run) { const s = slots[k]; if (s.cleanup) s.cleanup(); const c = s.fn(); s.cleanup = typeof c === 'function' ? c : null; }
    } while (again);
    rendering = false;
  };
  globalThis.__react = {
    useState(init) { const k = at++; if (!slots[k]) slots[k] = {v: init}; const s = slots[k];
      return [s.v, v => { const n = typeof v === 'function' ? v(s.v) : v; if (!Object.is(n, s.v)) { s.v = n; render(); } }]; },
    useRef(init) { const k = at++; if (!slots[k]) slots[k] = {current: init}; return slots[k]; },
    useEffect(fn, deps) { const k = at++; const s = slots[k];
      if (!s) { slots[k] = {fn, deps, cleanup: null}; queue.push(k); }
      else if (deps.some((d, i) => !Object.is(d, s.deps[i]))) { s.fn = fn; s.deps = deps; queue.push(k); } },
  };
  render();
  return {get value() { return value; }, set(p) { cur = p; render(); },
          unmount() { for (const s of slots) if (s && s.cleanup) s.cleanup(); }};
}
const page = {id: 'sx-page'};
const run = (steps, {observer = true} = {}) => {
  t = 0; timers = []; observers = [];
  const saved = globalThis.IntersectionObserver;
  if (observer) globalThis.IntersectionObserver = FakeObserver; else delete globalThis.IntersectionObserver;
  // the app's start: the page is drawn (hidden), its first answer not asked for yet
  const h = mount(p => m.useLoadingBoxes(p.el, p.waiting), {el: page, waiting: true});
  const seen = [];
  for (const [when, what] of steps) {
    advance(when);
    if (what === 'show') onScreen(true);
    if (what === 'hide') onScreen(false);
    if (what === 'answer') h.set({el: page, waiting: false});
    seen.push([when, h.value]);
  }
  h.unmount();
  globalThis.IntersectionObserver = saved;
  return {seen, left: timers.length, watching: observers.length};
};
out({
  // the tab opened 5 s after the start; the answer came 30 ms later
  quick: run([[0, 'read'], [5000, 'show'], [5030, 'answer'], [5300, 'read'], [6000, 'read']]),
  // the tab opened at 1 s; the answer took 250 ms
  slow: run([[1000, 'show'], [1199, 'read'], [1200, 'read'], [1250, 'answer'], [1599, 'read'], [1600, 'read']]),
  // the tab opened and closed again before 200 ms: no box, and none later while the page is hidden
  away: run([[0, 'show'], [150, 'hide'], [400, 'read'], [3000, 'read']]),
  // a host with no IntersectionObserver: the wait counts from the start, as the hook alone does
  bare: run([[199, 'read'], [200, 'read'], [230, 'answer'], [600, 'read']], {observer: false}),
});
"""


@pytest.fixture(scope="module")
def got():
    return run_ts("surfaces/sessionLoading.ts", SCRIPT)


def test_session_loading_boxes_never_show_for_a_30_ms_load(got):
    """The page sat hidden for 5 s with no answer (drawn at the app's start); the owner opens it and the answer comes
    30 ms later: no box at any time, no timer left."""
    assert [v for _, v in got["quick"]["seen"]] == [False] * 5, got["quick"]
    assert got["quick"]["left"] == 0 and got["quick"]["watching"] == 0, got["quick"]


def test_session_loading_boxes_show_200_ms_after_the_page_opens_and_stay_400_ms(got):
    assert got["slow"]["seen"] == [[1000, False], [1199, False], [1200, True], [1250, True], [1599, True],
                                   [1600, False]], got["slow"]


def test_session_loading_boxes_wait_for_the_page_to_be_on_screen(got):
    assert [v for _, v in got["away"]["seen"]] == [False] * 4, got["away"]
    assert got["bare"]["seen"] == [[199, False], [200, True], [230, True], [600, False]], got["bare"]
