"""Pure-ctypes COM helpers for Windows Shortcut (IShellLinkW) and Task Scheduler (ITaskService).

Zero third-party dependencies, zero powershell.exe, zero schtasks.exe, and zero temp XML files.
Every call raises OSError on COM failure, except get_task_xml (returns None when missing) and
delete_task (no-op when already absent)."""
from __future__ import annotations

import ctypes
import sys
from ctypes import POINTER, Structure, byref, c_int, c_long, c_ulong, c_ushort, c_void_p, c_wchar_p
from pathlib import Path

COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
RPC_E_CHANGED_MODE = -2147417850  # 0x80010106
TASK_CREATE_OR_UPDATE = 6
TASK_LOGON_INTERACTIVE_TOKEN = 3
_ERR_FILE_NOT_FOUND = 0x80070002
_ERR_PATH_NOT_FOUND = 0x80070003


class GUID(Structure):
    _fields_ = [
        ("Data1", c_ulong),
        ("Data2", c_ushort),
        ("Data3", c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text: str) -> "GUID":
        g = cls()
        hr = _ole32.CLSIDFromString(text, byref(g))
        if hr < 0:
            raise OSError(f"CLSIDFromString({text}) failed: 0x{hr & 0xFFFFFFFF:08x}")
        return g


class VARIANT(Structure):
    # 24 bytes on x64 (8-byte header + two 8-byte slots), 16 bytes on x86.
    _fields_ = [
        ("vt", c_ushort),
        ("wReserved1", c_ushort),
        ("wReserved2", c_ushort),
        ("wReserved3", c_ushort),
        ("val", c_void_p * 2),
    ]


if sys.platform == "win32":
    from ctypes import wintypes

    _ole32 = ctypes.WinDLL("ole32")
    _ole32.CLSIDFromString.argtypes = [c_wchar_p, POINTER(GUID)]
    _ole32.CLSIDFromString.restype = c_long
    _ole32.CoInitializeEx.argtypes = [c_void_p, wintypes.DWORD]
    _ole32.CoInitializeEx.restype = c_long
    _ole32.CoUninitialize.argtypes = []
    _ole32.CoUninitialize.restype = None
    _ole32.CoCreateInstance.argtypes = [
        POINTER(GUID), c_void_p, wintypes.DWORD, POINTER(GUID), POINTER(c_void_p),
    ]
    _ole32.CoCreateInstance.restype = c_long

    _oleaut32 = ctypes.WinDLL("oleaut32")
    _oleaut32.SysAllocString.argtypes = [c_wchar_p]
    _oleaut32.SysAllocString.restype = c_void_p
    _oleaut32.SysFreeString.argtypes = [c_void_p]
    _oleaut32.SysFreeString.restype = None

    CLSID_ShellLink = GUID.from_str("{00021401-0000-0000-C000-000000000046}")
    IID_IShellLinkW = GUID.from_str("{000214F9-0000-0000-C000-000000000046}")
    IID_IPersistFile = GUID.from_str("{0000010B-0000-0000-C000-000000000046}")

    CLSID_TaskScheduler = GUID.from_str("{0F87369F-A4E5-4CFC-BD3E-73E6154572DD}")
    IID_ITaskService = GUID.from_str("{2FABA4C7-4DA9-4013-9697-20CC3FD40F85}")


def _vtbl(ptr: c_void_p, index: int, restype, *argtypes):
    vtbl_ptr = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
    fn_type = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
    return fn_type(vtbl_ptr[index])


def _release(ptr: c_void_p) -> None:
    if ptr and ptr.value:
        _vtbl(ptr, 2, c_ulong)(ptr)


def _check(hr: int, what: str) -> None:
    if hr < 0:
        raise OSError(f"{what} failed: 0x{hr & 0xFFFFFFFF:08x}")


def _co_init() -> bool:
    hr = _ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
    if hr in (0, 1):
        return True
    if hr == RPC_E_CHANGED_MODE:
        # Thread is already initialized in another COM apartment; do not pair with CoUninitialize.
        return False
    _check(hr, "CoInitializeEx")
    return False


def _bstr(text: str) -> c_void_p:
    p = _oleaut32.SysAllocString(text)
    if not p:
        raise MemoryError("SysAllocString failed")
    return c_void_p(p)


def create_shortcut(
    lnk_path: Path,
    target: Path,
    *,
    arguments: str = "",
    working_dir: Path | None = None,
    description: str = "",
    icon_path: Path | None = None,
    icon_index: int = 0,
) -> None:
    """Create a Windows .lnk shortcut in-process via IShellLinkW and IPersistFile."""
    lnk_path = Path(lnk_path)
    lnk_path.parent.mkdir(parents=True, exist_ok=True)
    need_uninit = _co_init()
    sl = c_void_p()
    pf = c_void_p()
    try:
        _check(
            _ole32.CoCreateInstance(
                byref(CLSID_ShellLink), None, CLSCTX_INPROC_SERVER,
                byref(IID_IShellLinkW), byref(sl),
            ),
            "CoCreateInstance(ShellLink)",
        )
        # IShellLinkW vtable: 0:QI, 2:Release, 7:SetDescription, 9:SetWorkingDirectory,
        # 11:SetArguments, 17:SetIconLocation, 20:SetPath.
        _check(_vtbl(sl, 20, c_long, c_wchar_p)(sl, str(target)), "IShellLinkW.SetPath")
        if working_dir is not None:
            _check(_vtbl(sl, 9, c_long, c_wchar_p)(sl, str(working_dir)), "IShellLinkW.SetWorkingDirectory")
        if arguments:
            _check(_vtbl(sl, 11, c_long, c_wchar_p)(sl, arguments), "IShellLinkW.SetArguments")
        if description:
            _check(_vtbl(sl, 7, c_long, c_wchar_p)(sl, description), "IShellLinkW.SetDescription")
        if icon_path is not None:
            _check(_vtbl(sl, 17, c_long, c_wchar_p, c_int)(sl, str(icon_path), icon_index),
                   "IShellLinkW.SetIconLocation")

        _check(
            _vtbl(sl, 0, c_long, POINTER(GUID), POINTER(c_void_p))(sl, byref(IID_IPersistFile), byref(pf)),
            "QueryInterface(IPersistFile)",
        )
        # IPersistFile vtable: 6:Save.
        _check(_vtbl(pf, 6, c_long, c_wchar_p, wintypes.BOOL)(pf, str(lnk_path), True), "IPersistFile.Save")
    finally:
        _release(pf)
        _release(sl)
        if need_uninit:
            _ole32.CoUninitialize()


def _with_root_folder(fn):
    need_uninit = _co_init()
    svc = c_void_p()
    folder = c_void_p()
    root_bstr = None
    try:
        _check(
            _ole32.CoCreateInstance(
                byref(CLSID_TaskScheduler), None, CLSCTX_INPROC_SERVER,
                byref(IID_ITaskService), byref(svc),
            ),
            "CoCreateInstance(TaskScheduler)",
        )
        # ITaskService inherits IDispatch (0..6): 7:GetFolder, 10:Connect.
        empty = VARIANT()
        _check(
            _vtbl(svc, 10, c_long, VARIANT, VARIANT, VARIANT, VARIANT)(svc, empty, empty, empty, empty),
            "ITaskService.Connect",
        )
        root_bstr = _bstr("\\")
        _check(
            _vtbl(svc, 7, c_long, c_void_p, POINTER(c_void_p))(svc, root_bstr, byref(folder)),
            "ITaskService.GetFolder",
        )
        return fn(folder)
    finally:
        if root_bstr is not None:
            _oleaut32.SysFreeString(root_bstr)
        _release(folder)
        _release(svc)
        if need_uninit:
            _ole32.CoUninitialize()


def get_task_xml(name: str) -> str | None:
    """Return existing Task Scheduler XML via ITaskFolder::GetTask, or None when missing."""
    def _work(folder: c_void_p) -> str | None:
        task = c_void_p()
        name_bstr = None
        xml_ptr = c_void_p()
        try:
            name_bstr = _bstr(name)
            # ITaskFolder inherits IDispatch (0..6): 13:GetTask.
            hr = _vtbl(folder, 13, c_long, c_void_p, POINTER(c_void_p))(folder, name_bstr, byref(task))
            if hr < 0:
                if (hr & 0xFFFFFFFF) in (_ERR_FILE_NOT_FOUND, _ERR_PATH_NOT_FOUND):
                    return None
                _check(hr, f"ITaskFolder.GetTask({name})")
            # IRegisteredTask inherits IDispatch (0..6): 20:get_Xml.
            _check(_vtbl(task, 20, c_long, POINTER(c_void_p))(task, byref(xml_ptr)), "IRegisteredTask.get_Xml")
            return ctypes.wstring_at(xml_ptr.value) if xml_ptr.value else ""
        finally:
            if xml_ptr.value:
                _oleaut32.SysFreeString(xml_ptr)
            if name_bstr is not None:
                _oleaut32.SysFreeString(name_bstr)
            _release(task)

    return _with_root_folder(_work)


def register_task_xml(name: str, xml: str) -> None:
    """Create or update a task in-process via ITaskFolder::RegisterTask."""
    def _work(folder: c_void_p) -> None:
        task = c_void_p()
        name_bstr = None
        xml_bstr = None
        try:
            name_bstr = _bstr(name)
            xml_bstr = _bstr(xml)
            empty = VARIANT()
            # ITaskFolder vtable 16: RegisterTask(path, xmlText, flags, userId, password, logonType, sddl, ppTask).
            _check(
                _vtbl(
                    folder, 16, c_long,
                    c_void_p, c_void_p, c_long, VARIANT, VARIANT, c_long, VARIANT, POINTER(c_void_p),
                )(
                    folder, name_bstr, xml_bstr, TASK_CREATE_OR_UPDATE,
                    empty, empty, TASK_LOGON_INTERACTIVE_TOKEN, empty, byref(task),
                ),
                f"ITaskFolder.RegisterTask({name})",
            )
        finally:
            if name_bstr is not None:
                _oleaut32.SysFreeString(name_bstr)
            if xml_bstr is not None:
                _oleaut32.SysFreeString(xml_bstr)
            _release(task)

    _with_root_folder(_work)


def delete_task(name: str) -> None:
    """Delete a task in-process via ITaskFolder::DeleteTask; no-op when already absent."""
    def _work(folder: c_void_p) -> None:
        name_bstr = None
        try:
            name_bstr = _bstr(name)
            # ITaskFolder vtable 15: DeleteTask(name, flags).
            hr = _vtbl(folder, 15, c_long, c_void_p, c_long)(folder, name_bstr, 0)
            if hr < 0 and (hr & 0xFFFFFFFF) not in (_ERR_FILE_NOT_FOUND, _ERR_PATH_NOT_FOUND):
                _check(hr, f"ITaskFolder.DeleteTask({name})")
        finally:
            if name_bstr is not None:
                _oleaut32.SysFreeString(name_bstr)

    _with_root_folder(_work)
