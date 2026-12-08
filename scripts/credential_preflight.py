#!/usr/bin/env python3
"""Metadata-only validation for the approved per-command Google credential."""

from __future__ import annotations

import argparse
import os
import stat
from pathlib import Path


_CREDENTIAL_ENVIRONMENT_VARIABLES = (
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
    "GOOGLE_APPLICATION_CREDENTIALS",
)

# Windows well-known SIDs allowed alongside the current user on private files:
# SYSTEM, Built-in Administrators, CREATOR OWNER, and OWNER RIGHTS.
_ALLOWED_WINDOWS_SYSTEM_SIDS = frozenset((
    "S-1-5-18",
    "S-1-5-32-544",
    "S-1-3-0",
    "S-1-3-4",
))


def _verify_windows_acl(path: Path) -> None:
    import ctypes
    from ctypes import wintypes

    se_file_object = 1
    owner_info = 0x00000001
    dacl_info = 0x00000004
    token_query = 0x0008
    token_user_class = 1
    access_allowed_ace_type = 0

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _Acl(ctypes.Structure):
        _fields_ = [
            ("AclRevision", wintypes.BYTE),
            ("Sbz1", wintypes.BYTE),
            ("AclSize", wintypes.WORD),
            ("AceCount", wintypes.WORD),
            ("Sbz2", wintypes.WORD),
        ]

    class _AceHeader(ctypes.Structure):
        _fields_ = [
            ("AceType", wintypes.BYTE),
            ("AceFlags", wintypes.BYTE),
            ("AceSize", wintypes.WORD),
        ]

    class _AccessAllowedAce(ctypes.Structure):
        _fields_ = [
            ("Header", _AceHeader),
            ("Mask", wintypes.DWORD),
            ("SidStart", wintypes.DWORD),
        ]

    class _SidAndAttributes(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TokenUser(ctypes.Structure):
        _fields_ = [("User", _SidAndAttributes)]

    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]

    def _sid_str(sid_ptr: ctypes.c_void_p) -> str:
        raw = ctypes.c_wchar_p()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(raw)):
            raise ValueError("approved credential metadata is unavailable")
        try:
            return str(raw.value or "")
        finally:
            kernel32.LocalFree(raw)

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)):
        raise ValueError("approved credential metadata is unavailable")
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, token_user_class, None, 0, ctypes.byref(needed))
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, token_user_class, buf, needed, ctypes.byref(needed)):
            raise ValueError("approved credential metadata is unavailable")
        user_sid = _sid_str(ctypes.cast(buf, ctypes.POINTER(_TokenUser)).contents.User.Sid)
    finally:
        kernel32.CloseHandle(token)

    owner_sid = ctypes.c_void_p()
    dacl_ptr = ctypes.c_void_p()
    sd_ptr = ctypes.c_void_p()
    status = advapi32.GetNamedSecurityInfoW(
        str(path),
        se_file_object,
        owner_info | dacl_info,
        ctypes.byref(owner_sid),
        None,
        ctypes.byref(dacl_ptr),
        None,
        ctypes.byref(sd_ptr),
    )
    if status != 0:
        raise ValueError("approved credential metadata is unavailable")
    try:
        if not owner_sid.value:
            raise ValueError("approved credential must be owned by the current user")
        owner = _sid_str(owner_sid)
        if owner not in (user_sid, "S-1-5-32-544"):
            raise ValueError("approved credential must be owned by the current user")
        if not dacl_ptr.value:
            raise ValueError("approved credential Windows ACL must restrict access to the current user")
        acl = ctypes.cast(dacl_ptr, ctypes.POINTER(_Acl)).contents
        allowed = {user_sid, *_ALLOWED_WINDOWS_SYSTEM_SIDS}
        for index in range(acl.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not advapi32.GetAce(dacl_ptr, index, ctypes.byref(ace_ptr)):
                raise ValueError("approved credential metadata is unavailable")
            header = ctypes.cast(ace_ptr, ctypes.POINTER(_AceHeader)).contents
            if header.AceType == access_allowed_ace_type:
                sid_addr = ace_ptr.value + _AccessAllowedAce.SidStart.offset
                sid = _sid_str(ctypes.c_void_p(sid_addr))
                if sid not in allowed:
                    raise ValueError(
                        f"approved credential Windows ACL must restrict access to the current user (found {sid})"
                    )
    finally:
        if sd_ptr.value:
            kernel32.LocalFree(sd_ptr)


def approved_credential_path(explicit_path: str | Path) -> Path:
    configured = str(explicit_path or "").strip()
    if not configured:
        raise ValueError("--credential-file is required")
    path = Path(configured)
    if not path.is_absolute() or Path(os.path.normpath(configured)) != path:
        raise ValueError("approved credential must be one normalized absolute path")
    try:
        locator_metadata = path.lstat()
        # An explicitly selected, user-owned link is a locator for the same
        # credential. Validate its target without changing the selected path
        # or reading/copying any credential contents.
        metadata = path.stat()
    except OSError as exc:
        raise ValueError("approved credential metadata is unavailable") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("approved credential must resolve to a regular file")
    if os.name == "nt":
        _verify_windows_acl(path)
    else:
        if locator_metadata.st_uid != os.getuid() or metadata.st_uid != os.getuid():
            raise ValueError("approved credential must be owned by the current user")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise ValueError("approved credential mode must be exactly 0600")
    for variable in _CREDENTIAL_ENVIRONMENT_VARIABLES:
        ambient = str(os.environ.get(variable) or "").strip()
        if ambient:
            mismatch = (
                os.path.normcase(ambient) != os.path.normcase(str(path))
                if os.name == "nt"
                else ambient != str(path)
            )
            if mismatch:
                raise ValueError(f"{variable} does not match --credential-file")
    return path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--credential-file", required=True)
    parser.add_argument("--print-path", action="store_true")
    args = parser.parse_args()
    try:
        path = approved_credential_path(args.credential_file)
    except ValueError as exc:
        raise SystemExit("credential_preflight_invalid: " + str(exc)) from exc
    if args.print_path:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
