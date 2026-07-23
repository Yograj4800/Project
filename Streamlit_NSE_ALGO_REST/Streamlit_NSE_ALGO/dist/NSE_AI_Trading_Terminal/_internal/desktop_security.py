from __future__ import annotations

import base64
import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path

from runtime_paths import BROKER_CREDENTIALS_PATH, PORTABLE_MODE, ensure_runtime_dirs


_CRED_FIELDS = ("API_KEY", "CLIENT_ID", "PIN", "TOTP_SECRET")
_IS_WINDOWS = os.name == "nt"


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


_crypt32 = ctypes.windll.crypt32 if _IS_WINDOWS else None
_kernel32 = ctypes.windll.kernel32 if _IS_WINDOWS else None
if _IS_WINDOWS:
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL


def _blob_from_bytes(data: bytes) -> DATA_BLOB:
    if not data:
        return DATA_BLOB(0, None)
    buffer = (ctypes.c_byte * len(data))(*data)
    return DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))


def _bytes_from_blob(blob: DATA_BLOB) -> bytes:
    if not blob.cbData or not blob.pbData:
        return b""
    return ctypes.string_at(blob.pbData, blob.cbData)


def encrypt_for_current_user(plaintext: bytes) -> bytes:
    if not _IS_WINDOWS:
        raise RuntimeError("Windows DPAPI is required for production credential storage.")

    in_blob = _blob_from_bytes(plaintext)
    out_blob = DATA_BLOB()
    if not _crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "NSE AI Trading Terminal",
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        raise ctypes.WinError()
    try:
        return _bytes_from_blob(out_blob)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def decrypt_for_current_user(ciphertext: bytes) -> bytes:
    if not _IS_WINDOWS:
        raise RuntimeError("Windows DPAPI is required for production credential storage.")

    in_blob = _blob_from_bytes(ciphertext)
    out_blob = DATA_BLOB()
    if not _crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        raise ctypes.WinError()
    try:
        return _bytes_from_blob(out_blob)
    finally:
        if out_blob.pbData:
            _kernel32.LocalFree(out_blob.pbData)


def save_broker_credentials(credentials: dict[str, str]) -> None:
    ensure_runtime_dirs()
    payload = {field: str(credentials.get(field, "")).strip() for field in _CRED_FIELDS}
    missing = [field for field, value in payload.items() if not value]
    if missing:
        raise ValueError(f"Missing required credential fields: {', '.join(missing)}")
    encrypted = encrypt_for_current_user(json.dumps(payload).encode("utf-8"))
    BROKER_CREDENTIALS_PATH.write_bytes(base64.b64encode(encrypted))


def load_broker_credentials() -> dict[str, str]:
    if not BROKER_CREDENTIALS_PATH.exists():
        return {}
    raw = BROKER_CREDENTIALS_PATH.read_bytes().strip()
    if not raw:
        return {}
    decrypted = decrypt_for_current_user(base64.b64decode(raw))
    data = json.loads(decrypted.decode("utf-8"))
    return {field: str(data.get(field, "")).strip() for field in _CRED_FIELDS}


def clear_broker_credentials() -> None:
    if BROKER_CREDENTIALS_PATH.exists():
        BROKER_CREDENTIALS_PATH.unlink()


def credentials_configured() -> bool:
    creds = load_broker_credentials()
    return all(creds.get(field) for field in _CRED_FIELDS)


def describe_credential_mode() -> str:
    if BROKER_CREDENTIALS_PATH.exists():
        return "dpapi"
    if not PORTABLE_MODE:
        return "localappdata"
    return "missing"
