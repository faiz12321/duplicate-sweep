"""Windows-only stable handles for verified, no-replace moves."""
import ctypes as C
from ctypes import wintypes as W
import msvcrt
import os
import struct
from contextlib import ExitStack, contextmanager

K = C.WinDLL("kernel32", use_last_error=True)


def _bind(name, result, *args):
    fn = getattr(K, name)
    fn.restype = result
    fn.argtypes = args
    return fn


_open = _bind("CreateFileW", W.HANDLE, W.LPCWSTR, W.DWORD, W.DWORD,
              C.c_void_p, W.DWORD, W.DWORD, W.HANDLE)
_close = _bind("CloseHandle", W.BOOL, W.HANDLE)
_get = _bind("GetFileInformationByHandleEx", W.BOOL, W.HANDLE, C.c_int,
             C.c_void_p, W.DWORD)
_set = _bind("SetFileInformationByHandle", W.BOOL, W.HANDLE, C.c_int,
             C.c_void_p, W.DWORD)
_INVALID = C.c_void_p(-1).value
_REPARSE = 0x400
_DIRECTORY = 0x10
_OPEN_FLAGS = 0x00200000 | 0x02000000  # open reparse itself; permit directory handles


def _handle(path, access, share):
    h = _open(path, access, share, None, 3, _OPEN_FLAGS, None)
    if h == _INVALID:
        raise C.WinError(C.get_last_error())
    return h


def _attrs(h):
    buf = (W.DWORD * 2)()
    if not _get(h, 9, buf, C.sizeof(buf)):  # FileAttributeTagInfo
        raise C.WinError(C.get_last_error())
    return buf[0]


def _pin_parent(stack, path, seen):
    parents = []
    current = os.path.dirname(os.path.abspath(path))
    while current not in parents:
        parents.append(current)
        current = os.path.dirname(current)
    for part in reversed(parents):
        key = os.path.normcase(part)
        if key in seen:
            continue
        h = _handle(part, 0x80, 3)  # attributes only; no delete sharing
        stack.callback(_close, h)
        attrs = _attrs(h)
        if attrs & _REPARSE or not attrs & _DIRECTORY:
            raise OSError("A parent is not a plain directory.")
        seen.add(key)


def _plain_stream(h):
    # FILE_STREAM_INFO has a 24-byte prefix followed by the UTF-16 name.
    # Refuse unknown/unsupported stream enumeration rather than guessing.
    buf = C.create_string_buffer(65536)
    if not _get(h, 7, buf, len(buf)):
        raise C.WinError(C.get_last_error())
    next_entry, n = struct.unpack_from("<II", buf)
    return (next_entry == 0 and n == len("::$DATA".encode("utf-16-le"))
            and buf[24:24 + n] == "::$DATA".encode("utf-16-le"))


@contextmanager
def open_plain(path, *, destination=None, streams=True):
    """Pin path ancestors and deny writes/deletes while reading the file."""
    with ExitStack() as stack:
        seen = set()
        _pin_parent(stack, path, seen)
        if destination is not None:
            _pin_parent(stack, destination, seen)
        access = 0x80000000 | (0x10000 if destination is not None else 0)
        h = _handle(path, access, 1)
        try:
            attrs = _attrs(h)
            if attrs & (_REPARSE | _DIRECTORY | 0x00441000):
                raise OSError("Not a plain, local file.")
            if streams and not _plain_stream(h):
                raise OSError("Files with alternate data streams are skipped.")
            fd = msvcrt.open_osfhandle(h, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _close(h)
            raise
        with os.fdopen(fd, "rb") as f:
            yield f


class _Rename(C.Structure):
    _fields_ = [("flags", W.DWORD), ("root", W.HANDLE),
                ("length", W.DWORD), ("name", W.WCHAR * 1)]


def rename_open_file(file, destination):
    name = os.path.abspath(destination).encode("utf-16-le")
    buf = C.create_string_buffer(_Rename.name.offset + len(name) + 2)
    info = _Rename.from_buffer(buf)
    info.length = len(name)
    C.memmove(C.addressof(buf) + _Rename.name.offset, name, len(name))
    if not _set(msvcrt.get_osfhandle(file.fileno()), 3, buf, len(buf)):
        raise C.WinError(C.get_last_error())
