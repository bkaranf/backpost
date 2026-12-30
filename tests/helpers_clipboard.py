"""A clipboard of its own for a test that makes the real Windows calls. A clipboard belongs to a window station, so the
test runs its body in a child process that first moves to a station other than the player's.

    subprocess.run([sys.executable, "-c", OWN_CLIPBOARD + body, ...])

The body gets ctypes, sys, user32 and kernel32. The child ends with an error when it is still on the player's station.
The mutex keeps test runs at the same time apart: they share that station; Windows lets it go when the child ends."""

OWN_CLIPBOARD = """
import ctypes, sys
user32, kernel32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
for call in (user32.CreateWindowStationW, user32.GetProcessWindowStation, user32.CreateDesktopW,
             user32.SetClipboardData, user32.GetClipboardData, kernel32.CreateMutexW, kernel32.GlobalAlloc,
             kernel32.GlobalLock):
    call.restype = ctypes.c_void_p
name = ctypes.create_unicode_buffer(256)
user32.SetProcessWindowStation(ctypes.c_void_p(user32.CreateWindowStationW(None, 0, 0x37F, None)))
user32.GetUserObjectInformationW(ctypes.c_void_p(user32.GetProcessWindowStation()), 2, name, 512, None)
if name.value.lower() in ("", "winsta0"):
    sys.exit("still on the player's clipboard")
user32.SetThreadDesktop(ctypes.c_void_p(user32.CreateDesktopW("backpost-test", None, None, 0, 0x10000000, None)))
mutex = ctypes.c_void_p(kernel32.CreateMutexW(None, False, "backpost-clipboard-test"))
kernel32.WaitForSingleObject(mutex, 30000)
"""
