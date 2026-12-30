"""The report's own view (backpost/debrief_view.py): what the page gets of the mouse, and a PC without
DirectComposition. The clicks themselves, on a real window over a stand-in game: test_sheet_clicks_slow_private.py."""
from types import SimpleNamespace

import pytest

from backpost import debrief_view


@pytest.mark.parametrize("event, sent", [
    (("Move", {"held": ("Left", "Shift")}), ("Move", ("LeftButton", "Shift"), 0)),
    (("Down", {"button": "Left", "clicks": 1, "held": ("Left",)}), ("LeftButtonDown", ("LeftButton",), 0)),
    (("Down", {"button": "Left", "clicks": 2, "held": ("Left",)}), ("LeftButtonDoubleClick", ("LeftButton",), 0)),
    (("Up", {"button": "Left", "clicks": 2, "held": ("None",)}), ("LeftButtonUp", (), 0)),
    (("Down", {"button": "XButton2", "clicks": 1, "held": ("XButton2",)}), ("XButtonDown", ("XButton2",), 2)),
    (("Wheel", {"delta": 120}), ("Wheel", (), 120)),
    (("Wheel", {"delta": -240, "held": ("Control",)}), ("Wheel", ("Control",), 0xFFFFFF10)),
    (("Leave", {"held": ("Left",)}), ("Leave", (), 0)),
    (("Down", {"button": "None", "clicks": 1}), None),
])
def test_the_page_gets_each_mouse_event_as_the_window_got_it(event, sent):
    # The owner's ask: the report keeps its own clicks. So its buttons, its wheel and its hover work as before.
    kind, args = event
    assert debrief_view.mouse_input(kind, **args) == sent


def test_the_report_still_opens_when_directcomposition_cannot_start(monkeypatch, capsys):
    # The owner's ask: where no safe way works, nothing changes. The report then gets WebView2's own control.
    class Control:
        pass

    def fail():
        raise OSError("dcomp")

    monkeypatch.setattr(debrief_view, "view_class", fail)
    edgechromium = SimpleNamespace(WebView2=Control)
    with debrief_view.drawn_in_process(edgechromium):
        assert isinstance(edgechromium.WebView2(), Control)
    assert edgechromium.WebView2 is Control  # the pill and the lobby keep it in every case
    assert "report view" in capsys.readouterr().out


def test_payload_load_refreshes_the_report_focus_name_only_while_visible(monkeypatch, tmp_path):
    # The owner's ask: the focused report name stays current when a replay report replaces a live report on screen.
    import json
    import sys
    from backpost import debriefwin

    seen = []
    texts = ["Live match 2 saves", "Replay match 3 saves"]

    class FakeForm:
        def __init__(self):
            self.webview = SimpleNamespace(set_accessible_name=lambda text: seen.append(text))

        def Invoke(self, action):
            action()

    class FakePage:
        def __init__(self):
            self.native = FakeForm()

        def evaluate_js(self, script):
            if "sbody" in script:
                return texts.pop(0)
            return True

    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda fn: fn))
    host = debriefwin._Host.__new__(debriefwin._Host)
    host.windows = {"pill": FakePage(), "sheet": FakePage()}
    host.visible = set()
    host.payload = None
    host.broken = frozenset()

    report = tmp_path / "r.json"
    report.write_text(json.dumps({"live": False}), encoding="utf-8")
    host._dispatch({"op": "payload", "path": str(report)})
    assert seen == [], "a hidden sheet does not refresh the focus name"

    host.visible.add("sheet")
    host._dispatch({"op": "payload", "path": str(report)})
    assert seen == ["Live match 2 saves"]
    host._dispatch({"op": "payload", "path": str(report)})
    assert seen == ["Live match 2 saves", "Replay match 3 saves"]
