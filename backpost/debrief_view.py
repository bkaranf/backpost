"""The page of the open report, drawn with no window of the browser under the mouse.

WebView2's own control puts a window of the browser process over the page. Rocket League reads the mouse in the
background, and Windows holds a click back from such a reader only when the window under the mouse belongs to a process
that reads Raw Input itself. The browser process does not, so a click on the report also reached the game. Here the
browser draws into a DirectComposition visual of a plain panel. The mouse then meets a window of this process, which
reads Raw Input while the report holds the focus (debriefwin._raw_input), and the panel hands each mouse event on to
the page.

This does not cover a click while the game itself is in front: the game then reads it over the report too, whether or
not this process reads Raw Input (for example, on the first click after a click on the game). When Windows refuses the
front at open (as after a controller button or Mouse 3, 4 or 5), debriefwin._restore_focus minimizes and restores the
sheet so Windows grants it the front and Raw Input holds."""
from __future__ import annotations

import ctypes
import uuid
from contextlib import contextmanager
from ctypes import wintypes
from functools import wraps

from backpost.logutil import warn

_IID_DCOMP_DEVICE = uuid.UUID("C37EA93A-E7AA-450D-B16F-9746CB0407F3")  # dcomp.h, IDCompositionDevice
# Places in the COM method tables of dcomp.h, after the three of IUnknown
_RELEASE = 2
_DEVICE_COMMIT, _DEVICE_CREATE_TARGET, _DEVICE_CREATE_VISUAL = 3, 6, 7
_TARGET_SET_ROOT = 3


def _com(pointer, place, *argtypes):
    """Method `place` of the COM object at `pointer`; the call raises OSError for a failed HRESULT."""
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    method = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)(table[place])
    return lambda *args: method(pointer, *args)


class _Surface:
    """The DirectComposition device, target and root visual of one window. One thread makes, uses and closes it."""

    def __init__(self, hwnd):
        self._held = []
        create = ctypes.OleDLL("dcomp").DCompositionCreateDevice2
        create.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        out_pointer = ctypes.POINTER(ctypes.c_void_p)
        try:
            iid = (ctypes.c_ubyte * 16).from_buffer_copy(_IID_DCOMP_DEVICE.bytes_le)
            self._device = self._made(lambda out: create(None, iid, out))
            target = self._made(lambda out: _com(self._device, _DEVICE_CREATE_TARGET, wintypes.HWND, wintypes.BOOL,
                                                 out_pointer)(hwnd, True, out))
            self.visual = self._made(_com(self._device, _DEVICE_CREATE_VISUAL, out_pointer))
            _com(target, _TARGET_SET_ROOT, ctypes.c_void_p)(self.visual)
        except Exception:
            self.close()
            raise

    def _made(self, call):
        out = ctypes.c_void_p()
        call(ctypes.byref(out))
        self._held.append(out)
        return out

    def commit(self):
        _com(self._device, _DEVICE_COMMIT)()

    def close(self):
        while self._held:
            _com(self._held.pop(), _RELEASE)()


_BUTTONS = {"Left": "LeftButton", "Right": "RightButton", "Middle": "MiddleButton", "XButton1": "XButton",
            "XButton2": "XButton"}
_HELD = {"Left": "LeftButton", "Right": "RightButton", "Middle": "MiddleButton", "XButton1": "XButton1",
         "XButton2": "XButton2", "Shift": "Shift", "Control": "Control"}


def mouse_input(kind, *, button="None", clicks=0, delta=0, held=()):
    """One WinForms mouse event as WebView2's SendMouseInput takes it: (event kind, virtual keys, mouse data), the
    first two by their names. `kind` is Down, Up, Move, Wheel or Leave; `button` is a name of MouseButtons; `held` are
    the names of the mouse buttons and modifier keys that are down. None for a button that WebView2 does not know."""
    if kind == "Leave":  # WebView2 refuses a leave that carries keys
        return "Leave", (), 0
    down = tuple(_HELD[name] for name in held if name in _HELD)
    if kind == "Move":
        return "Move", down, 0
    if kind == "Wheel":
        return "Wheel", down, delta & 0xFFFFFFFF  # an unsigned field that holds the signed distance
    if button not in _BUTTONS:
        return None
    action = "DoubleClick" if kind == "Down" and clicks == 2 else kind
    return _BUTTONS[button] + action, down, int(button[-1]) if button.startswith("XButton") else 0


class _Event:
    """`+=` and a call, for the events that pywebview hooks before the browser runs."""

    def __init__(self):
        self._handlers = []

    def __iadd__(self, handler):
        self._handlers.append(handler)
        return self

    def __call__(self, sender, args):
        for handler in tuple(self._handlers):
            handler(sender, args)


class _Ready:
    """The arguments of CoreWebView2InitializationCompleted. A start that failed never sends them: the page does not
    load, and the host ends with its window fault."""
    IsSuccess = True


def _while_open(step):
    """A window event of the view: skipped before the page runs and after it closed. An error (a browser process that
    ended) logs one line; past here it would raise WinForms' error dialog over the game."""
    @wraps(step)
    def run(self, *args):
        if self._controller is None:
            return
        try:
            step(self, *args)
        except Exception as exc:
            warn("debrief", exc, "report view" + step.__name__.replace("_", " "), once=f"debriefview{step.__name__}")

    return run


def view_class():
    """The control class. Made on demand, after pywebview has loaded .NET and WebView2."""
    import System.Windows.Forms as WinForms
    from Microsoft.Web.WebView2 import Core
    from System import Action, IntPtr, UInt32
    from System.Drawing import Point, Rectangle
    from System.Runtime.InteropServices import Marshal
    from System.Threading.Tasks import Task, TaskScheduler

    class ReportView(WinForms.Panel):
        """The members that pywebview's EdgeChrome uses of WebView2's WinForms control, over a composition
        controller. Each one runs on the window's thread."""

        def __init__(self):
            super().__init__()
            self.CreationProperties = None
            self.DefaultBackgroundColor = None
            self.CoreWebView2 = None
            self.CoreWebView2InitializationCompleted = _Event()
            self.NavigationStarting = _Event()
            self.NavigationCompleted = _Event()
            self.WebMessageReceived = _Event()
            self._controller = None
            self._entered = False
            self.AccessibleRole = WinForms.AccessibleRole.Grouping
            self._surface = _Surface(self.Handle.ToInt64())
            self.HandleDestroyed += self._closed

        @property
        def Source(self):
            return self.CoreWebView2.Source

        @Source.setter
        def Source(self, uri):
            self.CoreWebView2.Navigate(uri.AbsoluteUri)

        def ExecuteScriptAsync(self, script):
            return self.CoreWebView2.ExecuteScriptAsync(script)

        def EnsureCoreWebView2Async(self, _environment):
            """The same folder and browser arguments as WebView2's own control gives, so this page runs in the one
            browser process of the pill and the lobby. WebView2 refuses the folder for other arguments."""
            asked = self.CreationProperties
            options = Core.CoreWebView2EnvironmentOptions()  # with one argument, Python.NET takes an internal one
            options.AdditionalBrowserArguments = asked.AdditionalBrowserArguments
            self._then(Core.CoreWebView2Environment.CreateAsync(asked.BrowserExecutableFolder, asked.UserDataFolder,
                                                                options),
                       Core.CoreWebView2Environment, self._environment_made)

        def _then(self, task, kind, step):
            def done(finished):
                try:
                    step(finished.Result)
                except Exception as exc:
                    warn("debrief", exc, "report page start")

            task.ContinueWith(Action[Task[kind]](done), TaskScheduler.FromCurrentSynchronizationContext())

        def _environment_made(self, environment):
            options = environment.CreateCoreWebView2ControllerOptions()
            options.IsInPrivateModeEnabled = self.CreationProperties.IsInPrivateModeEnabled
            self._then(environment.CreateCoreWebView2CompositionControllerAsync(self.Handle, options),
                       Core.CoreWebView2CompositionController, self._controller_made)

        def _controller_made(self, controller):
            self._controller = controller
            controller.RootVisualTarget = Marshal.GetObjectForIUnknown(IntPtr(self._surface.visual.value))
            self._surface.commit()
            controller.DefaultBackgroundColor = self.DefaultBackgroundColor
            self._resized()
            self._shown()
            self.SizeChanged += self._resized
            form = self.FindForm()
            form.VisibleChanged += self._shown  # WinForms tells a panel that its form showed, not that it hid
            form.Move += self._moved
            form.Activated += self._focus
            controller.CursorChanged += self._cursor
            self.MouseDown += lambda _sender, args: self._mouse("Down", args)
            self.MouseUp += lambda _sender, args: self._mouse("Up", args)
            self.MouseMove += lambda _sender, args: self._mouse("Move", args)
            self.MouseWheel += lambda _sender, args: self._mouse("Wheel", args)
            self.MouseLeave += lambda _sender, _args: self._mouse("Leave")
            core = self.CoreWebView2 = controller.CoreWebView2
            core.NavigationStarting += lambda _sender, args: self.NavigationStarting(self, args)
            core.NavigationCompleted += lambda _sender, args: self.NavigationCompleted(self, args)
            core.WebMessageReceived += lambda _sender, args: self.WebMessageReceived(self, args)
            self.CoreWebView2InitializationCompleted(self, _Ready)

        @_while_open
        def _resized(self, *_):
            self._controller.Bounds = Rectangle(0, 0, self.Width, self.Height)

        @_while_open
        def _shown(self, *_):
            """The browser keeps a window of its own at the report's place, unseen but open to the mouse. It must go
            with the report, or it takes the clicks of what lies below."""
            self._controller.IsVisible = self.Visible

        @_while_open
        def _moved(self, *_):
            self._controller.NotifyParentWindowPositionChanged()

        @_while_open
        def _focus(self, *_):
            """As WebView2's own control: the first time as the Tab key does, so the part that scrolls has the focus
            and its focus line; later the focus returns to the element that had it."""
            reasons = Core.CoreWebView2MoveFocusReason
            self._controller.MoveFocus(reasons.Programmatic if self._entered else reasons.Next)
            self._entered = True

        @_while_open
        def _cursor(self, *_):
            self.Cursor = WinForms.Cursor(self._controller.Cursor)

        @_while_open
        def _mouse(self, kind, args=None):
            if args is None:
                got, at = mouse_input(kind), Point.Empty
            else:
                held = f"{WinForms.Control.MouseButtons}, {WinForms.Control.ModifierKeys}".split(", ")
                got = mouse_input(kind, button=str(args.Button), clicks=args.Clicks, delta=args.Delta, held=held)
                at = args.Location
            if got is None:
                return
            name, down, data = got
            keys = getattr(Core.CoreWebView2MouseEventVirtualKeys, "None")
            for key in down:
                keys |= getattr(Core.CoreWebView2MouseEventVirtualKeys, key)
            self._controller.SendMouseInput(getattr(Core.CoreWebView2MouseEventKind, name), keys, UInt32(data), at)

        def set_accessible_name(self, name: str):
            """Expose the focused report group's text to Windows UI Automation (screen readers) on this host panel."""
            text = str(name or "")
            self.AccessibleName = text
            self.Text = text

        def focus_page(self):
            """Move keyboard focus back into WebView2 after a window minimize-and-restore."""
            self._focus()

        def _closed(self, *_):
            controller, self._controller = self._controller, None
            try:
                if controller is not None:
                    controller.Close()
                self._surface.close()
            except Exception as exc:
                warn("debrief", exc, "report page close")

    return ReportView


@contextmanager
def drawn_in_process(edgechromium):
    """While open, a window that pywebview makes gets the view above in place of WebView2's own control. When
    DirectComposition cannot start, one line says so and the window gets WebView2's control: the report works, and a
    click on it can reach the game."""
    control = edgechromium.WebView2

    def make():
        try:
            return view_class()()
        except Exception as exc:
            warn("debrief", exc, "report view")
            return control()

    edgechromium.WebView2 = make
    try:
        yield
    finally:
        edgechromium.WebView2 = control
