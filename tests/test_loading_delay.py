"""Skeleton shapes after 0.2 s, one mechanism: ui/src/loading.ts
useDelayedBusy under Node's type stripping, with a fake clock (no real sleep) and a small hook runner in place of
React. The hook is true only after a load held for 200 ms, then for 400 ms at least; a fast load never shows the
shapes. A screen change (a page or the window shown or hidden) drops the shapes
and counts a running wait again from then, so a page counts its wait only from the moment it came on screen."""
from __future__ import annotations

import pytest

from helpers_node_ts import run_ts

# One run: a fake clock (setTimeout, clearTimeout, performance.now) and a hook runner that renders the hook again on
# each state change and runs its effects after each render, as React does. Each case records the hook's value at the
# given times: [time in ms, busy (true, false or null for no change)].
SCRIPT = r"""
let t = 0, seq = 0, timers = [];
globalThis.setTimeout = (fn, ms) => { const id = ++seq; timers.push({id, at: t + ms, fn}); return id; };
globalThis.clearTimeout = id => { timers = timers.filter(x => x.id !== id); };
Object.defineProperty(globalThis, 'performance', {value: {now: () => t}, configurable: true, writable: true});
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
// a step's change: true or false (the load state), null (none), or parts joined by '+' in their order: 'screen' (the
// screen changed, as the watch calls it), 'true', 'false'
const act = (h, change) => {
  if (change === null) return;
  if (typeof change === 'boolean') { h.set(change); return; }
  for (const part of change.split('+')) { if (part === 'screen') m.screenChanged(); else h.set(part === 'true'); }
};
const run = (steps, args = []) => {
  t = 0; timers = [];
  const h = mount(p => m.useDelayedBusy(p, ...args), false);
  const seen = [];
  for (const [when, change] of steps) { advance(when); act(h, change); seen.push([when, h.value]); }
  h.unmount();
  return {seen, left: timers.length};
};
// the timer alone, with a clock passed in: no wait at a delay of 0
const clock = {now: () => t, set: (fn, ms) => globalThis.setTimeout(fn, ms), clear: id => globalThis.clearTimeout(id)};
t = 0; timers = [];
const shows = [];
const bare = m.busyTimer(v => shows.push([t, v]), clock);
bare.set(true, 0, 100); advance(50); bare.set(false, 0, 100); advance(500);
// The screen cases run before the watch below starts (no document yet: the hook starts no watch)
const screen = {
  // the page came on screen 100 ms after its hidden shapes came, its list already in (both orders of one commit)
  dataThenScreen: run([[0, true], [200, null], [300, 'false+screen'], [301, null], [600, null], [1000, null]]),
  screenThenData: run([[0, true], [200, null], [300, 'screen+false'], [500, null], [600, null]]),
  // the page came on screen with its list still on the way: the wait counts from then, the least time holds
  late: run([[0, true], [200, null], [300, 'screen'], [499, null], [500, null], [550, false], [899, null], [900, null]]),
  counting: run([[0, true], [150, 'screen'], [200, null], [349, null], [350, null]]),
  holding: run([[0, true], [200, null], [250, false], [300, 'screen'], [600, null]]),
  idle: run([[0, false], [100, 'screen'], [1000, null]]),
  zero: run([[0, true], [50, 'screen'], [60, null]], [0, 100]),
};
// the watch, on a stand-in document and MutationObserver: the hook that mounts next starts it
let onVisible = null, onRecords = null;
globalThis.document = {addEventListener(type, fn) { if (type === 'visibilitychange') onVisible = fn; }};
globalThis.MutationObserver = class {
  constructor(fn) { onRecords = fn; }
  observe() {}
};
// an element: a surface host itself, or one that holds a host (a page, the Matches split), or neither (the status chip)
const node = (isHost, holdsHost) => ({matches: s => isHost && s === '[data-ui-surface]',
  querySelector: s => (holdsHost && s === '[data-ui-surface]' ? {} : null)});
t = 0; timers = [];
const w = mount(p => m.useDelayedBusy(p), false);
const watch = [];
const note = what => watch.push([what, t, w.value]);
w.set(true); advance(200); note('shown');
onRecords([{target: node(false, false)}]); note('no host');
onRecords([{target: node(false, false)}, {target: node(false, true)}]); note('page');
advance(400); note('page+200');
onRecords([{target: node(true, false)}]); note('host');
advance(600); note('host+200');
onVisible(); note('window');
w.set(false); advance(2000); note('done');
w.unmount();
onVisible();
out({
  screen,
  watch,
  watchLeft: timers.length,
  fast: run([[0, true], [30, false], [100, null], [1000, null]]),
  slow: run([[0, true], [199, null], [200, null], [250, false], [599, null], [600, null], [2000, null]]),
  long: run([[0, true], [200, null], [1000, false], [1001, null]]),
  back: run([[0, true], [200, null], [300, false], [400, true], [650, null], [900, false], [901, null]]),
  again: run([[0, true], [150, false], [160, true], [359, null], [360, null]]),
  gone: run([[0, true], [100, null]]),
  args: run([[0, true], [49, null], [50, null], [60, false], [149, null], [150, null]], [50, 100]),
  bare: shows,
});
"""


@pytest.fixture(scope="module")
def got():
    return run_ts("loading.ts", SCRIPT)


def test_skeleton_hook_never_shows_for_a_fast_load(got):
    """A 30 ms load: the hook stays false the whole time, and no timer is left behind."""
    assert [v for _, v in got["fast"]["seen"]] == [False, False, False, False], got["fast"]
    assert got["fast"]["left"] == 0


def test_skeleton_hook_shows_after_200_ms_and_stays_400_ms(got):
    """A slow load: false until 200 ms, then true; the load ends at 250 ms, the shapes stay until 600 ms (400 ms once
    shown), then go."""
    assert got["slow"]["seen"] == [[0, False], [199, False], [200, True], [250, True], [599, True], [600, False],
                                   [2000, False]], got["slow"]
    assert got["long"]["seen"] == [[0, False], [200, True], [1000, False], [1001, False]], "past the least time: at once"


def test_skeleton_hook_keeps_the_shapes_when_the_load_comes_back(got):
    """Busy again inside the least time: the shapes stay, with no flash; a load that ends and comes back before the
    wait ended starts the wait again."""
    assert got["back"]["seen"] == [[0, False], [200, True], [300, True], [400, True], [650, True], [900, False],
                                   [901, False]], got["back"]
    assert got["again"]["seen"] == [[0, False], [150, False], [160, False], [359, False], [360, True]], got["again"]


def test_skeleton_hook_stops_its_timer_when_the_surface_leaves(got):
    assert got["gone"] == {"seen": [[0, False], [100, False]], "left": 0}


def test_skeleton_hook_takes_its_own_times(got):
    assert got["args"]["seen"] == [[0, False], [49, False], [50, True], [60, True], [149, True], [150, False]]
    assert got["bare"] == [[0, True], [100, False]], "a delay of 0 shows at once; the least time still holds"


def test_a_page_that_comes_on_screen_with_its_list_shows_no_shape(got):
    """The page was hidden while its wait ran out (the shapes came at 200 ms, unseen) and its list came in; it comes on
    screen at 300 ms: false at once, with no least time, whichever of the two the commit reports first."""
    assert got["screen"]["dataThenScreen"] == {
        "seen": [[0, False], [200, True], [300, False], [301, False], [600, False], [1000, False]], "left": 0}
    assert got["screen"]["screenThenData"] == {
        "seen": [[0, False], [200, True], [300, False], [500, False], [600, False]], "left": 0}


def test_a_page_that_comes_on_screen_still_loading_waits_200_ms_from_then(got):
    """On screen at 300 ms with the list still on its way: no shape until 500 ms, then shapes; the list comes at 550 ms
    and the shapes stay their 400 ms, to 900 ms. A change during the wait starts the wait again."""
    assert got["screen"]["late"]["seen"] == [[0, False], [200, True], [300, False], [499, False], [500, True],
                                             [550, True], [899, True], [900, False]], got["screen"]["late"]
    assert got["screen"]["counting"]["seen"] == [[0, False], [150, False], [200, False], [349, False], [350, True]]


def test_a_screen_change_drops_held_shapes_and_leaves_an_idle_hook_alone(got):
    """Shapes in their least time go at once on a screen change; an idle hook stays false with no timer; with no
    wait (a delay of 0) a load's shapes stay."""
    assert got["screen"]["holding"] == {"seen": [[0, False], [200, True], [250, True], [300, False], [600, False]],
                                        "left": 0}
    assert got["screen"]["idle"] == {"seen": [[0, False], [100, False], [1000, False]], "left": 0}
    assert got["screen"]["zero"]["seen"] == [[0, True], [50, True], [60, True]]
    # A page opened after its shapes' least time ran out while it was hidden shows no frame of them: drawn in the
    # browser, tests/test_hidden_pages_slow.py (matchesAfter).


def test_the_watch_reads_hidden_flips_of_pages_and_hosts_and_the_window(got):
    """A `hidden` flip on an element that holds no surface host (the status chip) changes nothing; one on a page (an
    element that holds a host) or on a host, and the window shown or hidden, drop the shapes and start the wait again.
    A hook that left is not touched. (The real page flips in the browser: tests/test_hidden_pages_slow.py.)"""
    assert got["watch"] == [["shown", 200, True], ["no host", 200, True], ["page", 200, False],
                            ["page+200", 400, True], ["host", 400, False], ["host+200", 600, True],
                            ["window", 600, False], ["done", 2000, False]], got["watch"]
    assert got["watchLeft"] == 0
