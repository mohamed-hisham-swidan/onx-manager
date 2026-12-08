"""Local authority capability file, strict OS permission checks, and loopback CLI.

Provides a host-private capability file at ``config/local-authority/capability``
(relative to the backend working directory) used to prove native local-host
caller authority on loopback HTTP requests.

Security invariants:
- 32 cryptographic random bytes encoded as unpadded URL-safe base64 (43 ASCII chars).
- Constant-time comparison via ``hmac.compare_digest``.
- Raw capability values are NEVER logged, printed, or embedded in error messages.
- POSIX (Linux/macOS): ``config/local-authority`` owned by effective UID with mode
  ``0700``; ``capability`` regular file owned by effective UID with mode ``0600``;
  no symlinks; ``O_NOFOLLOW | O_NONBLOCK`` + ``fstat`` before capped read; atomic
  private creation without replacing an existing file on concurrent initial issue.
- Windows NTFS: non-reparse directory and regular file on NTFS with persistent ACLs,
  protected DACL owned by the current user SID allowing only the current user SID
  (and optionally ``LOCAL_SYSTEM`` / ``S-1-5-18``), born private via explicit SDDL
  ``SECURITY_ATTRIBUTES`` so secrets are never written into inherited public temps.
- Rotation requires stopping/restarting the local daemon so active listeners and
  sessions pick up the new authority state cleanly.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import stat
import sys
from collections.abc import Iterable, Mapping
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

from starlette.requests import HTTPConnection

LOCAL_CAPABILITY_HEADER = "X-ONX-Local-Capability"
LOCAL_CAPABILITY_DIR_PARTS: tuple[str, str] = ("config", "local-authority")
LOCAL_CAPABILITY_FILENAME = "capability"
LOCAL_CAPABILITY_RELATIVE_PATH = Path(*LOCAL_CAPABILITY_DIR_PARTS) / LOCAL_CAPABILITY_FILENAME

LOCAL_CAPABILITY_BYTES = 32
LOCAL_CAPABILITY_TOKEN_LEN = 43
MAX_CAPABILITY_FILE_BYTES = 64

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_WIN_LOCAL_SYSTEM_SID = "S-1-5-18"

CapabilityHeaderStatus = Literal["absent", "present", "invalid"]


class LocalCapabilityError(RuntimeError):
    """Raised when local capability issuance, validation, or CLI transport fails."""


def get_local_capability_path(base_dir: Path | None = None) -> Path:
    """Return the fixed local capability path relative to *base_dir* (default cwd)."""
    root = base_dir if base_dir is not None else Path.cwd()
    return root / LOCAL_CAPABILITY_RELATIVE_PATH


def is_valid_local_capability_format(value: object) -> bool:
    """Return True iff *value* is a canonical 32-byte unpadded base64url ASCII token."""
    if not isinstance(value, str) or len(value) != LOCAL_CAPABILITY_TOKEN_LEN:
        return False
    if not value.isascii() or _TOKEN_RE.fullmatch(value) is None:
        return False
    try:
        raw = base64.urlsafe_b64decode(value + "=")
    except ValueError:
        return False
    if len(raw) != LOCAL_CAPABILITY_BYTES:
        return False
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") == value


def generate_local_capability() -> str:
    """Generate a fresh 32-byte cryptographically random unpadded base64url token."""
    return secrets.token_urlsafe(LOCAL_CAPABILITY_BYTES)


def compare_local_capability(presented: str, expected: str) -> bool:
    """Constant-time comparison of two validated local capability values."""
    if not is_valid_local_capability_format(presented):
        return False
    if not is_valid_local_capability_format(expected):
        return False
    return hmac.compare_digest(presented.encode("ascii"), expected.encode("ascii"))


def parse_local_capability_header(
    source: HTTPConnection | Mapping[str, str] | Iterable[tuple[bytes, bytes]],
) -> tuple[CapabilityHeaderStatus, str | None]:
    """Parse ``X-ONX-Local-Capability`` without touching the filesystem.

    Returns:
        - ``("absent", None)`` when the header is not present.
        - ``("present", token)`` when exactly one well-formed token is present.
        - ``("invalid", None)`` when duplicate, empty, or malformed headers are present.
    """
    from app.core.browser_authority import _get_header_values

    values = _get_header_values(source, LOCAL_CAPABILITY_HEADER)
    if not values:
        return "absent", None
    if len(values) != 1:
        return "invalid", None
    candidate = values[0]
    if not is_valid_local_capability_format(candidate):
        return "invalid", None
    return "present", candidate


def verify_local_capability(presented: str, *, base_dir: Path | None = None) -> bool:
    """Validate *presented* against the on-disk local capability using constant-time compare."""
    if not is_valid_local_capability_format(presented):
        return False
    expected = read_local_capability(base_dir=base_dir)
    if expected is None:
        return False
    return compare_local_capability(presented, expected)


def _decode_capability_bytes(raw: bytes) -> str | None:
    if not raw or len(raw) > MAX_CAPABILITY_FILE_BYTES:
        return None
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    if not is_valid_local_capability_format(text):
        return None
    return text


def _is_supported_posix() -> bool:
    return sys.platform.startswith("linux") or sys.platform == "darwin"


# ---------------------------------------------------------------------------
# POSIX (Linux / macOS) secure storage
# ---------------------------------------------------------------------------


def _posix_verify_config_parent(config_dir: Path) -> None:
    st = os.lstat(config_dir)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise LocalCapabilityError("Local capability parent directory is not a regular directory")
    if st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise LocalCapabilityError("Local capability parent is not owned and writable only by you")


def _posix_open_verified_dir_fd(cap_dir: Path, *, allow_tighten_created: bool = False) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(cap_dir, flags)
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode):
            raise LocalCapabilityError("Local capability directory is not a directory")
        if st.st_uid != os.geteuid():
            raise LocalCapabilityError("Local capability directory owner mismatch")
        mode = stat.S_IMODE(st.st_mode)
        if allow_tighten_created and mode != 0o700 and (mode & 0o077) == 0:
            os.fchmod(dir_fd, 0o700)
            st = os.fstat(dir_fd)
            mode = stat.S_IMODE(st.st_mode)
        if mode != 0o700:
            raise LocalCapabilityError("Local capability directory permissions are unsafe")
        return dir_fd
    except Exception:
        os.close(dir_fd)
        raise


def _posix_read_from_dir_fd(dir_fd: int) -> str | None:
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        file_fd = os.open(LOCAL_CAPABILITY_FILENAME, open_flags, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        if st.st_uid != os.geteuid():
            return None
        if stat.S_IMODE(st.st_mode) != 0o600:
            return None
        if st.st_size <= 0 or st.st_size > MAX_CAPABILITY_FILE_BYTES:
            return None

        chunks: list[bytes] = []
        total = 0
        limit = MAX_CAPABILITY_FILE_BYTES + 1
        while total < limit:
            chunk = os.read(file_fd, limit - total)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_CAPABILITY_FILE_BYTES:
            return None
        return _decode_capability_bytes(b"".join(chunks))
    except OSError:
        return None
    finally:
        os.close(file_fd)


def _posix_read_capability(base_dir: Path | None = None) -> str | None:
    cap_path = get_local_capability_path(base_dir)
    config_dir = cap_path.parent.parent
    cap_dir = cap_path.parent
    try:
        _posix_verify_config_parent(config_dir)
        dir_fd = _posix_open_verified_dir_fd(cap_dir)
    except (OSError, LocalCapabilityError):
        return None
    try:
        return _posix_read_from_dir_fd(dir_fd)
    finally:
        os.close(dir_fd)


def _posix_write_private_temp(dir_fd: int, token: str) -> str:
    tmp_name = f".{LOCAL_CAPABILITY_FILENAME}.{secrets.token_hex(8)}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
    try:
        os.fchmod(fd, 0o600)
        payload = (token + "\n").encode("ascii")
        view = memoryview(payload)
        written = 0
        while written < len(payload):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise LocalCapabilityError("Failed to write local capability file")
            written += n
        os.fsync(fd)
    except Exception:
        try:
            os.close(fd)
        finally:
            with suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
        raise
    os.close(fd)
    return tmp_name


def _posix_issue_capability(*, rotate: bool, base_dir: Path | None = None) -> Path:
    cap_path = get_local_capability_path(base_dir)
    config_dir = cap_path.parent.parent
    cap_dir = cap_path.parent

    try:
        os.lstat(config_dir)
    except FileNotFoundError:
        with suppress(FileExistsError):
            os.mkdir(config_dir, 0o755)
    _posix_verify_config_parent(config_dir)

    created_dir = False
    try:
        os.mkdir(cap_dir, 0o700)
        created_dir = True
    except FileExistsError:
        created_dir = False

    dir_fd = _posix_open_verified_dir_fd(cap_dir, allow_tighten_created=created_dir)
    try:
        if not rotate:
            try:
                os.lstat(LOCAL_CAPABILITY_FILENAME, dir_fd=dir_fd)
                exists = True
            except FileNotFoundError:
                exists = False
            if exists:
                if _posix_read_from_dir_fd(dir_fd) is None:
                    raise LocalCapabilityError(
                        "Existing local capability file is invalid or has unsafe permissions"
                    )
                return cap_path
        else:
            try:
                existing_st = os.lstat(LOCAL_CAPABILITY_FILENAME, dir_fd=dir_fd)
                if stat.S_ISLNK(existing_st.st_mode) or stat.S_ISDIR(existing_st.st_mode):
                    raise LocalCapabilityError(
                        "Existing local capability path is not a regular file"
                    )
            except FileNotFoundError:
                pass

        token = generate_local_capability()
        tmp_name = _posix_write_private_temp(dir_fd, token)
        try:
            if rotate:
                os.replace(
                    tmp_name,
                    LOCAL_CAPABILITY_FILENAME,
                    src_dir_fd=dir_fd,
                    dst_dir_fd=dir_fd,
                )
            else:
                try:
                    os.link(
                        tmp_name,
                        LOCAL_CAPABILITY_FILENAME,
                        src_dir_fd=dir_fd,
                        dst_dir_fd=dir_fd,
                    )
                except FileExistsError:
                    if _posix_read_from_dir_fd(dir_fd) is None:
                        raise LocalCapabilityError(
                            "Existing local capability file is invalid or has unsafe permissions"
                        ) from None
        finally:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            except OSError:
                pass

        with suppress(OSError):
            os.fsync(dir_fd)
        return cap_path
    finally:
        os.close(dir_fd)


# ---------------------------------------------------------------------------
# Windows NTFS secure storage (pure stdlib ctypes Win32 API)
# ---------------------------------------------------------------------------


if os.name == "nt":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _READ_CONTROL = 0x00020000
    _FILE_SHARE_READ = 0x00000001
    _FILE_SHARE_WRITE = 0x00000002
    _FILE_SHARE_DELETE = 0x00000004
    _CREATE_NEW = 1
    _OPEN_EXISTING = 3
    _FILE_ATTRIBUTE_DIRECTORY = 0x00000010
    _FILE_ATTRIBUTE_NORMAL = 0x00000080
    _FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_TYPE_DISK = 0x0001
    _FILE_PERSISTENT_ACLS = 0x00000008
    _MOVEFILE_REPLACE_EXISTING = 0x00000001
    _MOVEFILE_WRITE_THROUGH = 0x00000008
    _ERROR_FILE_EXISTS = 80
    _ERROR_ALREADY_EXISTS = 183

    _TOKEN_QUERY = 0x0008
    _TOKEN_USER_INFO_CLASS = 1
    _SE_FILE_OBJECT = 1
    _OWNER_SECURITY_INFORMATION = 0x00000001
    _DACL_SECURITY_INFORMATION = 0x00000004
    _SE_DACL_PROTECTED = 0x1000
    _SDDL_REVISION_1 = 1
    _ACL_SIZE_INFORMATION_CLASS = 2
    _ACCESS_ALLOWED_ACE_TYPE = 0
    _INHERITED_ACE = 0x10

    class _SECURITY_ATTRIBUTES(ctypes.Structure):  # noqa: N801 — Win32 ABI name
        _fields_ = [
            ("nLength", wintypes.DWORD),
            ("lpSecurityDescriptor", wintypes.LPVOID),
            ("bInheritHandle", wintypes.BOOL),
        ]

    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):  # noqa: N801 — Win32 ABI name
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _FILETIME),
            ("ftLastAccessTime", _FILETIME),
            ("ftLastWriteTime", _FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _ACL_SIZE_INFORMATION(ctypes.Structure):  # noqa: N801 — Win32 ABI name
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    class _ACE_HEADER(ctypes.Structure):  # noqa: N801 — Win32 ABI name
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", wintypes.WORD),
        ]

    class _SID_AND_ATTRIBUTES(ctypes.Structure):  # noqa: N801 — Win32 ABI name
        _fields_ = [
            ("Sid", wintypes.LPVOID),
            ("Attributes", wintypes.DWORD),
        ]

    class _TOKEN_USER(ctypes.Structure):  # noqa: N801 — Win32 ABI name
        _fields_ = [("User", _SID_AND_ATTRIBUTES)]

    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    _kernel32.LocalFree.restype = wintypes.HLOCAL
    _kernel32.CreateDirectoryW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
    ]
    _kernel32.CreateDirectoryW.restype = wintypes.BOOL
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(_SECURITY_ATTRIBUTES),
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.GetFileType.argtypes = [wintypes.HANDLE]
    _kernel32.GetFileType.restype = wintypes.DWORD
    _kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
    ]
    _kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.GetVolumeInformationByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    _kernel32.GetVolumeInformationByHandleW.restype = wintypes.BOOL
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.WriteFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    _kernel32.WriteFile.restype = wintypes.BOOL
    _kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    _kernel32.FlushFileBuffers.restype = wintypes.BOOL
    _kernel32.MoveFileExW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    _kernel32.MoveFileExW.restype = wintypes.BOOL

    _advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.LPWSTR),
    ]
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.ULONG),
    ]
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    _advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.LPVOID),
    ]
    _advapi32.GetSecurityInfo.restype = wintypes.DWORD
    _advapi32.GetSecurityDescriptorControl.argtypes = [
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    _advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    _advapi32.GetAclInformation.argtypes = [
        wintypes.LPVOID,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    _advapi32.GetAclInformation.restype = wintypes.BOOL
    _advapi32.GetAce.argtypes = [
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
    ]
    _advapi32.GetAce.restype = wintypes.BOOL

    def _win_sid_to_string(sid_ptr: int) -> str:
        str_ptr = wintypes.LPWSTR()
        if not _advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_ptr)):
            raise LocalCapabilityError("Failed to inspect Windows SID")
        try:
            value = str_ptr.value
            if not value:
                raise LocalCapabilityError("Empty Windows SID")
            return value
        finally:
            _kernel32.LocalFree(str_ptr)

    def _win_get_current_user_sid() -> str:
        token_handle = wintypes.HANDLE()
        if not _advapi32.OpenProcessToken(
            _kernel32.GetCurrentProcess(),
            _TOKEN_QUERY,
            ctypes.byref(token_handle),
        ):
            raise LocalCapabilityError("Failed to open Windows process token")
        try:
            needed = wintypes.DWORD(0)
            _advapi32.GetTokenInformation(
                token_handle,
                _TOKEN_USER_INFO_CLASS,
                None,
                0,
                ctypes.byref(needed),
            )
            if needed.value == 0:
                raise LocalCapabilityError("Failed to size Windows token user info")
            buf = ctypes.create_string_buffer(needed.value)
            if not _advapi32.GetTokenInformation(
                token_handle,
                _TOKEN_USER_INFO_CLASS,
                buf,
                needed.value,
                ctypes.byref(needed),
            ):
                raise LocalCapabilityError("Failed to read Windows token user info")
            token_user = ctypes.cast(buf, ctypes.POINTER(_TOKEN_USER)).contents
            return _win_sid_to_string(token_user.User.Sid)
        finally:
            _kernel32.CloseHandle(token_handle)

    def _win_verify_ntfs_and_type(handle: int, *, expect_dir: bool) -> _BY_HANDLE_FILE_INFORMATION:
        info = _BY_HANDLE_FILE_INFORMATION()
        if not _kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise LocalCapabilityError("Failed to inspect Windows file handle")
        if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise LocalCapabilityError("Reparse points are forbidden for local capability paths")
        is_dir = bool(info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY)
        if expect_dir and not is_dir:
            raise LocalCapabilityError("Expected local capability directory")
        if not expect_dir and (is_dir or _kernel32.GetFileType(handle) != _FILE_TYPE_DISK):
            raise LocalCapabilityError("Local capability path must be a regular disk file")

        fs_flags = wintypes.DWORD(0)
        fs_name = ctypes.create_unicode_buffer(64)
        if not _kernel32.GetVolumeInformationByHandleW(
            handle,
            None,
            0,
            None,
            None,
            ctypes.byref(fs_flags),
            fs_name,
            len(fs_name),
        ):
            raise LocalCapabilityError("Failed to verify Windows filesystem type")
        if fs_name.value.upper() != "NTFS" or not (fs_flags.value & _FILE_PERSISTENT_ACLS):
            raise LocalCapabilityError("Local capability requires NTFS with persistent ACLs")
        return info

    def _win_verify_private_acl(handle: int, owner_sid: str) -> None:
        psid_owner = wintypes.LPVOID()
        pdacl = wintypes.LPVOID()
        psd = wintypes.LPVOID()
        err = _advapi32.GetSecurityInfo(
            handle,
            _SE_FILE_OBJECT,
            _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
            ctypes.byref(psid_owner),
            None,
            ctypes.byref(pdacl),
            None,
            ctypes.byref(psd),
        )
        if err != 0 or not psd.value:
            raise LocalCapabilityError("Failed to inspect Windows ACL")
        try:
            if not psid_owner.value or _win_sid_to_string(psid_owner.value) != owner_sid:
                raise LocalCapabilityError("Windows local capability owner mismatch")
            if not pdacl.value:
                raise LocalCapabilityError("Windows local capability has unprotected NULL DACL")

            control = wintypes.WORD(0)
            revision = wintypes.DWORD(0)
            if not _advapi32.GetSecurityDescriptorControl(
                psd.value,
                ctypes.byref(control),
                ctypes.byref(revision),
            ):
                raise LocalCapabilityError("Failed to inspect Windows security descriptor control")
            if not (control.value & _SE_DACL_PROTECTED):
                raise LocalCapabilityError("Windows local capability DACL is not protected")

            acl_info = _ACL_SIZE_INFORMATION()
            if not _advapi32.GetAclInformation(
                pdacl.value,
                ctypes.byref(acl_info),
                ctypes.sizeof(acl_info),
                _ACL_SIZE_INFORMATION_CLASS,
            ):
                raise LocalCapabilityError("Failed to inspect Windows DACL entries")
            if acl_info.AceCount == 0:
                raise LocalCapabilityError("Windows local capability DACL is empty")

            allowed_sids = {owner_sid, _WIN_LOCAL_SYSTEM_SID}
            saw_owner = False
            for idx in range(acl_info.AceCount):
                ace_ptr = wintypes.LPVOID()
                if not (
                    _advapi32.GetAce(pdacl.value, idx, ctypes.byref(ace_ptr)) and ace_ptr.value
                ):
                    raise LocalCapabilityError("Failed to read Windows ACE")
                header = ctypes.cast(ace_ptr.value, ctypes.POINTER(_ACE_HEADER)).contents
                if header.AceType != _ACCESS_ALLOWED_ACE_TYPE:
                    raise LocalCapabilityError("Unexpected Windows ACE type on local capability")
                if header.AceFlags & _INHERITED_ACE:
                    raise LocalCapabilityError("Inherited ACE forbidden on local capability")
                # ACCESS_ALLOWED_ACE layout: ACE_HEADER (4 bytes) + ACCESS_MASK (4 bytes) + SID
                ace_sid_ptr = ace_ptr.value + 8
                ace_sid = _win_sid_to_string(ace_sid_ptr)
                if ace_sid not in allowed_sids:
                    raise LocalCapabilityError("Unexpected principal in Local capability ACL")
                if ace_sid == owner_sid:
                    saw_owner = True
            if not saw_owner:
                raise LocalCapabilityError("No owner principal in Local capability ACL")
        finally:
            _kernel32.LocalFree(psd.value)

    def _win_verify_non_reparse_dir(path: Path) -> None:
        handle = _kernel32.CreateFileW(
            str(path),
            _READ_CONTROL,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise LocalCapabilityError("Failed to open local capability parent directory")
        try:
            _win_verify_ntfs_and_type(handle, expect_dir=True)
        finally:
            _kernel32.CloseHandle(handle)

    def _win_verify_private_dir(cap_dir: Path, owner_sid: str) -> None:
        handle = _kernel32.CreateFileW(
            str(cap_dir),
            _READ_CONTROL,
            _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            raise LocalCapabilityError("Failed to open local capability directory")
        try:
            _win_verify_ntfs_and_type(handle, expect_dir=True)
            _win_verify_private_acl(handle, owner_sid)
        finally:
            _kernel32.CloseHandle(handle)

    def _win_sddl_security_attributes(sddl: str) -> tuple[_SECURITY_ATTRIBUTES, int]:
        sd_ptr = wintypes.LPVOID()
        if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl,
            _SDDL_REVISION_1,
            ctypes.byref(sd_ptr),
            None,
        ):
            raise LocalCapabilityError("Failed to construct Windows private security descriptor")
        sa = _SECURITY_ATTRIBUTES(
            nLength=ctypes.sizeof(_SECURITY_ATTRIBUTES),
            lpSecurityDescriptor=sd_ptr.value,
            bInheritHandle=False,
        )
        return sa, int(sd_ptr.value)

    def _win_read_capability(base_dir: Path | None = None) -> str | None:
        cap_path = get_local_capability_path(base_dir)
        config_dir = cap_path.parent.parent
        cap_dir = cap_path.parent
        try:
            owner_sid = _win_get_current_user_sid()
            _win_verify_non_reparse_dir(config_dir)
            _win_verify_private_dir(cap_dir, owner_sid)
        except (OSError, LocalCapabilityError):
            return None

        handle = _kernel32.CreateFileW(
            str(cap_path),
            _GENERIC_READ | _READ_CONTROL,
            _FILE_SHARE_READ,
            None,
            _OPEN_EXISTING,
            _FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if handle == _INVALID_HANDLE_VALUE:
            return None
        try:
            info = _win_verify_ntfs_and_type(handle, expect_dir=False)
            _win_verify_private_acl(handle, owner_sid)
            file_size = (info.nFileSizeHigh << 32) | info.nFileSizeLow
            if file_size <= 0 or file_size > MAX_CAPABILITY_FILE_BYTES:
                return None

            buf = ctypes.create_string_buffer(MAX_CAPABILITY_FILE_BYTES + 1)
            bytes_read = wintypes.DWORD(0)
            if not _kernel32.ReadFile(
                handle,
                buf,
                MAX_CAPABILITY_FILE_BYTES + 1,
                ctypes.byref(bytes_read),
                None,
            ):
                return None
            if bytes_read.value > MAX_CAPABILITY_FILE_BYTES:
                return None
            return _decode_capability_bytes(buf.raw[: bytes_read.value])
        except (OSError, LocalCapabilityError):
            return None
        finally:
            _kernel32.CloseHandle(handle)

    def _win_issue_capability(*, rotate: bool, base_dir: Path | None = None) -> Path:
        cap_path = get_local_capability_path(base_dir)
        config_dir = cap_path.parent.parent
        cap_dir = cap_path.parent

        owner_sid = _win_get_current_user_sid()
        if not config_dir.exists():
            os.mkdir(config_dir)
        _win_verify_non_reparse_dir(config_dir)

        dir_sddl = f"O:{owner_sid}D:P(A;OICI;FA;;;{owner_sid})(A;OICI;FA;;;SY)"
        dir_sa, dir_sd_ptr = _win_sddl_security_attributes(dir_sddl)
        try:
            if not _kernel32.CreateDirectoryW(str(cap_dir), ctypes.byref(dir_sa)):
                err = ctypes.get_last_error()
                if err != _ERROR_ALREADY_EXISTS:
                    raise LocalCapabilityError(
                        "Failed to create private Local capability directory"
                    )
        finally:
            _kernel32.LocalFree(dir_sd_ptr)
        _win_verify_private_dir(cap_dir, owner_sid)

        if not rotate and cap_path.exists():
            if _win_read_capability(base_dir=base_dir) is None:
                raise LocalCapabilityError(
                    "Existing local capability file is invalid or has unsafe ACL"
                )
            return cap_path

        if rotate and cap_path.exists():
            existing_h = _kernel32.CreateFileW(
                str(cap_path),
                _READ_CONTROL,
                _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            if existing_h == _INVALID_HANDLE_VALUE:
                raise LocalCapabilityError("Failed to inspect existing local capability file")
            try:
                _win_verify_ntfs_and_type(existing_h, expect_dir=False)
            finally:
                _kernel32.CloseHandle(existing_h)

        token = generate_local_capability()
        tmp_path = cap_dir / f".{LOCAL_CAPABILITY_FILENAME}.{secrets.token_hex(8)}.tmp"
        file_sddl = f"O:{owner_sid}D:P(A;;FA;;;{owner_sid})(A;;FA;;;SY)"
        file_sa, file_sd_ptr = _win_sddl_security_attributes(file_sddl)
        try:
            handle = _kernel32.CreateFileW(
                str(tmp_path),
                _GENERIC_WRITE,
                0,
                ctypes.byref(file_sa),
                _CREATE_NEW,
                _FILE_ATTRIBUTE_NORMAL | _FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
        finally:
            _kernel32.LocalFree(file_sd_ptr)

        if handle == _INVALID_HANDLE_VALUE:
            raise LocalCapabilityError("Failed to create private local capability temp file")
        try:
            payload = (token + "\n").encode("ascii")
            written = wintypes.DWORD(0)
            if not _kernel32.WriteFile(
                handle,
                payload,
                len(payload),
                ctypes.byref(written),
                None,
            ) or written.value != len(payload):
                raise LocalCapabilityError("Failed to write local capability temp file")
            _kernel32.FlushFileBuffers(handle)
        except Exception:
            _kernel32.CloseHandle(handle)
            with suppress(OSError):
                os.unlink(tmp_path)
            raise
        _kernel32.CloseHandle(handle)

        try:
            flags = (_MOVEFILE_REPLACE_EXISTING | _MOVEFILE_WRITE_THROUGH) if rotate else 0
            if not _kernel32.MoveFileExW(str(tmp_path), str(cap_path), flags):
                err = ctypes.get_last_error()
                if not rotate and err in (_ERROR_ALREADY_EXISTS, _ERROR_FILE_EXISTS):
                    if _win_read_capability(base_dir=base_dir) is None:
                        raise LocalCapabilityError(
                            "Existing local capability file is invalid or has unsafe ACL"
                        )
                    return cap_path
                raise LocalCapabilityError("Failed to publish local capability file")
        finally:
            with suppress(OSError):
                os.unlink(tmp_path)

        return cap_path


# ---------------------------------------------------------------------------
# Public cross-platform API
# ---------------------------------------------------------------------------


def issue_local_capability(*, rotate: bool = False, base_dir: Path | None = None) -> Path:
    """Create (or rotate) the host-private local capability file and return its path.

    - ``rotate=False`` (default): idempotent; keeps an existing valid private file
      and never replaces it under concurrent initial issuance.
    - ``rotate=True``: atomically replaces the file with a fresh 32-byte capability.
      Rotation requires stopping/restarting the local daemon so active listeners
      and sessions pick up the new authority state cleanly.

    Never returns or logs the raw capability secret.
    """
    if _is_supported_posix():
        return _posix_issue_capability(rotate=rotate, base_dir=base_dir)
    if os.name == "nt":
        return _win_issue_capability(rotate=rotate, base_dir=base_dir)
    raise LocalCapabilityError("Unsupported platform for local capability storage")


def read_local_capability(*, base_dir: Path | None = None) -> str | None:
    """Read the local capability secret for trusted in-process callers and CLI.

    Returns ``None`` on missing file, unsupported platform/filesystem, symlink or
    reparse point, unsafe permissions/ACL, or malformed content. Never leaks
    capability values in errors or logs.
    """
    if _is_supported_posix():
        return _posix_read_capability(base_dir=base_dir)
    if os.name == "nt":
        return _win_read_capability(base_dir=base_dir)
    return None


# ---------------------------------------------------------------------------
# Loopback-only CLI
# ---------------------------------------------------------------------------


def _resolve_cli_loopback_target(port_override: int | None = None) -> tuple[str, int, str]:
    """Resolve exact loopback ``(connect_host, port, host_header)`` from bind settings."""
    from app.core.config import get_panel_bind

    bind_host, bind_port = get_panel_bind()

    eff_port = bind_port if port_override is None else int(port_override)
    if not (1 <= eff_port <= 65535):
        raise LocalCapabilityError("Port must be between 1 and 65535")

    cleaned = (bind_host or "").strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]

    if cleaned == "localhost":
        connect_host = "127.0.0.1"
    else:
        try:
            addr = ipaddress.ip_address(cleaned)
        except ValueError as exc:
            raise LocalCapabilityError("Panel bind host is not a valid loopback address") from exc
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if not addr.is_loopback:
            raise LocalCapabilityError("CLI only connects to a loopback-bound local panel")
        connect_host = str(addr)

    formatted_host = f"[{connect_host}]" if ":" in connect_host else connect_host
    host_header = formatted_host if eff_port == 80 else f"{formatted_host}:{eff_port}"
    return connect_host, eff_port, host_header


def _cli_http_request(
    method: str,
    path: str,
    *,
    port: int | None = None,
    json_body: dict[str, Any] | None = None,
) -> int:
    token = read_local_capability()
    if token is None:
        raise LocalCapabilityError(
            "Local capability file is missing or failed security validation"
        )
    connect_host, eff_port, host_header = _resolve_cli_loopback_target(port)

    headers: dict[str, str] = {
        "Host": host_header,
        "X-ONX-Intent": "1",
        LOCAL_CAPABILITY_HEADER: token,
        "Accept": "application/json",
    }
    body_bytes: bytes | None = None
    if json_body is not None:
        body_bytes = json.dumps(json_body, separators=(",", ":")).encode("utf-8")
        headers["Content-Type"] = "application/json"

    conn = http.client.HTTPConnection(connect_host, eff_port, timeout=10)
    try:
        conn.request(method, path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        resp.close()
        return int(resp.status)
    except OSError as exc:
        raise LocalCapabilityError("Failed to connect to local loopback listener") from exc
    finally:
        conn.close()


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.core.local_capability",
        description="Manage and verify the host-private ONX local authority capability.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("issue", help="Ensure the local capability file exists (idempotent).")
    sub.add_parser(
        "rotate",
        help="Atomically rotate the local capability file (requires daemon stop/restart).",
    )

    for cmd, help_text in (
        ("verify", "Verify capability authentication against the active local listener."),
        ("enable", "Require local capability on the active local listener."),
        ("disable", "Allow baseline local loopback without capability on the active listener."),
    ):
        p = sub.add_parser(cmd, help=help_text)
        p.add_argument(
            "--port",
            type=int,
            default=None,
            help="Active local listener port (defaults to configured panel bind port).",
        )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    cmd: str = args.command

    try:
        if cmd == "issue":
            path = issue_local_capability(rotate=False)
            print(f"Local capability ready: {path}")
            return 0

        if cmd == "rotate":
            path = issue_local_capability(rotate=True)
            print(
                f"Local capability rotated: {path} "
                "(restart the local daemon to apply across active listeners/sessions)"
            )
            return 0

        if cmd == "verify":
            status = _cli_http_request("GET", "/api/v1/auth/me", port=args.port)
            if status == 200:
                print("Local capability verified.")
                return 0
            print(f"Verification failed (HTTP {status}).", file=sys.stderr)
            return 1

        if cmd in ("enable", "disable"):
            require = cmd == "enable"
            status = _cli_http_request(
                "PUT",
                "/api/v1/setup/local-capability",
                port=args.port,
                json_body={"require_local_capability": require},
            )
            if status == 200:
                state_label = "enabled" if require else "disabled"
                print(f"Local capability requirement {state_label}.")
                return 0
            print(
                f"Could not update Local capability requirement (HTTP {status}).", file=sys.stderr,
            )
            return 1

        print("Unknown command.", file=sys.stderr)
        return 2
    except LocalCapabilityError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print("Error: local capability operation failed.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
