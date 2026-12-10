"""Duplicate Sweep core: find exact duplicate files and move them to a safe
holding folder, with a verified undo. Duplicate Sweep itself never deletes.

Design rules (the product's safety contract):
- A file is a duplicate only when its full content hash matches another file.
- Exactly one copy per content group is kept in place (the "winner"), and
  every member of a group is re-verified right before anything in it moves;
  a changed or vanished set is left fully in place.
- Sweeping MOVES the extra copies into a holding folder; it never deletes.
  Every move is written to the journal (and flushed to disk) BEFORE it
  happens, and moves never replace an existing file.
- Undo reads the journal, re-checks every held file's size and content hash
  before moving it back, and never overwrites an existing file.
- Links, junctions and reparse points are refused everywhere: as the leaf
  AND as any ancestor checked; on Windows
  attribute-marked reparse points are refused conservatively.
- Network locations (UNC paths, mapped network drives, network mounts) and
  risky roots (any whole drive, Windows and program folders, the holding
  folder itself, system/cache folders named as explicit roots) are refused.

Journal format (v3): one JSON object per line. First line is the header
{"manifest", "root", "secret"}. Each swept file is a move record
{"id", "payload", "original", "hash", "size", "algo"} written BEFORE its
move; payloads live under payloads/<record id>, so payload names are never
reused across sweeps. Each restore appends a resolution record
{"resolved": id, "state", "restored_to"}, so retries and restarts know
exactly what is still pending. A damaged journal (torn line, junk, over
the line count/size caps) refuses new sweeps and blocks an all-clear.

Ownership: an app-owned registry (journals.json in the user's profile, or
the file named by DUPE_SWEEP_REGISTRY) binds each holding folder to its
scan root and a random secret that the journal header must match. Sweep,
and undo both require that agreement before moving anything. This
defends the app against acting on a folder that merely LOOKS like one of
its holding folders; it cannot defend against someone who can write both
the holding folder and the user's profile (see README Limits).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import uuid
from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor

HOLDING_NAME = "Duplicate Sweep Holding"
MANIFEST_NAME = "_duplicate_sweep_manifest.jsonl"
MANIFEST_HEADER = "duplicate-sweep-manifest-v3"
HASH_ALGO = "blake2b-256"
LOCK_NAME = ".duplicate-sweep.lock"
PAYLOAD_DIR = "payloads"
CHUNK = 1024 * 1024          # 1 MB read chunks for full hashing
QUICK_BYTES = 64 * 1024      # first/last bytes used for the quick pass
WORKERS = 4
MAX_MANIFEST_LINES = 200000  # safety bound on journal reads AND writes
MAX_MANIFEST_LINE = 65536    # safety bound on one journal line, in bytes

# Directory names we never descend into (case-insensitive), and which are
# also refused when named directly as a folder to work on.
SKIP_DIRS = {
    "$recycle.bin",
    "system volume information",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
    HOLDING_NAME.lower(),
}

# Windows device names that are never safe as file names.
_DOS_DEVICES = {
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
}

# Files with these Windows attributes are cloud placeholders / offline; do
# not open them (opening would trigger a download). Best effort, Windows only.
_WIN_OFFLINE_ATTRS = 0x00001000 | 0x00040000 | 0x00400000  # OFFLINE | RECALL_ON_OPEN | RECALL_ON_DATA_ACCESS

# Network filesystem types refused on POSIX mounts (best effort).
_NET_FS_TYPES = {"nfs", "nfs4", "cifs", "smbfs", "smb3", "sshfs", "davfs", "ncpfs"}


class UnsafePathError(Exception):
    """Raised when a scan or move target is somewhere we refuse to touch."""


# --------------------------------------------------------------------------
# Path safety
# --------------------------------------------------------------------------

if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _get_attrs = _kernel32.GetFileAttributesW
    _get_attrs.argtypes = [wintypes.LPCWSTR]
    _get_attrs.restype = wintypes.DWORD


def _is_link(path: str) -> bool:
    if os.name != "nt":
        return os.path.islink(path)
    attrs = _get_attrs(path)
    if attrs == 0xFFFFFFFF:
        # An absent leaf is normal when preparing a no-replace move.
        # Access denied and other probe failures must not look safe.
        return ctypes.get_last_error() not in (2, 3)
    return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)



def _has_link_ancestor(path: str, stop: str | None = None) -> bool:
    """True if any ancestor of path (up to but excluding stop) is a link.

    With stop=None, checks every ancestor up to the filesystem root.
    The path itself is not checked here; callers check it separately.
    """
    path = os.path.abspath(path)
    stop_norm = os.path.normcase(os.path.normpath(stop)) if stop else None
    parent = os.path.dirname(path)
    while parent and parent != path:
        if stop_norm and os.path.normcase(os.path.normpath(parent)) == stop_norm:
            return False
        if _is_link(parent):
            return True
        new_parent = os.path.dirname(parent)
        if new_parent == parent:
            break
        parent = new_parent
    return False


def _real_basename(path: str) -> str | None:
    """The actual on-disk spelling of path's final component, or None.

    On case-insensitive filesystems, os.path.basename of a constructed
    string says nothing about the real casing; the parent's listing does.
    """
    parent = os.path.dirname(os.path.normpath(path)) or "."
    want = os.path.normcase(os.path.basename(os.path.normpath(path)))
    try:
        with os.scandir(parent) as it:
            for entry in it:
                if os.path.normcase(entry.name) == want:
                    return entry.name
    except OSError:
        return None
    return None


def _win_drive_type(root: str):
    """GetDriveTypeW for the root's drive on Windows; None elsewhere/error."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        drive = os.path.splitdrive(os.path.abspath(root))[0] + "\\"
        return ctypes.windll.kernel32.GetDriveTypeW(drive)  # type: ignore[attr-defined]
    except Exception:
        return None


def _posix_mount_fs(root: str):
    """Filesystem type of the mount containing root (Linux best effort)."""
    try:
        root = os.path.realpath(root)
        best = None
        with open("/proc/self/mounts", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp = parts[1].replace("\\040", " ")
                if root == mp or root.startswith(mp.rstrip(os.sep) + os.sep):
                    if best is None or len(mp) > len(best[0]):
                        best = (mp, parts[2])
        return best[1] if best else None
    except OSError:
        return None


def _protected_prefixes() -> list:
    """Canonical prefixes that may never be scan roots, Windows or POSIX."""
    out = []
    if os.name == "nt":
        for var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)",
                    "ProgramFiles(arm)", "ProgramData"):
            v = os.environ.get(var)
            if v:
                out.append(os.path.normcase(os.path.normpath(os.path.realpath(v))))
    else:
        for p in ("/etc", "/usr", "/bin", "/sbin", "/boot", "/proc", "/sys",
                  "/dev"):
            out.append(os.path.normcase(os.path.normpath(p)))
    return out


def _is_drive_root(norm: str) -> bool:
    return bool(re.match(r"^[a-z]:\\?$", norm)) or norm == os.path.normcase(os.sep)


def check_root(root: str) -> str:
    """THE one folder policy, applied before any file I/O at every entry
    point. Returns the normalized absolute path.

    Refuses: links or linked ancestors; UNC/extended/device paths; network
    drives and mounts (fail-closed on Windows when the drive type cannot be
    determined); any whole drive root; the Windows/program folders; any
    folder whose own name is a system/cache name (AppData, Recycle Bin,
    the holding folder name, ...); and anything inside a holding folder.
    """
    if not root or not str(root).strip():
        raise UnsafePathError("Choose a folder to scan.")
    raw = str(root).strip()
    if raw.startswith("\\\\") or raw.startswith("//"):
        raise UnsafePathError("Network locations are not supported. "
                              "Pick a folder on this PC.")
    if raw.startswith("\\?"):
        raise UnsafePathError("That kind of path is not supported.")
    root = os.path.abspath(os.path.expanduser(raw))

    # Drive/local policy BEFORE any filesystem probes, and fail closed:
    # if we cannot tell what kind of drive this is, we do not touch it.
    if os.name == "nt":
        dt = _win_drive_type(root)
        # DRIVE_REMOVABLE=2, DRIVE_FIXED=3, DRIVE_RAMDISK=6 are local.
        if dt not in (2, 3, 6):
            raise UnsafePathError(
                "That drive is not a local disk. Pick a folder on this PC.")
    else:
        fs = _posix_mount_fs(root)
        if fs and fs.lower() in _NET_FS_TYPES:
            raise UnsafePathError(
                "That folder is on a network drive. Pick a folder on this PC.")

    if _is_link(root):
        raise UnsafePathError("That folder is a link. Pick the real folder.")
    if _has_link_ancestor(root):
        raise UnsafePathError(
            "A folder above that one is a link. Pick the real folder.")
    if not os.path.isdir(root):
        raise UnsafePathError("That folder does not exist: " + root)

    norm = os.path.normcase(os.path.normpath(os.path.realpath(root)))
    if _is_drive_root(norm):
        raise UnsafePathError(
            "Scanning a whole drive is not allowed. "
            "Pick a folder inside it, like Documents or Pictures.")
    for prot in _protected_prefixes():
        if norm == prot or norm.startswith(prot + os.sep):
            raise UnsafePathError(
                "Folders inside Windows or program folders are off limits. "
                "Pick one of your own folders.")

    # The folder itself (or anything above it up to the drive) may not be a
    # system/cache name or the holding folder: that keeps recovery payloads
    # and OS caches out of scope even when named directly.
    parts = [p.lower() for p in
             os.path.normpath(root).replace("/", os.sep).split(os.sep) if p]
    for part in parts:
        if part in SKIP_DIRS:
            raise UnsafePathError(
                "That folder is a system or recovery folder. "
                "Pick one of your own folders.")
    return root


def holding_path_for(root: str) -> str:
    return os.path.join(root, HOLDING_NAME)


# --------------------------------------------------------------------------
# Ownership registry (app-owned binding of holding folder <-> scan root)
# --------------------------------------------------------------------------

def _registry_path() -> str:
    override = os.environ.get("DUPE_SWEEP_REGISTRY")
    if override:
        return override
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "Duplicate Sweep", "journals.json")
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "duplicate-sweep", "journals.json")


MAX_REGISTRY_BYTES = 8 * 1024 * 1024


def _registry_load() -> dict:
    try:
        with open(_registry_path(), "rb") as f:
            raw = f.read(MAX_REGISTRY_BYTES + 1)
        if len(raw) > MAX_REGISTRY_BYTES:
            raise UnsafePathError("The recovery registry is too large.")
        data = json.loads(raw)
        if (isinstance(data, dict) and data.get("version") == 1 and
                isinstance(data.get("holdings"), dict) and
                all(isinstance(v, dict) and isinstance(v.get("root"), str) and
                    isinstance(v.get("secret"), str) for v in data["holdings"].values())):
            return data["holdings"]
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as e:
        raise UnsafePathError("The app could not read its recovery registry.") from e
    raise UnsafePathError("The recovery registry has an unknown format.")


def _registry_save(holdings: dict) -> None:
    path = os.path.abspath(_registry_path())
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = json.dumps({"version": 1, "holdings": holdings}).encode("utf-8")
    if len(raw) > MAX_REGISTRY_BYTES:
        raise UnsafePathError("The recovery registry is full. No files were moved.")
    tmp = path + "." + uuid.uuid4().hex + ".tmp"
    try:
        with open(tmp, "xb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        _replace_metadata(tmp, path)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)


def _replace_metadata(tmp, path):
    if os.name == "nt":
        move = _kernel32.MoveFileExW
        move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
        move.restype = wintypes.BOOL
        if not move(tmp, path, 0x1 | 0x8):  # replace app metadata; write through
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        os.replace(tmp, path)
        _sync_directory(os.path.dirname(path))


def _sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.realpath(path)))


def _registry_entry(holding: str):
    entry = _registry_load().get(_norm(holding))
    return entry if isinstance(entry, dict) else None


# --------------------------------------------------------------------------
# Scanning
# --------------------------------------------------------------------------

def _is_cloud_placeholder(path: str) -> bool:
    """Best effort: True if a file is a Windows cloud placeholder (do not open)."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))  # type: ignore[attr-defined]
        if attrs == -1:
            return False
        return bool(attrs & _WIN_OFFLINE_ATTRS)
    except Exception:
        return False


def iter_files(root: str, stats: dict | None = None):
    """Yield (path, size) for every regular, non-link file under root.

    scandir-based. Never follows directory links, skips system/cache folders
    and the holding folder, skips Windows shortcuts (.lnk) and Windows cloud
    placeholders (opening one would trigger a download). Folders/files that
    cannot be read are counted in stats['unreadable'] when stats is given;
    skipped links/shortcuts in stats['links'].
    """
    root = os.path.abspath(root)
    stack = [root]
    while stack:
        dirpath = stack.pop()
        try:
            entries = list(os.scandir(dirpath))
        except OSError:
            if stats is not None:
                stats["unreadable"] = stats.get("unreadable", 0) + 1
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.lower() in SKIP_DIRS or _is_link(entry.path):
                        continue
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    if _is_cloud_placeholder(entry.path):
                        if stats is not None:
                            stats["offline"] = stats.get("offline", 0) + 1
                        continue
                    if _is_link(entry.path):
                        if stats is not None:
                            stats["links"] = stats.get("links", 0) + 1
                        continue
                    if os.name == "nt" and entry.name.lower().endswith(".lnk"):
                        if stats is not None:
                            stats["links"] = stats.get("links", 0) + 1
                        continue
                    yield entry.path, entry.stat(follow_symlinks=False).st_size
            except OSError:
                if stats is not None:
                    stats["unreadable"] = stats.get("unreadable", 0) + 1
                continue


@contextmanager
def _plain_reader(path):
    if os.name == "nt":
        from . import winfiles
        with winfiles.open_plain(path) as f:
            yield f
    else:
        with ExitStack() as stack:
            parent, leaf = _pin_posix_parent(stack, path)
            fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as f:
                if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                    raise OSError("Not a regular file.")
                yield f


def _hash_read(f, size, quick=False):
    if os.fstat(f.fileno()).st_size != size:
        raise OSError("File size changed.")
    h = hashlib.blake2b(digest_size=32)
    h.update(str(size).encode())
    if quick and size > QUICK_BYTES:
        h.update(f.read(QUICK_BYTES))
        f.seek(-QUICK_BYTES, os.SEEK_END)
        h.update(f.read(QUICK_BYTES))
    else:
        while data := f.read(CHUNK):
            h.update(data)
    return h.hexdigest()


def _quick_hash(path: str, size: int) -> str:
    with _plain_reader(path) as f:
        return _hash_read(f, size, quick=True)


def _content_id(path: str, size: int) -> str:
    with _plain_reader(path) as f:
        return _hash_read(f, size)


def _file_identity(path: str):
    """(device, inode) pair - two paths with the same identity are ONE file."""
    try:
        st = os.stat(path, follow_symlinks=False)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _group_by(items, keyfunc):
    groups = {}
    for item in items:
        groups.setdefault(keyfunc(item), []).append(item)
    return groups


class ScanResult:
    def __init__(self):
        self.groups = []          # list of {"hash": str, "size": int, "files": [paths]}
        self.scanned = 0          # files walked
        self.unreadable = 0       # files/folders that could not be read
        self.offline = 0          # cloud placeholders skipped (Windows)
        self.links = 0            # links and shortcuts skipped
        self.zero_byte = 0
        self.duplicate_files = 0  # non-winner copies across all groups
        self.wasted_bytes = 0     # bytes taken by non-winner copies

    def summary(self):
        return {
            "files_scanned": self.scanned,
            "duplicate_groups": len(self.groups),
            "duplicate_files": self.duplicate_files,
            "wasted_bytes": self.wasted_bytes,
            "unreadable": self.unreadable,
            "offline": self.offline,
            "links": self.links,
            "zero_byte": self.zero_byte,
        }


def _path_rank(path: str):
    """Deterministic 'shortest path' rank: fewest parts, fewest chars, name."""
    norm = os.path.normpath(path)
    return (len(norm.split(os.sep)), len(norm), norm)


def scan(root: str, progress=None, workers: int = WORKERS) -> ScanResult:
    """Find groups of exact duplicate files under root.

    Three passes keep big scans fast: group by size, then by a quick
    first/last-bytes hash, then by a full content hash. Only groups that
    survive every pass are duplicates. Hard-linked paths (two names for the
    same file) count as one file, not a duplicate.
    progress(stage, done, total) is called as work advances.
    """
    root = check_root(root)
    result = ScanResult()

    def report(stage, done, total):
        if progress:
            progress(stage, done, total)

    # Pass 1: walk and group by size.
    stats = {"unreadable": 0, "offline": 0, "links": 0}
    files = []
    for path, size in iter_files(root, stats):
        result.scanned += 1
        if size == 0:
            result.zero_byte += 1
            continue
        files.append((path, size))
        if result.scanned % 2000 == 0:
            report("walk", result.scanned, 0)
    report("walk", result.scanned, 0)
    result.unreadable = stats["unreadable"]
    result.offline = stats["offline"]
    result.links = stats["links"]

    size_groups = [g for g in _group_by(files, lambda t: t[1]).values() if len(g) > 1]
    candidates = [(p, s) for g in size_groups for p, s in g]

    # Pass 2: quick hash. For small files the quick pass already reads the
    # whole content, so that hash is a full-content hash and those groups
    # need no third pass.
    quick = {}
    unreadable = [0]
    lock = threading.Lock()

    def quick_one(item):
        path, size = item
        try:
            qh = _quick_hash(path, size)
        except OSError:
            with lock:
                unreadable[0] += 1
            return
        with lock:
            quick.setdefault((size, qh), []).append(path)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        done = 0
        for _ in pool.map(quick_one, candidates):
            done += 1
            if done % 500 == 0 or done == len(candidates):
                report("quick", done, len(candidates))

    full = {}
    finalists = []
    for (size, qh), paths in quick.items():
        if len(paths) <= 1:
            continue
        if size <= QUICK_BYTES:
            full[(size, qh)] = paths  # small file: quick hash IS the full hash
        else:
            finalists.extend((p, size) for p in paths)

    # Pass 3: full hash, only for big same-quick-hash candidates.
    def full_one(item):
        path, size = item
        try:
            fh = _content_id(path, size)
        except OSError:
            with lock:
                unreadable[0] += 1
            return path, size, None
        return path, size, fh

    with ThreadPoolExecutor(max_workers=workers) as pool:
        done = 0
        for path, size, fh in pool.map(full_one, finalists):
            done += 1
            if fh is not None:
                with lock:
                    full.setdefault((size, fh), []).append(path)
            if done % 200 == 0 or done == len(finalists):
                report("full", done, len(finalists))
    result.unreadable += unreadable[0]

    for (size, fh), paths in sorted(full.items()):
        # Collapse hard links: several names for one inode are one file.
        # Keep the deterministic "shortest" name, not whichever hashed first.
        by_id = {}
        for p in paths:
            ident = _file_identity(p)
            key = ident if ident is not None else ("path", p)
            if key not in by_id or _path_rank(p) < _path_rank(by_id[key]):
                by_id[key] = p
        unique_paths = sorted(by_id.values())
        if len(unique_paths) > 1:
            result.groups.append({"hash": fh, "size": size, "files": unique_paths})
            result.duplicate_files += len(unique_paths) - 1
            result.wasted_bytes += (len(unique_paths) - 1) * size
    report("done", 1, 1)
    return result


def pick_winner(paths, rule: str = "shortest") -> str:
    """Choose the one copy that stays in place. The rest may be swept."""
    if rule == "oldest":
        return min(paths, key=lambda p: (os.path.getmtime(p), len(p), p))
    if rule == "newest":
        return max(paths, key=lambda p: (os.path.getmtime(p), -len(p)))
    # default: shortest path (fewest parts, then fewest chars), oldest first
    return min(
        paths,
        key=lambda p: _path_rank(p) + (os.path.getmtime(p),),
    )


# --------------------------------------------------------------------------
# Name and record safety
# --------------------------------------------------------------------------

def _safe_rel(root: str, path: str) -> str:
    """Relative path of path under root, refusing escapes component-wise."""
    rel = os.path.relpath(path, root)
    if os.path.isabs(rel):
        raise UnsafePathError("File escaped the scan folder: " + path)
    if any(part == ".." for part in re.split(r"[/\\]", rel)):
        raise UnsafePathError("File escaped the scan folder: " + path)
    return rel


def _safe_record_name(name) -> str | None:
    """Validate a journal name/original field. Returns it normalized, or None.

    Component-wise: refuses absolute paths, drive letters, ".." components
    (in the raw spelling, on both separators), ADS syntax (a colon
    anywhere), Windows device names, and components with a trailing space
    or dot. Ordinary names like "..notes" are fine.
    """
    if not isinstance(name, str) or not name or len(name) > 1024:
        return None
    if os.path.isabs(name) or re.match(r"^[A-Za-z]:", name):
        return None
    if ":" in name or "\x00" in name:
        return None
    # Reject parent references in the RAW spelling, splitting on both
    # separators, so tricks like "a/../b" or "..\\x" on POSIX die here.
    if any(part == ".." for part in re.split(r"[/\\]", name)):
        return None
    norm = os.path.normpath(name)
    if norm == ".":
        return None
    parts = norm.replace("/", os.sep).split(os.sep)
    if any(part in ("", "..") for part in parts):
        return None
    for part in parts:
        if part != part.rstrip(" ."):
            return None
        stem = part.split(".")[0].lower()
        if stem in _DOS_DEVICES:
            return None
    return norm


def _unique_dest(dest: str) -> str:
    if not os.path.lexists(dest) and not _is_link(dest):
        return dest
    parent, leaf = os.path.split(dest)
    base, ext = os.path.splitext(leaf)
    units = (lambda x: len(x.encode("utf-16-le")) // 2) if os.name == "nt" else (lambda x: len(os.fsencode(x)))
    limit = 255 if os.name == "nt" else os.pathconf(parent, "PC_NAME_MAX")
    for n in range(2, 10002):
        suffix = " (%d)" % n
        tail = ext
        while units(tail + suffix) >= limit:
            tail = tail[:-1]
        stem = base
        while units(stem + suffix + tail) > limit:
            stem = stem[:-1]
        cand = os.path.join(parent, stem + suffix + tail)
        if not os.path.lexists(cand) and not _is_link(cand):
            return cand
    raise UnsafePathError("Could not find an unused restore name.")


# --------------------------------------------------------------------------
# Cross-process lock (advisory, per scan root)
# --------------------------------------------------------------------------

class RootLock:
    """Best-effort advisory lock so two Duplicate Sweep processes do not
    sweep or undo the same folder at once. The lock file's own path is
    screened for links before it is opened."""

    def __init__(self, root: str, name=LOCK_NAME):
        self.root = root
        self.path = os.path.join(root, name)
        self._fh = None

    def acquire(self):
        if _has_link_ancestor(self.path) or _is_link(self.path):
            raise UnsafePathError("The lock file path goes through a link.")
        try:
            if os.name == "nt":
                self._fh = open(self.path, "a+b")
            else:
                with ExitStack() as stack:
                    parent, leaf = _pin_posix_parent(stack, self.path)
                    fd = os.open(leaf, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
                    self._fh = os.fdopen(fd, "r+b")
            lockstat = os.fstat(self._fh.fileno())
            if not stat.S_ISREG(lockstat.st_mode) or lockstat.st_nlink != 1 or lockstat.st_size != 0:
                self._fh.close()
                self._fh = None
                raise UnsafePathError("The lock path is occupied by a file the app cannot use.")
        except OSError as e:
            raise UnsafePathError("Could not create a lock file: " + str(e))
        try:
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError):
            self._fh.close()
            self._fh = None
            raise UnsafePathError(
                "Another Duplicate Sweep is already working in this folder. "
                "Let it finish first.")

    def release(self):
        if self._fh is not None:
            try:
                if os.name == "nt":
                    import msvcrt
                    self._fh.seek(0)
                    msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except (OSError, IOError):
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


# --------------------------------------------------------------------------
# Atomic no-replace move
# --------------------------------------------------------------------------

def _pin_posix_parent(stack, path):
    parts = os.path.abspath(path).split(os.sep)[1:]
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(os.sep, flags)
    stack.callback(os.close, parent)
    for part in parts[:-1]:
        parent = os.open(part, flags, dir_fd=parent)
        stack.callback(os.close, parent)
    return parent, parts[-1]


def _move_no_replace(src: str, dst: str, size: int, digest: str, before_move=None) -> None:
    """Verify the movable bytes and use a native no-replace operation."""
    if os.name == "nt":
        from . import winfiles
        with winfiles.open_plain(src, destination=dst) as f:
            if _hash_read(f, size) != digest:
                raise OSError("File contents changed.")
            if before_move:
                before_move()
            winfiles.rename_open_file(f, dst)
        return
    import ctypes
    # Linux: use a single no-replace rename relative to pinned directories.
    # Unsupported Unix implementations fail closed instead of link+unlink.
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise OSError("This filesystem does not offer a supported no-replace move.")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                       ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    with ExitStack() as stack:
        sp, sn = _pin_posix_parent(stack, src)
        dp, dn = _pin_posix_parent(stack, dst)
        fd = os.open(sn, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=sp)
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or _hash_read(f, size) != digest:
                raise OSError("File contents changed.")
            if before_move:
                before_move()
            now = os.stat(sn, dir_fd=sp, follow_symlinks=False)
            if (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns, now.st_ctime_ns) != (
                    st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns):
                raise OSError("File changed during verification.")
            if rename(sp, os.fsencode(sn), dp, os.fsencode(dn), 1) != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err))
        os.fsync(dp)
        os.fsync(sp)


# --------------------------------------------------------------------------
# Journal (v3)
# --------------------------------------------------------------------------

def _read_manifest(manifest: str):
    """Read a journal. Returns a dict with:
      header_ok, root, secret, records (id -> record, in file order),
      resolutions (id -> latest resolution), foreign, damaged, lines.
    Anything malformed makes damaged=True (torn final line, junk, over the
    line or size caps, bad header line); individually invalid records count
    as foreign. No exception escapes: an unreadable file is damaged.
    """
    out = {"header_ok": False, "root": None, "secret": None,
           "records": {}, "resolutions": {}, "intents": {}, "foreign": 0,
           "damaged": False, "lines": 0}
    try:
        f = open(manifest, "rb")
    except OSError:
        out["damaged"] = True
        return out
    with f:
        for i in range(MAX_MANIFEST_LINES + 1):
            raw = f.readline(MAX_MANIFEST_LINE + 1)
            if not raw:
                break
            out["lines"] = i + 1
            if i >= MAX_MANIFEST_LINES:
                out["damaged"] = True
                break
            if len(raw) > MAX_MANIFEST_LINE or not raw.endswith(b"\n"):
                out["damaged"] = True
                break
            try:
                line = raw.decode("utf-8").strip()
            except UnicodeDecodeError:
                out["damaged"] = True
                continue
            if not line:
                out["damaged"] = True
                continue
            try:
                rec = json.loads(line)
            except Exception:
                # A torn final line from an interrupted append, or junk.
                out["damaged"] = True
                continue
            try:
                if i == 0:
                    if (isinstance(rec, dict)
                            and rec.get("manifest") == MANIFEST_HEADER
                            and isinstance(rec.get("root"), str)
                            and isinstance(rec.get("secret"), str)):
                        out["header_ok"] = True
                        out["root"] = rec["root"]
                        out["secret"] = rec["secret"]
                    else:
                        out["damaged"] = True
                    continue
                if not isinstance(rec, dict):
                    out["foreign"] += 1
                    continue
                if isinstance(rec.get("restore_intent"), str):
                    rid = rec["restore_intent"]
                    dest = _safe_record_name(rec.get("restored_to"))
                    if rid in out["records"] and rid not in out["resolutions"] and dest is not None:
                        out["intents"][rid] = dest
                    else:
                        out["foreign"] += 1
                    continue
                if isinstance(rec.get("resolved"), str):
                    rid = rec["resolved"]
                    state = rec.get("state")
                    if (rid in out["records"] and rid not in out["resolutions"]
                            and _safe_record_name(rec.get("restored_to")) is not None
                            and state in ("restored", "restored_renamed", "not_moved")):
                        out["resolutions"][rid] = {
                            "state": state,
                            "restored_to": rec.get("restored_to"),
                        }
                    else:
                        out["foreign"] += 1
                    continue
                rid = rec.get("id")
                payload = rec.get("payload")
                original = _safe_record_name(rec.get("original"))
                fh = rec.get("hash")
                size = rec.get("size")
                algo = rec.get("algo", HASH_ALGO)
                if (not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid)
                        or payload != PAYLOAD_DIR + "/" + rid
                        or original is None
                        or not isinstance(fh, str) or not re.fullmatch(r"[0-9a-f]{64}", fh)
                        or type(size) is not int or size < 0
                        or algo != HASH_ALGO):
                    out["foreign"] += 1
                    continue
                if rid in out["records"]:
                    out["foreign"] += 1  # ids are never reused
                    continue
                out["records"][rid] = {
                    "payload": payload, "original": original,
                    "hash": fh, "size": size,
                }
            except Exception:
                out["foreign"] += 1
    return out


def _holding_location(holding):
    raw = str(holding).strip()
    if raw.startswith(("//", "\\\\")):
        raise UnsafePathError("Network and device paths are not supported.")
    holding = os.path.abspath(os.path.expanduser(raw))
    return holding, check_root(os.path.dirname(holding))


def _journal_state(holding: str):
    """Full journal + ownership agreement for a holding folder.

    Raises UnsafePathError unless: the folder is really named HOLDING_NAME
    in its on-disk spelling, sits somewhere allowed, its journal has a
    valid header, and the registry, the journal header and the actual
    parent folder all agree on the scan root and the secret. A damaged
    journal body (torn line, junk, over the caps) refuses mutations.
    Returns (manifest_path, journal_dict, root).
    """
    holding, root = _holding_location(holding)
    if _has_link_ancestor(holding) or _is_link(holding):
        raise UnsafePathError("That folder is, or sits under, a link.")
    if _real_basename(holding) != HOLDING_NAME:
        raise UnsafePathError(
            "Undo only works inside a folder named exactly '%s'." % HOLDING_NAME)
    manifest = os.path.join(holding, MANIFEST_NAME)
    if _is_link(manifest) or _has_link_ancestor(manifest, stop=holding) \
            or not os.path.isfile(manifest):
        raise UnsafePathError("No Duplicate Sweep record found in that folder.")
    j = _read_manifest(manifest)
    if not j["header_ok"]:
        raise UnsafePathError("The Duplicate Sweep record is not ours.")
    entry = _registry_entry(holding)
    if entry is None:
        raise UnsafePathError(
            "This holding folder is not registered on this PC, so Duplicate "
            "Sweep cannot be sure it made it. It will not touch it.")
    if _norm(entry.get("root", "")) != _norm(root) \
            or _norm(j["root"]) != _norm(root):
        raise UnsafePathError(
            "This record belongs to a different folder. "
            "Move the holding folder back next to where it was made.")
    if not entry.get("secret") or entry["secret"] != j["secret"]:
        raise UnsafePathError(
            "The recovery record does not match this PC's registry. "
            "Duplicate Sweep will not touch it.")
    if j["damaged"] or j["foreign"]:
        raise UnsafePathError(
            "The recovery record has damaged or invalid entries. No files were moved. "
            "Keep the holding folder for recovery.")
    return manifest, j, root


def local_holding_path(root: str):
    """A plain exact-name folder beneath this selected local root, if present.

    This check permits showing the path, not treating its contents as ours.
    """
    try:
        root = check_root(root)
        holding = holding_path_for(root)
        if (os.path.isdir(holding) and not _is_link(holding) and
                not _has_link_ancestor(holding) and _real_basename(holding) == HOLDING_NAME):
            return holding
    except (UnsafePathError, OSError):
        pass
    return None


def discover_holding(root: str):
    """Return (path, manual_only) for nonempty or unresolved holding."""
    holding = local_holding_path(root)
    if holding is None:
        return None, False
    try:
        _, journal, _ = _journal_state(holding)
        if len(journal["records"]) > len(journal["resolutions"]):
            return holding, False
        payloads = os.path.join(holding, PAYLOAD_DIR)
        if _is_link(payloads) or os.path.lexists(payloads) and (
                not os.path.isdir(payloads) or os.listdir(payloads)):
            return holding, True
        return None, False
    except (UnsafePathError, OSError):
        try:
            if not os.listdir(holding):
                return None, False  # empty bootstrap can be retried
        except OSError:
            pass
        return holding, True


def _checkpoint_journal(manifest, j, holding, *, retry=False):
    """Compact known state atomically while the scan root lock is held.

    An unresolved intent may be superseded only while its verified payload
    is still in holding. A missing payload can be reconciled only against
    the last durable intent, so that intent must survive compaction.
    """
    if j["damaged"] or j["foreign"]:
        return j
    payloads = os.path.join(holding, PAYLOAD_DIR)
    if _has_link_ancestor(payloads) or _is_link(payloads):
        raise UnsafePathError("The holding payload path is unsafe.")
    remaining = dict(j["records"])
    intents = dict(j["intents"])
    for rid, rec in j["records"].items():
        payload = os.path.join(payloads, rid)
        present = os.path.lexists(payload)
        if rid in j["resolutions"] and not present:
            remaining.pop(rid)
            intents.pop(rid, None)
        elif retry and rid in intents and rid not in j["resolutions"] and present:
            try:
                if (not _is_link(payload) and os.path.isfile(payload) and
                        os.path.getsize(payload) == rec["size"] and
                        _content_id(payload, rec["size"]) == rec["hash"]):
                    intents.pop(rid)
            except OSError:
                pass
    if remaining == j["records"] and intents == j["intents"]:
        return j
    tmp = manifest + "." + uuid.uuid4().hex + ".tmp"
    try:
        with open(tmp, "xb") as f:
            def write(rec):
                line = (json.dumps(rec) + "\n").encode("utf-8")
                if len(line) > MAX_MANIFEST_LINE:
                    raise UnsafePathError("Recovery checkpoint would be too large.")
                f.write(line)
            write({"manifest": MANIFEST_HEADER, "root": j["root"], "secret": j["secret"]})
            for rid, rec in remaining.items():
                write(dict(rec, id=rid, algo=HASH_ALGO))
                if rid in intents:
                    write({"restore_intent": rid, "restored_to": intents[rid]})
                if rid in j["resolutions"]:
                    write(dict(j["resolutions"][rid], resolved=rid))
            f.flush()
            os.fsync(f.fileno())
        _replace_metadata(tmp, manifest)
    finally:
        if os.path.lexists(tmp):
            os.unlink(tmp)
    return _read_manifest(manifest)


class _Journal:
    """Append-only record writer. A move record is flushed to disk BEFORE
    the move it describes; a resolution record after each restore. The
    writer refuses to append to a damaged or full journal and validates
    every serialized record against the reader's own bounds first."""

    def __init__(self, manifest_path: str, root: str, secret: str):
        self.path = manifest_path
        self.root = root
        self.secret = secret
        self._fh = open(manifest_path, "a", encoding="utf-8", newline="\n")
        self._lock = threading.Lock()
        self._lines = 0
        self._reserved = 0
        self._broken = False
        try:
            if os.fstat(self._fh.fileno()).st_size == 0:
                self._write({"manifest": MANIFEST_HEADER,
                             "root": os.path.abspath(root),
                             "secret": secret})
                _sync_directory(os.path.dirname(manifest_path))
                _sync_directory(root)
        except BaseException:
            self._fh.close()
            raise

    def _write(self, obj):
        line = json.dumps(obj) + "\n"
        if len(line.encode("utf-8")) > MAX_MANIFEST_LINE:
            raise UnsafePathError("A journal record would be too large to "
                                  "read back safely; not moving that file.")
        if self._lines >= MAX_MANIFEST_LINES:
            raise UnsafePathError("The recovery record is full. "
                                  "Put everything back, then sweep again.")
        if self._broken:
            raise UnsafePathError("The recovery record could not be saved.")
        try:
            self._fh.write(line)
            self._fh.flush()
            os.fsync(self._fh.fileno())
        except OSError:
            self._broken = True
            raise
        self._lines += 1

    def record_move(self, original: str, fh: str, size: int) -> str:
        """Register a move BEFORE it happens. Returns the record id, which
        is also the payload's unique name."""
        rid = uuid.uuid4().hex
        rec = {"id": rid, "payload": PAYLOAD_DIR + "/" + rid,
               "original": original, "hash": fh, "size": size,
               "algo": HASH_ALGO}
        # Validate against the reader's own policy before moving anything.
        if _safe_record_name(original) is None:
            raise UnsafePathError("That file's name cannot be recorded "
                                  "safely; not moving it: " + original)
        with self._lock:
            # Leave room to record both the restore intent and its outcome.
            if self._lines + 2 * self._reserved + 3 > MAX_MANIFEST_LINES:
                raise UnsafePathError("The recovery record has no space for another safely reversible move.")
            self._write(rec)
            self._reserved += 1
        return rid

    def record_restore_intent(self, rid: str, restored_to: str) -> None:
        if _safe_record_name(restored_to) is None:
            raise UnsafePathError("Cannot safely record the restore path.")
        with self._lock:
            if self._lines + 2 > MAX_MANIFEST_LINES:
                raise UnsafePathError("No space to record the restore safely.")
            self._write({"restore_intent": rid, "restored_to": restored_to})

    def record_resolution(self, rid: str, state: str, restored_to) -> None:
        with self._lock:
            self._write({"resolved": rid, "state": state,
                         "restored_to": restored_to})

    def close(self):
        with self._lock:
            try:
                self._fh.close()
            except OSError:
                pass


# --------------------------------------------------------------------------
# Sweep
# --------------------------------------------------------------------------

def sweep(groups, root: str, rule: str = "shortest", progress=None) -> dict:
    """Move every extra copy into the holding folder.

    For each group, every member (winner included) is re-verified BEFORE
    anything in the group moves; a group whose contents changed or vanished
    since the scan is left fully in place. Each loser's path and content
    are checked again right before its move. The journal record is flushed
    to disk BEFORE the move. Moves never replace an existing file. Payload
    names are unique per record, so a later sweep never collides with an
    earlier one. Returns counts; groups_skipped_* count GROUPS.
    """
    root = check_root(root)
    holding = holding_path_for(root)
    manifest = os.path.join(holding, MANIFEST_NAME)

    moved = groups_skipped_changed = groups_skipped_winner = failed = 0
    moved_bytes = 0
    failures = []
    lock = threading.Lock()

    # The lock is held across validation, journal setup and every move, so
    # no second process can interleave a half-seen holding folder.
    with RootLock(root):
        # Validate/create the holding folder and its journal INSIDE the lock.
        lines = 0
        reserved = 0
        if _is_link(holding) or (os.path.exists(holding) and not os.path.isdir(holding)):
            raise UnsafePathError("The holding folder path is a link or a file.")
        if os.path.isdir(holding):
            if _has_link_ancestor(holding, stop=root):
                raise UnsafePathError("The holding folder sits under a link.")
            if _real_basename(holding) != HOLDING_NAME:
                raise UnsafePathError(
                    "A folder that only differs from '%s' by letter case "
                    "exists; rename it first." % HOLDING_NAME)
            if os.path.exists(manifest):
                # Existing journal: full agreement required before appending.
                _, j, _ = _journal_state(holding)
                if j["resolutions"]:
                    j = _checkpoint_journal(manifest, j, holding)
                lines = j["lines"]
                reserved = len(j["records"]) - len(j["resolutions"])
                if j["damaged"] or j["lines"] >= MAX_MANIFEST_LINES:
                    raise UnsafePathError(
                        "The recovery record is damaged or full. Put "
                        "recorded files back first; keep the holding folder for recovery.")
                entry = _registry_entry(holding)
                secret = entry["secret"]
            else:
                if os.listdir(holding):
                    raise UnsafePathError(
                        "A folder named '%s' already exists and was not made "
                        "by Duplicate Sweep. Rename it, then sweep again."
                        % HOLDING_NAME)
                secret = uuid.uuid4().hex
        else:
            secret = uuid.uuid4().hex

        payload_root = os.path.join(holding, PAYLOAD_DIR)
        if _is_link(payload_root) or _has_link_ancestor(payload_root):
            raise UnsafePathError("The holding payload path goes through a link.")
        os.makedirs(holding, exist_ok=True)
        if not lines:
            registry_dir = os.path.dirname(os.path.abspath(_registry_path()))
            os.makedirs(registry_dir, exist_ok=True)
            with RootLock(registry_dir, name="journals.lock"):
                holdings = _registry_load()
                holdings[_norm(holding)] = {"root": _norm(root), "secret": secret}
                _registry_save(holdings)
        journal = _Journal(manifest, root, secret)
        try:
            os.makedirs(payload_root, exist_ok=True)
            _sync_directory(holding)
        except BaseException:
            journal.close()
            raise
        if lines:
            journal._lines = lines
        journal._reserved = reserved

        try:
            def move_one(path, rel, size, fh):
                """Journal-then-move one verified loser. Returns status."""
                try:
                    # Re-verify right before the move: the file can have
                    # changed in the moments since its group was checked.
                    if _is_link(path) or not os.path.isfile(path):
                        return ("failed", path)
                    if _has_link_ancestor(path, stop=root):
                        return ("failed", path)
                    rid = journal.record_move(rel, fh, size)
                    dest = os.path.join(payload_root, rid)
                    if _has_link_ancestor(dest) or _has_link_ancestor(path):
                        return ("failed", path)
                    _move_no_replace(path, dest, size, fh)
                    return ("moved", path)
                except (OSError, UnsafePathError):
                    return ("failed", path)

            def sweep_group(g):
                """Verify a whole group, then move its extra copies.

                Anything that changed or vanished since the scan leaves the
                WHOLE group in place: partial sweeps of a changed set are
                how copies get lost, so we never do them.
                """
                res = {"moved": 0, "moved_bytes": 0, "changed": 0,
                       "winner": 0, "failed": 0, "failures": []}
                try:
                    winner = pick_winner(g["files"], rule)
                except OSError:
                    res["winner"] = 1
                    return res
                # Verify the surviving winner's content BEFORE any move:
                # if it changed or is gone, keep the whole group in place.
                try:
                    if (_has_link_ancestor(winner) or _is_link(winner)
                            or not os.path.isfile(winner)
                            or os.path.getsize(winner) != g["size"]
                            or _content_id(winner, g["size"]) != g["hash"]):
                        res["winner"] = 1
                        return res
                except OSError:
                    res["winner"] = 1
                    return res
                losers = []
                for p in g["files"]:
                    if p == winner:
                        continue
                    try:
                        rel = _safe_rel(root, p)
                    except UnsafePathError:
                        res["failed"] += 1
                        res["failures"].append(os.path.basename(p))
                        return res
                    # Ancestry before content: never hash through a link.
                    # Verify every member before moving any of them.
                    try:
                        if (_has_link_ancestor(p) or _is_link(p)
                                or not os.path.isfile(p)
                                or os.path.getsize(p) != g["size"]
                                or _content_id(p, g["size"]) != g["hash"]):
                            res["changed"] = 1
                            return res
                    except OSError:
                        res["changed"] = 1
                        return res
                    losers.append((p, rel))
                for p, rel in losers:
                    status, path = move_one(p, rel, g["size"], g["hash"])
                    if status == "moved":
                        res["moved"] += 1
                        res["moved_bytes"] += g["size"]
                    elif status == "changed":
                        # Changed after verification but before its move:
                        # the file stayed put, and every earlier move from
                        # this group is journaled and undoable.
                        res["changed"] = 1
                    else:
                        res["failed"] += 1
                        res["failures"].append(os.path.basename(path))
                return res

            done = 0
            total = len(groups)
            with ThreadPoolExecutor(max_workers=WORKERS) as pool:
                for res in pool.map(sweep_group, groups):
                    done += 1
                    with lock:
                        moved += res["moved"]
                        moved_bytes += res["moved_bytes"]
                        groups_skipped_changed += res["changed"]
                        groups_skipped_winner += res["winner"]
                        failed += res["failed"]
                        failures.extend(res["failures"])
                    if progress:
                        progress("sweep", done, total)
        finally:
            journal.close()

    return {
        "moved": moved,
        "moved_bytes": moved_bytes,
        "groups_skipped_changed": groups_skipped_changed,
        "groups_skipped_winner": groups_skipped_winner,
        "failed": failed,
        "failed_names": failures,
        "holding": holding,
    }


# --------------------------------------------------------------------------
# Undo
# --------------------------------------------------------------------------

def undo(holding: str, progress=None) -> dict:
    """Move swept files back to their original spots.

    Requires full journal + registry agreement (see _journal_state). Only
    pending records (no resolution yet) are processed; every outcome is
    appended to the journal as a resolution, so a retry after a restart
    picks up exactly where the last run stopped. Every held file's size
    and content hash is re-verified before it moves; restores never
    overwrite and never follow links; anything unresolved (failed,
    missing, foreign, damaged, unrecorded payload) keeps the all-clear
    (complete) false so recovery stays available.
    """
    holding, root = _holding_location(holding)
    payload_root = os.path.join(holding, PAYLOAD_DIR)

    restored = restored_renamed = missing = kept_foreign = failed = 0
    not_moved = 0
    failures = []

    with RootLock(root):
        # Re-read the journal INSIDE the lock: decisions come from a
        # snapshot no other process can be appending to right now.
        manifest, j, root = _journal_state(holding)
        if j["intents"] or j["resolutions"]:
            j = _checkpoint_journal(manifest, j, holding, retry=True)
        journal = _Journal(manifest, root, j["secret"])
        journal._lines = j["lines"]
        pending = [(rid, rec) for rid, rec in j["records"].items()
                   if rid not in j["resolutions"]]
        total = len(pending)
        done = 0
        try:
            for rid, rec in pending:
                src = os.path.join(payload_root, rid)
                dest = os.path.join(root, rec["original"])
                state = None
                restored_to = None
                try:
                    # Full ancestry on BOTH sides before any move.
                    if _has_link_ancestor(src) or _is_link(payload_root):
                        failed += 1
                        failures.append(rec["original"] + " (held copy unsafe)")
                        done += 1
                        continue
                    if not os.path.lexists(src):
                        # The journal is written before the move, so an
                        # interrupted sweep can leave a record for a file
                        # that never moved. If the original is still there
                        # with the recorded content, there is nothing to do.
                        intended = j["intents"].get(rid)
                        candidate = os.path.join(root, intended) if intended else dest
                        if (not _has_link_ancestor(candidate) and not _is_link(candidate)
                                and os.path.isfile(candidate)
                                and os.path.getsize(candidate) == rec["size"]
                                and _content_id(candidate, rec["size"]) == rec["hash"]):
                            if intended:
                                state = "restored_renamed" if intended != rec["original"] else "restored"
                            else:
                                state = "not_moved"
                            journal.record_resolution(rid, state, intended or rec["original"])
                            if state == "restored_renamed":
                                restored_renamed += 1
                            elif state == "restored":
                                restored += 1
                            else:
                                not_moved += 1
                            done += 1
                            continue
                        missing += 1
                        done += 1
                        continue
                    if _is_link(src) or not os.path.isfile(src):
                        kept_foreign += 1
                        done += 1
                        continue
                    if os.path.getsize(src) != rec["size"]:
                        kept_foreign += 1
                        done += 1
                        continue
                    if _content_id(src, rec["size"]) != rec["hash"]:
                        kept_foreign += 1
                        done += 1
                        continue
                    dest_parent = os.path.dirname(dest)
                    if _has_link_ancestor(dest_parent) or _is_link(dest_parent):
                        failed += 1
                        failures.append(rec["original"] + " (destination unsafe)")
                        done += 1
                        continue
                    if os.path.exists(dest) or _is_link(dest):
                        # Something (a newer file, or an earlier restore)
                        # already has the original name. Never overwrite:
                        # bring ours back with a suffix, and say so.
                        dest = _unique_dest(dest)
                        state = "restored_renamed"
                    else:
                        state = "restored"
                    if dest_parent:
                        os.makedirs(dest_parent, exist_ok=True)
                    restored_to = _safe_rel(root, dest)
                    if j["intents"].get(rid) == restored_to:
                        intent = None
                    else:
                        intent = lambda: journal.record_restore_intent(rid, restored_to)
                    _move_no_replace(src, dest, rec["size"], rec["hash"], intent)
                    journal.record_resolution(rid, state, restored_to)
                    if state == "restored":
                        restored += 1
                    else:
                        restored_renamed += 1
                except (OSError, UnsafePathError) as e:
                    failed += 1
                    failures.append(rec["original"] + " (" + str(e) + ")")
                done += 1
                if progress:
                    progress("undo", done, total)
        finally:
            journal.close()

        # Inspect holding before releasing the same root lock used for moves.
        kept_unrecorded = kept_unrecorded_payloads = 0
        try:
            with os.scandir(holding) as entries:
                kept_unrecorded = sum(e.name not in (PAYLOAD_DIR, MANIFEST_NAME) for e in entries)
            if _is_link(payload_root) or (_has_link_ancestor(payload_root)):
                kept_unrecorded_payloads += 1
            elif os.path.lexists(payload_root):
                with os.scandir(payload_root) as entries:
                    for e in entries:
                        if e.name not in j["records"] or e.name in j["resolutions"]:
                            kept_unrecorded_payloads += 1
        except OSError:
            kept_unrecorded_payloads += 1  # not safe to report an all-clear

    complete = (failed == 0 and kept_foreign == 0 and missing == 0
                and kept_unrecorded_payloads == 0)
    pending_after = total - (restored + restored_renamed + not_moved)
    return {
        "restored": restored,
        "restored_renamed": restored_renamed,
        "missing": missing,
        "not_moved": not_moved,
        "kept_unrecorded": kept_unrecorded,
        "kept_unrecorded_payloads": kept_unrecorded_payloads,
        "kept_foreign": kept_foreign,
        "failed": failed,
        "failed_names": failures,
        "complete": complete,
        "pending_after": pending_after,
    }


# --------------------------------------------------------------------------
# Misc
# --------------------------------------------------------------------------

def human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return "%d B" % n
            return "%.1f %s" % (size, unit)
        size /= 1024
    return "%.1f TB" % size
