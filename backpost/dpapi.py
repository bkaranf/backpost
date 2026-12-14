"""Windows DPAPI (CryptProtectData / CryptUnprotectData, current Windows user) over ctypes; factored out of
epic.py so the Epic sign-in and the ballchasing token store share one wrapper. No new dependency."""
from __future__ import annotations

import ctypes


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _call(data: bytes, protect: bool) -> bytes:
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    # (pDataIn, szDataDescr, pOptionalEntropy, pvReserved, pPromptStruct, dwFlags=CRYPTPROTECT_UI_FORBIDDEN, pDataOut)
    if not fn(ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)):
        raise OSError("DPAPI " + ("protect" if protect else "unprotect") + " failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def protect(data: bytes) -> bytes:
    """`data` encrypted for the current Windows user (raises OSError on failure)."""
    return _call(data, True)


def unprotect(data: bytes) -> bytes:
    """A protect() blob decrypted (raises OSError when it is not one, or belongs to another user)."""
    return _call(data, False)
