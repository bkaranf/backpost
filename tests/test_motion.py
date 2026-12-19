"""ui/src/motion.ts under Node's type stripping, with stubs for matchMedia,
getComputedStyle, Element.animate and document.startViewTransition: the tokens it reads, the keyframes it plays
(opacity and transform only), reduced motion (nothing plays, the update runs and every callback fires at once), the
cancel handle, the list stagger and the page swap (its bound on a window that draws no frame, and a hidden page).
The shell that uses it as drawn: test_motion_slow.py."""
from __future__ import annotations
import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
MOTION = (ROOT / "ui" / "src" / "motion.ts").as_uri()

# One run: each case sets the stubs, calls the helper and records what animate() got and what the handle did.
SCRIPT = r"""
const m = await import(process.argv[1]);
const TOKENS = {'--dur-page': '200ms', '--dur-fast': '120ms', '--dur-base': '180ms', '--dur-stagger': '30ms',
  '--ease-out': 'cubic-bezier(.23,1,.32,1)', '--ease-in': 'cubic-bezier(.4,0,1,1)'};
let reduce = false, tokens = TOKENS;
globalThis.matchMedia = q => ({matches: q === '(prefers-reduced-motion: reduce)' && reduce});
globalThis.getComputedStyle = () => ({getPropertyValue: n => tokens[n] ?? ''});
const el = () => {
  const e = {calls: [], cancelled: 0};
  e.animate = (frames, opts) => {
    let end;
    const a = {frames, opts, finished: new Promise((ok, no) => { end = {ok, no}; }), cancel() { e.cancelled++; end.no(new Error('abort')); }};
    a.finish = () => end.ok(a);
    e.calls.push(a);
    return a;
  };
  return e;
};
const tick = () => new Promise(r => setTimeout(r, 0));
const run = (kind) => { const e = el(); let done = 0; const h = m.enter(e, kind, () => done++); return {e, h, done: () => done, got: e.calls.map(c => ({frames: c.frames, opts: c.opts}))}; };
const out = {};
for (const kind of ['page', 'section', 'side-right', 'side-left', 'fade']) out[kind] = run(kind).got;
// reduced motion: nothing plays; the callback fires at once (before enter returns its handle) and finished is resolved
reduce = true;
for (const kind of ['page', 'side-right', 'fade']) {
  const r = run(kind);
  let resolved = false; r.h.finished.then(() => { resolved = true; });
  await tick();
  out['reduce-' + kind] = {plays: r.got.length, doneAtOnce: r.done(), animation: r.h.animation, resolved};
}
{ const e1 = el(), e2 = el(); let done = 0; m.enterAll([e1, e2], 'section', () => done++); out.reduceList = {plays: e1.calls.length + e2.calls.length, done}; }
reduce = false;
// the end: the callback fires once when the move ends, finished resolves, the handle holds no animation
{ const r = run('page'); const before = r.done(); r.e.calls[0].finish(); await tick(); out.ends = {before, after: r.done(), animation: r.h.animation}; }
// cancel: the animation is cancelled once, the callback fires once, a second cancel does nothing
{ const r = run('page'); const had = r.h.animation !== null; r.h.cancel(); r.h.cancel(); await tick();
  out.cancel = {had, cancelled: r.e.cancelled, done: r.done(), after: r.h.animation}; }
// a list: the first six one --dur-stagger apart, the rest with the sixth; one handle; onDone after the last
{ const items = Array.from({length: 8}, el); let done = 0; const h = m.enterAll(items, 'section', () => done++);
  out.list = {delays: items.map(i => i.calls[0].opts.delay), fills: items.map(i => i.calls[0].opts.fill), doneEarly: done};
  items.slice(0, 7).forEach(i => i.calls[0].finish()); await tick(); out.list.doneAfter7 = done;
  items[7].calls[0].finish(); await tick(); out.list.doneAfter8 = done;
  const again = Array.from({length: 3}, el); const h2 = m.enterAll(again, 'fade'); h2.cancel();
  out.list.cancelled = again.map(i => i.cancelled); }
// token reads: seconds, a bad value and a missing token fall back
tokens = {...TOKENS, '--dur-page': '.3s', '--dur-fast': 'soon'};
out.seconds = run('page').got[0].opts.duration;
out.bad = run('section').got[0].opts.duration;
tokens = {};
out.missing = run('page').got[0].opts;
// 0 ms (a token turned off): nothing plays, the callback fires
tokens = {...TOKENS, '--dur-page': '0ms'};
{ const r = run('page'); out.zero = {plays: r.got.length, animation: r.h.animation, done: r.done()}; }
tokens = TOKENS;
// no element and an element with no animate(): a handle that does nothing, the callback fires
{ let done = 0; out.none = [m.enter(null, 'page', () => done++).animation, m.enter({}, 'page', () => done++).animation]; out.noneDone = done; }

// swap: the page change as a View Transition
const vts = [], order = [];
const sheets = [];
globalThis.CSSStyleSheet = class { replaceSync(t) { this.text = t; } };
const root = {anims: [], cancelled: 0, animate(frames, opts) { root.anims.push({frames, opts}); return {cancel() { root.cancelled++; }}; }};
globalThis.document = {
  documentElement: root,
  get adoptedStyleSheets() { return sheets.slice(); },
  set adoptedStyleSheets(v) { sheets.length = 0; sheets.push(...v); },
  startViewTransition(update) {
    const vt = {update, called: false, skipped: false};
    vt.ready = new Promise((ok, no) => { vt.readyOk = ok; vt.readyNo = no; });
    vt.finished = new Promise(ok => { vt.finishedOk = ok; });
    vt.skipTransition = () => { vt.skipped = true; if (!vt.called) { vt.called = true; update(); } vt.readyNo(new Error('skip')); vt.finishedOk(); };
    // the next transition skips the running one (the browser's rule)
    const prev = vts[vts.length - 1];
    if (prev && !prev.skipped && !prev.done) prev.skipTransition();
    vts.push(vt);
    return vt;
  },
};
const host = {};
{ let done = 0; const h = m.swap(host, () => order.push('a'), () => done++);
  const vt = vts[0];
  out.swap = {moving: h.moving, calledBefore: order.length, sheetDuring: sheets.length, css: sheets[0] && sheets[0].text};
  vt.called = true; vt.update(); vt.readyOk(); await tick();
  out.swap.anims = root.anims.map(a => ({frames: a.frames, opts: a.opts}));
  const keptDuring = 2 - root.cancelled;
  vt.done = true; vt.finishedOk(); await tick();
  out.swap.done = done; out.swap.sheetAfter = sheets.length; out.swap.order = order.slice();
  out.swap.kept = {during: keptDuring, after: 2 - root.cancelled}; }
// a second swap before the first's update ran: both updates run, in order; the sheet stays until the last ends
{ order.length = 0; root.anims.length = 0; let done = 0;
  m.swap(host, () => order.push('first'), () => done++);
  m.swap(host, () => order.push('second'), () => done++);
  const [a, b] = vts.slice(-2);
  await tick();
  out.twice = {afterFirstSkipped: order.slice(), sheetWhileSecond: sheets.length};
  b.called = true; b.update(); b.readyOk(); await tick();
  b.done = true; b.finishedOk(); await tick();
  out.twice.order = order.slice(); out.twice.done = done; out.twice.sheetAfter = sheets.length; out.twice.anims = root.anims.length; }
// A window that draws no frame. The stub's transition calls the update only when a test says the frame came (or
// on a skip); the clock is injected: a timer with a delay is caught here and fired by hand, never scheduled
const realSet = globalThis.setTimeout, realClear = globalThis.clearTimeout, timers = [], cleared = [];
globalThis.setTimeout = (fn, ms, ...rest) => { if (!ms) return realSet(fn, ms, ...rest); timers.push({fn, ms}); return timers.length; };
globalThis.clearTimeout = id => { cleared.push(id); };
{ order.length = 0; const n = vts.length; let done = 0;
  const h = m.swap(host, () => order.push('late'), () => done++);
  const vt = vts[vts.length - 1], t = timers[timers.length - 1];
  await tick();
  out.noFrame = {moving: h.moving, transitions: vts.length - n, timers: timers.length, wait: t && t.ms, bound: m.SWAP_WAIT_MS,
                 before: order.slice()};
  t.fn(); await tick();  // the bound passes with no frame
  out.noFrame.skipped = vt.skipped; out.noFrame.order = order.slice(); out.noFrame.done = done; out.noFrame.sheetAfter = sheets.length; }
// the frame comes in time: the update runs, the bound is cleared, and a late timer does not cut the move
{ order.length = 0; let done = 0;
  m.swap(host, () => order.push('drawn'), () => done++);
  const vt = vts[vts.length - 1], id = timers.length, t = timers[id - 1];
  vt.called = true; vt.update(); vt.readyOk(); await tick();
  t.fn(); await tick();
  out.framed = {skipped: vt.skipped, order: order.slice(), cleared: cleared.includes(id)};
  vt.done = true; vt.finishedOk(); await tick();
  out.framed.done = done; out.framed.sheetAfter = sheets.length; }
globalThis.setTimeout = realSet; globalThis.clearTimeout = realClear;
// a hidden page: no transition; the update ran before swap returned; the callback fired; no sheet
globalThis.document.visibilityState = 'hidden';
{ order.length = 0; const n = vts.length; let done = 0; const h = m.swap(host, () => order.push('hidden'), () => done++);
  out.swapHidden = {moving: h.moving, order: order.slice(), done, transitions: vts.length - n, sheets: sheets.length}; }
delete globalThis.document.visibilityState;
// reduced motion: no transition; the update ran before swap returned; the callback fired; no sheet
reduce = true;
{ order.length = 0; const n = vts.length; let done = 0; const h = m.swap(host, () => order.push('now'), () => done++);
  out.swapReduced = {moving: h.moving, order: order.slice(), done, transitions: vts.length - n, sheets: sheets.length}; }
reduce = false;
// no host, or no API: the update runs at once
{ order.length = 0; let done = 0; m.swap(null, () => order.push('nohost'), () => done++);
  delete globalThis.document.startViewTransition; m.swap(host, () => order.push('noapi'), () => done++);
  out.swapNone = {order: order.slice(), done}; }
// no matchMedia (an old engine): not reduced
delete globalThis.matchMedia;
out.noMatchMedia = m.reducedMotion();
tokens = {};
out.tokenMs = m.tokenMs({}, '--dur-base', 1);
console.log(JSON.stringify(out));
"""


def _run() -> dict:
    node = shutil.which("node")
    assert node, "node is not on PATH"
    got = subprocess.run([node, "--input-type=module", "-e", SCRIPT, MOTION], capture_output=True, text=True,
                         encoding="utf-8", timeout=60, cwd=ROOT)
    assert got.returncode == 0, got.stderr[-1500:]
    return json.loads(got.stdout.strip().splitlines()[-1])


OUT = None


def out() -> dict:
    global OUT
    if OUT is None:
        OUT = _run()
    return OUT


EASE = "cubic-bezier(.23,1,.32,1)"
EASE_IN = "cubic-bezier(.4,0,1,1)"


def test_enter_plays_each_kind_from_the_tokens():
    o = out()
    want = {"page": ("translateY(8px)", 200), "section": ("translateY(4px)", 120),
            "side-right": ("translateX(12px)", 180), "side-left": ("translateX(-12px)", 180)}
    for kind, (start, ms) in want.items():
        assert o[kind] == [{"frames": [{"opacity": 0, "transform": start}, {"opacity": 1, "transform": "none"}],
                            "opts": {"duration": ms, "delay": 0, "easing": EASE, "fill": "none"}}], (kind, o[kind])
    assert o["fade"] == [{"frames": [{"opacity": 0}, {"opacity": 1}],
                          "opts": {"duration": 120, "delay": 0, "easing": EASE, "fill": "none"}}]


def test_only_opacity_and_transform_move():
    o = out()
    for kind in ("page", "section", "side-right", "side-left", "fade"):
        for frame in o[kind][0]["frames"]:
            assert set(frame) <= {"opacity", "transform"}, (kind, frame)
    for a in o["swap"]["anims"]:
        for frame in a["frames"]:
            assert set(frame) <= {"opacity", "transform"}, a


def test_reduced_motion_plays_nothing_and_the_callbacks_fire_at_once():
    o = out()
    for kind in ("reduce-page", "reduce-side-right", "reduce-fade"):
        assert o[kind] == {"plays": 0, "doneAtOnce": 1, "animation": None, "resolved": True}, (kind, o[kind])
    assert o["reduceList"] == {"plays": 0, "done": 1}, o["reduceList"]
    assert o["swapReduced"] == {"moving": False, "order": ["now"], "done": 1, "transitions": 0, "sheets": 0}, o["swapReduced"]
    assert o["noMatchMedia"] is False


def test_the_callback_fires_once_at_the_end_or_on_cancel():
    o = out()
    assert o["ends"] == {"before": 0, "after": 1, "animation": None}, o["ends"]
    assert o["cancel"] == {"had": True, "cancelled": 1, "done": 1, "after": None}, o["cancel"]
    assert o["zero"] == {"plays": 0, "animation": None, "done": 1}, o["zero"]
    assert o["none"] == [None, None] and o["noneDone"] == 2


def test_a_list_arrives_staggered_six_deep():
    lst = out()["list"]
    assert lst["delays"] == [0, 30, 60, 90, 120, 150, 150, 150], lst
    assert lst["fills"] == ["none"] + ["backwards"] * 7, "a waiting item is invisible, not drawn and then hidden"
    assert (lst["doneEarly"], lst["doneAfter7"], lst["doneAfter8"]) == (0, 0, 1), lst
    assert lst["cancelled"] == [1, 1, 1], "one cancel ends every item"


def test_swap_is_a_view_transition_of_the_page_area_only():
    s = out()["swap"]
    assert s["moving"] is True and s["calledBefore"] == 0, "the browser calls the update after it took the old picture"
    css = s["css"]
    assert ":root{view-transition-name:none}" in css, "the band is not a picture: it stays live"
    assert '[data-ui-surface="shell"]>main{view-transition-name:backpost-page}' in css
    assert "::view-transition{pointer-events:none}" in css, "clicks go through the overlay to the real tabs"
    assert "::view-transition-old(backpost-page),::view-transition-new(backpost-page){mix-blend-mode:normal}" in css, \
        "the browser's plus-lighter would flash a card that is on both pages lighter (the two opacities pass 1)"
    assert s["sheetDuring"] == 1 and s["sheetAfter"] == 0, "the document is styled only while the move runs"
    assert s["anims"] == [
        {"frames": [{"opacity": 1}, {"opacity": 0}],
         "opts": {"duration": 120, "easing": EASE_IN, "fill": "forwards", "pseudoElement": "::view-transition-old(backpost-page)"}},
        {"frames": [{"opacity": 0, "transform": "translateY(8px)"}, {"opacity": 1, "transform": "none"}],
         "opts": {"duration": 200, "easing": EASE, "fill": "both", "pseudoElement": "::view-transition-new(backpost-page)"}},
    ], s["anims"]
    assert s["done"] == 1 and s["order"] == ["a"]
    assert s["kept"] == {"during": 2, "after": 0}, "the filled animations are dropped when the move ends"


def test_a_second_swap_ends_on_the_last_pick():
    t = out()["twice"]
    assert t["afterFirstSkipped"] == ["first"], "the skipped move still runs its update"
    assert t["sheetWhileSecond"] == 1, "the first one's end does not take the sheet from the second"
    assert t["order"] == ["first", "second"] and t["done"] == 2 and t["sheetAfter"] == 0, t
    assert t["anims"] == 2, "only the second one plays"


def test_swap_with_no_host_or_no_api_runs_the_update_at_once():
    assert out()["swapNone"] == {"order": ["nohost", "noapi"], "done": 2}


def test_a_page_change_never_waits_for_a_frame_that_does_not_come():
    """The browser runs a View Transition's update only after it drew a frame. A window that draws none
    (minimized, hidden in a way the page cannot see, headless Edge on virtual time) kept the old page: a click on a
    tab or the gear changed nothing. Past a short bound the transition is skipped and the page changes."""
    nf = out()["noFrame"]
    assert nf["moving"] is True and nf["transitions"] == 1 and nf["before"] == [], (
        "the update waits for the browser's frame", nf)
    assert nf["timers"] >= 1 and nf["wait"] == nf["bound"] and 100 <= nf["bound"] <= 500, (
        "one bound, longer than a frame or two and short against a click", nf)
    assert nf["skipped"] is True and nf["order"] == ["late"] and nf["done"] == 1 and nf["sheetAfter"] == 0, (
        "no frame by the bound: the transition is skipped, the page changes, the move ends", nf)


def test_the_bound_does_not_cut_a_transition_that_drew():
    """The frame came in time: the update ran once, the bound is cleared, and the move plays to its end."""
    assert out()["framed"] == {"skipped": False, "order": ["drawn"], "cleared": True, "done": 1, "sheetAfter": 0}, (
        out()["framed"])


def test_a_hidden_page_changes_at_once():
    """A hidden page draws no frame: no View Transition, the update runs before swap returns."""
    assert out()["swapHidden"] == {"moving": False, "order": ["hidden"], "done": 1, "transitions": 0, "sheets": 0}, (
        out()["swapHidden"])


def test_nothing_in_the_launch_path_overrides_the_windows_motion_switch():
    """Chromium (so WebView2) maps the Windows Animation effects switch to prefers-reduced-motion,
    unless a browser argument forces the media query. Neither the product nor the pywebview backend that starts the
    WebView2 control passes such an argument (the backend's own: --disable-features=ElasticOverscroll and, with file
    URLs allowed, --allow-file-access-from-files)."""
    import importlib.util
    flags = ("force-prefers-reduced-motion", "force-prefers-no-reduced-motion")
    product = [str(p) for p in (ROOT / "backpost").rglob("*.py")
               if any(f in p.read_text(encoding="utf-8", errors="replace") for f in flags)]
    assert product == [], product
    spec = importlib.util.find_spec("webview")
    assert spec is not None and spec.submodule_search_locations, "pywebview is not installed"
    edge = Path(list(spec.submodule_search_locations)[0]) / "platforms" / "edgechromium.py"
    text = edge.read_text(encoding="utf-8")
    assert "AdditionalBrowserArguments" in text, "the backend no longer sets its arguments where this test reads them"
    assert not [f for f in flags if f in text], edge


def test_token_read():
    o = out()
    assert o["seconds"] == 300, "'.3s' is 300 ms"
    assert o["bad"] == 120, "a token that is no time falls back to the kind's own value"
    assert o["missing"] == {"duration": 200, "delay": 0, "easing": "ease-out", "fill": "none"}, "no tokens: the fallbacks"
    assert o["tokenMs"] == 1
