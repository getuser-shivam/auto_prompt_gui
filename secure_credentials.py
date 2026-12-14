"""Small Windows DPAPI-backed store for local provider credentials.

Secrets are encrypted for the current Windows account and written outside the
workspace, so API keys never need to be stored in gui_settings.json or workflow
files. On non-Windows systems the store is unavailable; callers can still use
provider-specific environment variables for the current process.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path
from typing import Dict


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _store_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA")
    base = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base / "AutoPromptWorkflowRunner" / "provider-keys.dat"


def _dpapi(data: bytes, protect: bool) -> bytes:
    if os.name != "nt":
        raise OSError("Windows DPAPI is not available on this platform")

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    source_buffer = ctypes.create_string_buffer(data)
    source = _DataBlob(
        len(data), ctypes.cast(source_buffer, ctypes.POINTER(ctypes.c_byte))
    )
    output = _DataBlob()
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.POINTER(_DataBlob),
        wintypes.LPVOID, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob), wintypes.LPVOID, wintypes.LPVOID,
        wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(source), "Auto-Prompt Workflow Runner credentials",
            None, None, None, flags, ctypes.byref(output),
        )
    else:
        description = wintypes.LPWSTR()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(source), ctypes.byref(description), None, None, None,
            flags, ctypes.byref(output),
        )
        if description:
            kernel32.LocalFree(ctypes.cast(description, wintypes.HLOCAL))

    if not ok:
        error = ctypes.get_last_error()
        raise OSError(error, "Windows could not protect or unprotect provider credentials")

    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(output.pbData, wintypes.HLOCAL))


def load_provider_keys() -> Dict[str, str]:
    """Return locally saved provider keys, or an empty map if unavailable."""
    path = _store_path()
    if os.name != "nt" or not path.is_file():
        return {}
    try:
        encrypted = base64.b64decode(path.read_bytes(), validate=True)
        values = json.loads(_dpapi(encrypted, protect=False).decode("utf-8"))
        if not isinstance(values, dict):
            return {}
        return {str(name): str(value) for name, value in values.items() if value}
    except Exception:
        return {}


def save_provider_keys(values: Dict[str, str]) -> bool:
    """Encrypt and save provider keys for the current Windows account."""
    if os.name != "nt":
        return False
    path = _store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        clear = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        encrypted = _dpapi(clear, protect=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(base64.b64encode(encrypted))
        os.replace(temporary, path)
        return True
    except Exception:
        return False
