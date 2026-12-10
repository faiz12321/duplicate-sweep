"""Duplicate Sweep core: find exact duplicate files and move them to a safe
holding folder, with a verified undo. Duplicate Sweep itself never deletes.

Design rules (the product's safety contract):
- A file is a duplicate only when its full content hash matches another file.
- Exactly one copy per content group is kept in place (the "winner"), and the
  winner's content is re-verified right before anything in its group moves.
- Sweeping MOVES the other copies into a holding folder; it never deletes.
  Every move is written to the journal (and flushed to disk) BEFORE it
  happens, and moves never replace an existing file.
- Undo reads the journal, re-checks every file's size and content hash
  before moving it back, and never overwrites an existing file.
- Links, junctions and reparse points are refused everywhere: as the leaf
  AND as any ancestor of a path the app touches.
- Network locations (UNC paths, mapped network drives, network mounts) and
  risky roots (any whole drive, Windows and program folders) are refused.

Journal format (v2): one JSON object per line. First line is the header
{"manifest": ..., "root": <absolute scan root>}. Each swept file is a record
{"id", "name", "original", "hash", "size", "algo"} written before its move.
Reading tolerates a torn final line (an interrupted append) and skips any
record that fails validation instead of aborting.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

HOLDING_NAME = "Duplicate Sweep Holding"
MANIFEST_NAME = "_duplicate_sweep_manifest.jsonl"
MANIFEST_HEADER = "duplicate-sweep-manifest-v2"
HASH_ALGO = "blake2b-256"
LOCK_NAME = ".duplicate-sweep.lock"
CHUNK = 1024 * 1024          # 1 MB read chunks for full hashing
QUICK_BYTES = 64 * 1024      # first/last bytes used for the quick pass
WORKERS = 4
MAX_MANIFEST_LINES = 200000  # safety bound on journal reads

# Directory names we never descend into (case-insensitive).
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

def _is_link(path: str) -> bool:
    if os.path.islink(path):
        return True
    if os.name == "nt" and hasattr(os.path, "isjunction"):
        try:
            if os.path.isjunction(path):
                return True
        except OSError:
            return True
    return False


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


def _win_drive_type(root: str) -> int | None:
    """GetDriveTypeW for the root's drive on Windows; None elsewhere/error."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        drive = os.path.splitdrive(os.path.abspath(root))[0] + "\\"
        return ctypes.windll.kernel32.GetDriveTypeW(drive)  # type: ignore[attr-defined]
    except Exception:
        return None


def _posix_mount_fs(root: str) -> str | None:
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
                if root == mp or root.startswith(mp + os.sep):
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


def check_root(root: str) -> str:
    """Validate a scan root. Returns the normalized absolute path.

    Refuses: links or linked ancestors, UNC/extended/device paths, network
    drives and mounts, any whole drive root, and anything inside the Windows
    or program folders.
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
    if _is_link(root):
        raise UnsafePathError("That folder is a link. Pick the real folder.")
    if _has_link_ancestor(root):
        raise UnsafePathError(
            "A folder above that one is a link. Pick the real folder.")
    if not os.path.isdir(root):
        raise UnsafePathError("That folder does not exist: " + root)

    norm = os.path.normcase(os.path.normpath(os.path.realpath(root)))
    if re.match(r"^[a-z]:\\?$", norm) or norm == os.path.normcase(os.sep):
        raise UnsafePathError(
            "Scanning a whole drive is not allowed. "
            "Pick a folder inside it, like Documents or Pictures."
        )
    for prot in _protected_prefixes():
        if norm == prot or norm.startswith(prot + os.sep):
            raise UnsafePathError(
                "Folders inside Windows or program folders are off limits. "
                "Pick one of your own folders.")

    if os.name == "nt":
        dt = _win_drive_type(root)
        # DRIVE_REMOVABLE=2, DRIVE_FIXED=3, DRIVE_RAMDISK=6 are local.
        if dt is not None and dt not in (2, 3, 6):
            raise UnsafePathError(
                "That drive is not a local disk. Pick a folder on this PC.")
    else:
        fs = _posix_mount_fs(root)
        if fs and fs.lower() in _NET_FS_TYPES:
            raise UnsafePathError(
                "That folder is on a network drive. Pick a folder on this PC.")
    return root


def check_holding_location(holding: str) -> None:
    """Apply the same protected-location screen to a holding folder path."""
    if _is_link(holding) or _has_link_ancestor(holding):
        raise UnsafePathError("That folder is, or sits under, a link.")
    norm = os.path.normcase(os.path.normpath(os.path.realpath(holding)))
    for prot in _protected_prefixes():
        if norm == prot or norm.startswith(prot + os.sep):
            raise UnsafePathError("Folders inside Windows or program folders "
                                  "are off limits.")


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
    and the holding folder, and skips Windows cloud placeholders (opening
    them would trigger a download). Folders/files that cannot be read are
    counted in stats['unreadable'] when stats is given.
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
                    if _is_link(entry.path):
                        continue
                    if _is_cloud_placeholder(entry.path):
                        if stats is not None:
                            stats["offline"] = stats.get("offline", 0) + 1
                        continue
                    yield entry.path, entry.stat(follow_symlinks=False).st_size
            except OSError:
                if stats is not None:
                    stats["unreadable"] = stats.get("unreadable", 0) + 1
                continue


def _quick_hash(path: str, size: int) -> str:
    """Hash of the first and last QUICK_BYTES plus the size."""
    h = hashlib.blake2b(digest_size=32)
    h.update(str(size).encode())
    with open(path, "rb") as f:
        if size <= QUICK_BYTES:
            h.update(f.read())
        else:
            h.update(f.read(QUICK_BYTES))
            f.seek(-QUICK_BYTES, os.SEEK_END)
            h.update(f.read(QUICK_BYTES))
    return h.hexdigest()


def _content_id(path: str, size: int) -> str:
    """Full-content identity: blake2b-256 of the size and every byte.

    For files of QUICK_BYTES or less this equals _quick_hash, which is why
    the scan can skip its third pass for small files. Used everywhere a
    file's content is verified (sweep, undo, copy check).
    """
    h = hashlib.blake2b(digest_size=32)
    h.update(str(size).encode())
    buf = bytearray(CHUNK)
    view = memoryview(buf)
    with open(path, "rb") as f:
        while True:
            n = f.readinto(buf)
            if not n:
                break
            h.update(view[:n])
    return h.hexdigest()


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
            "zero_byte": self.zero_byte,
        }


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
    stats = {"unreadable": 0, "offline": 0}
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
        seen_ids = {}
        for p in paths:
            ident = _file_identity(p)
            key = ident if ident is not None else ("path", p)
            seen_ids.setdefault(key, p)
        unique_paths = sorted(seen_ids.values())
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
        key=lambda p: (
            len(os.path.normpath(p).split(os.sep)),
            len(p),
            os.path.getmtime(p),
            p,
        ),
    )


# --------------------------------------------------------------------------
# Name and record safety
# --------------------------------------------------------------------------

def _safe_rel(root: str, path: str) -> str:
    """Relative path of path under root, refusing escapes component-wise."""
    rel = os.path.relpath(path, root)
    if os.path.isabs(rel):
        raise UnsafePathError("File escaped the scan folder: " + path)
    parts = rel.split(os.sep)
    if any(part == ".." for part in re.split(r"[/\\]", rel)):
        raise UnsafePathError("File escaped the scan folder: " + path)
    return rel


def _safe_record_name(name) -> str | None:
    """Validate a journal name/original field. Returns it normalized, or None.

    Component-wise: refuses absolute paths, drive letters, ".." components,
    ADS syntax (a colon anywhere), Windows device names, and components with
    a trailing space or dot. Ordinary names like "..notes" are fine.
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
    if not os.path.exists(dest) and not _is_link(dest):
        return dest
    base, ext = os.path.splitext(dest)
    n = 2
    while True:
        cand = "%s (%d)%s" % (base, n, ext)
        if not os.path.exists(cand) and not _is_link(cand):
            return cand
        n += 1


def holding_path_for(root: str) -> str:
    return os.path.join(root, HOLDING_NAME)


# --------------------------------------------------------------------------
# Cross-process lock (advisory, per scan root)
# --------------------------------------------------------------------------

class RootLock:
    """Best-effort advisory lock so two Duplicate Sweep processes do not
    sweep or undo the same folder at once."""

    def __init__(self, root: str):
        self.path = os.path.join(root, LOCK_NAME)
        self._fh = None

    def acquire(self):
        try:
            self._fh = open(self.path, "a+b")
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

def _move_no_replace(src: str, dst: str) -> None:
    """Move src to dst atomically, never replacing an existing dst.

    POSIX: hard-link then unlink the source (os.link fails if dst exists).
    Windows: os.rename already refuses to replace an existing file.
    Raises OSError (FileExistsError if dst appeared, EXDEV across volumes)
    and leaves src in place on failure.
    """
    if os.name == "nt":
        os.rename(src, dst)  # Windows rename fails if dst exists
    else:
        os.link(src, dst)
        os.unlink(src)


# --------------------------------------------------------------------------
# Journal
# --------------------------------------------------------------------------

def _manifest_is_ours(manifest: str) -> bool:
    try:
        if _is_link(manifest):
            return False
        with open(manifest, "r", encoding="utf-8") as f:
            first = f.readline(4096)
        return json.loads(first).get("manifest") == MANIFEST_HEADER
    except (OSError, json.JSONDecodeError, AttributeError):
        return False


class _Journal:
    """Append-only record writer: each record is flushed to disk BEFORE the
    move it describes, so an interrupted sweep never strands an unrecorded
    file in the holding folder."""

    def __init__(self, manifest_path: str, root: str):
        self.path = manifest_path
        self.root = root
        self._fh = open(manifest_path, "a", encoding="utf-8")
        self._lock = threading.Lock()
        is_new = os.path.getsize(manifest_path) == 0
        if is_new:
            self._write({"manifest": MANIFEST_HEADER, "root": os.path.abspath(root)})

    def _write(self, obj):
        self._fh.write(json.dumps(obj) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def record(self, name: str, original: str, fh: str, size: int) -> str:
        rec_id = uuid.uuid4().hex
        with self._lock:
            self._write({
                "id": rec_id,
                "name": name,
                "original": original,
                "hash": fh,
                "size": size,
                "algo": HASH_ALGO,
            })
        return rec_id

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
    """Move every non-winner copy into the holding folder.

    For each group, the winner's content is re-verified right before any
    member moves; a group whose winner changed or vanished is skipped whole.
    Each loser is re-hashed and its path re-checked for links right before
    its move. The journal record is written and flushed to disk BEFORE the
    move. Moves never replace an existing file; a file that cannot be moved
    atomically stays in place and is counted. Returns counts.
    """
    root = check_root(root)
    holding = holding_path_for(root)
    manifest = os.path.join(holding, MANIFEST_NAME)

    if os.path.exists(holding) or _is_link(holding):
        if _is_link(holding) or not os.path.isdir(holding):
            raise UnsafePathError("The holding folder path is a link or a file.")
        if _has_link_ancestor(holding, stop=root):
            raise UnsafePathError("The holding folder sits under a link.")
        if os.path.exists(manifest) and not _manifest_is_ours(manifest):
            raise UnsafePathError(
                "A folder named '%s' already exists and was not made by "
                "Duplicate Sweep. Rename it, then sweep again." % HOLDING_NAME
            )
        if not os.path.exists(manifest) and os.listdir(holding):
            raise UnsafePathError(
                "A folder named '%s' already exists and was not made by "
                "Duplicate Sweep. Rename it, then sweep again." % HOLDING_NAME
            )
    os.makedirs(holding, exist_ok=True)

    moved = skipped_changed = skipped_winner = failed = 0
    moved_bytes = 0
    failures = []
    lock = threading.Lock()

    with RootLock(root):
        journal = _Journal(manifest, root)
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
                    if (os.path.getsize(path) != size
                            or _content_id(path, size) != fh):
                        return ("changed", path)
                    dest = _unique_dest(os.path.join(holding, rel))
                    dest_parent = os.path.dirname(dest)
                    if _is_link(dest_parent) or _has_link_ancestor(dest_parent, stop=root):
                        return ("failed", path)
                    os.makedirs(dest_parent, exist_ok=True)
                    rec_name = os.path.relpath(dest, holding)
                    # Journal FIRST: the record is on disk before the move.
                    journal.record(rec_name, rel, fh, size)
                    _move_no_replace(path, dest)
                    return ("moved", path)
                except OSError:
                    return ("failed", path)

            def sweep_group(g):
                """Verify a whole group, then move its extra copies.

                Anything that changed or vanished since the scan leaves the
                WHOLE group in place: partial sweeps of a changed set are
                how copies get lost, so we never do them.
                """
                res = {"moved": 0, "moved_bytes": 0, "skipped_changed": 0,
                       "skipped_winner": 0, "failed": 0, "failures": []}
                try:
                    winner = pick_winner(g["files"], rule)
                except OSError:
                    res["skipped_winner"] = len(g["files"]) - 1
                    return res
                # Verify the surviving winner's content BEFORE any move:
                # if it changed or is gone, keep the whole group in place.
                try:
                    if (_is_link(winner) or not os.path.isfile(winner)
                            or os.path.getsize(winner) != g["size"]
                            or _content_id(winner, g["size"]) != g["hash"]):
                        res["skipped_winner"] = len(g["files"]) - 1
                        return res
                except OSError:
                    res["skipped_winner"] = len(g["files"]) - 1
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
                    # Verify every member before moving any of them.
                    try:
                        if (_is_link(p) or not os.path.isfile(p)
                                or os.path.getsize(p) != g["size"]
                                or _content_id(p, g["size"]) != g["hash"]):
                            res["skipped_changed"] += 1
                            return res
                    except OSError:
                        res["skipped_changed"] += 1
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
                        res["skipped_changed"] += 1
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
                        skipped_changed += res["skipped_changed"]
                        skipped_winner += res["skipped_winner"]
                        failed += res["failed"]
                        failures.extend(res["failures"])
                    if progress:
                        progress("sweep", done, total)
        finally:
            journal.close()

    return {
        "moved": moved,
        "moved_bytes": moved_bytes,
        "skipped_changed": skipped_changed,
        "skipped_winner": skipped_winner,
        "failed": failed,
        "failed_names": failures,
        "holding": holding,
    }


# --------------------------------------------------------------------------
# Undo
# --------------------------------------------------------------------------

def _read_manifest(manifest: str):
    """Yield validated (name, original, hash, size) records.

    Streams the file (no unbounded read), tolerates a torn final line, and
    skips malformed records as foreign instead of aborting. Returns
    (records, foreign_count, header_ok, bound_root).
    """
    records = []
    foreign = 0
    header_ok = False
    bound_root = None
    seen = set()
    with open(manifest, "r", encoding="utf-8", errors="replace") as f:
        for i, line in enumerate(f):
            if i >= MAX_MANIFEST_LINES:
                foreign += 1
                break
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                # A torn final line from an interrupted append, or junk.
                foreign += 1
                continue
            try:
                if i == 0:
                    if (isinstance(rec, dict)
                            and rec.get("manifest") == MANIFEST_HEADER
                            and isinstance(rec.get("root"), str)):
                        header_ok = True
                        bound_root = rec["root"]
                    continue
                if not isinstance(rec, dict):
                    foreign += 1
                    continue
                name = _safe_record_name(rec.get("name"))
                original = _safe_record_name(rec.get("original"))
                fh = rec.get("hash")
                size = rec.get("size")
                algo = rec.get("algo", HASH_ALGO)
                rec_id = rec.get("id")
                if (name is None or original is None
                        or not isinstance(fh, str) or len(fh) != 64
                        or not isinstance(size, int) or size < 0
                        or algo != HASH_ALGO
                        or not isinstance(rec_id, str) or not rec_id):
                    foreign += 1
                    continue
                if name == MANIFEST_NAME:
                    foreign += 1
                    continue
                key = (name, original)
                if key in seen:
                    foreign += 1
                    continue
                seen.add(key)
                records.append((name, original, fh, size))
            except Exception:
                foreign += 1
    return records, foreign, header_ok, bound_root


def undo(holding: str, progress=None) -> dict:
    """Move swept files back to their original spots.

    Only works inside a folder really named HOLDING_NAME (exact spelling),
    only on journal records bound to the folder the holding folder sits in,
    only on files whose recorded size and content hash still match, and
    never overwrites an existing file or follows a link. "complete" in the
    result is False when anything recorded could not be restored, so the
    caller keeps recovery available instead of declaring an all-clear.
    """
    holding = os.path.abspath(os.path.expanduser(str(holding).strip()))
    if _is_link(holding):
        raise UnsafePathError("That folder is a link.")
    if os.path.basename(os.path.normpath(holding)) != HOLDING_NAME:
        raise UnsafePathError(
            "Undo only works inside a folder named exactly '%s'." % HOLDING_NAME
        )
    check_holding_location(holding)
    manifest = os.path.join(holding, MANIFEST_NAME)
    if _is_link(manifest) or not os.path.isfile(manifest):
        raise UnsafePathError("No Duplicate Sweep record found in that folder.")
    root = os.path.dirname(holding)

    records, foreign, header_ok, bound_root = _read_manifest(manifest)
    if not header_ok:
        raise UnsafePathError("The Duplicate Sweep record is not ours.")
    if os.path.normcase(os.path.normpath(bound_root)) != \
            os.path.normcase(os.path.normpath(root)):
        raise UnsafePathError(
            "This record belongs to a different folder. "
            "Move the holding folder back next to where it was made.")

    restored = restored_renamed = missing = kept_foreign = failed = 0
    not_moved = 0
    failures = []
    referenced = set()

    with RootLock(root):
        for name, original, fh, size in records:
            referenced.add(name)
            src = os.path.join(holding, name)
            dest = os.path.join(root, original)
            try:
                if not os.path.exists(src):
                    # The journal is written before the move, so an
                    # interrupted sweep can leave a record for a file that
                    # never moved. If the original is still there with the
                    # recorded content, there is nothing to restore.
                    try:
                        if (os.path.isfile(dest) and not _is_link(dest)
                                and os.path.getsize(dest) == size
                                and _content_id(dest, size) == fh):
                            not_moved += 1
                            continue
                    except OSError:
                        pass
                    missing += 1
                    continue
                if _is_link(src) or not os.path.isfile(src):
                    kept_foreign += 1
                    continue
                if os.path.getsize(src) != size:
                    kept_foreign += 1
                    continue
                if _content_id(src, size) != fh:
                    kept_foreign += 1
                    continue
                # Dest must stay inside root and link-free, leaf to anchor.
                dest_parent = os.path.dirname(dest)
                if _is_link(dest_parent) or _has_link_ancestor(dest_parent, stop=root):
                    failed += 1
                    failures.append(os.path.basename(src) + " (destination unsafe)")
                    continue
                renamed = False
                if os.path.exists(dest) or _is_link(dest):
                    # Something (a newer file, or an earlier restore) already
                    # has the original name. Never overwrite: bring ours back
                    # with a suffix.
                    dest = _unique_dest(dest)
                    renamed = True
                if dest_parent:
                    os.makedirs(dest_parent, exist_ok=True)
                _move_no_replace(src, dest)
                if renamed:
                    restored_renamed += 1
                else:
                    restored += 1
            except OSError as e:
                failed += 1
                failures.append(os.path.basename(src) + " (" + str(e) + ")")
            if progress:
                progress("undo", restored + restored_renamed, len(records))

    # Files in the holding folder that no record mentions were put there by
    # the user; they are left alone and reported.
    kept_unrecorded = 0
    for dirpath, dirnames, filenames in os.walk(holding):
        if _is_link(dirpath):
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if not _is_link(os.path.join(dirpath, d))]
        for fn in filenames:
            if fn == MANIFEST_NAME:
                continue
            rel = os.path.relpath(os.path.join(dirpath, fn), holding)
            if rel not in referenced:
                kept_unrecorded += 1

    # Clean up empty folders inside the holding dir (never the files).
    for dirpath, dirnames, filenames in os.walk(holding, topdown=False):
        if dirpath == holding:
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass

    complete = (failed == 0 and kept_foreign == 0 and missing == 0)
    return {
        "restored": restored,
        "restored_renamed": restored_renamed,
        "missing": missing,
        "not_moved": not_moved,
        "kept_unrecorded": kept_unrecorded,
        "kept_foreign": kept_foreign + foreign,
        "failed": failed,
        "failed_names": failures,
        "complete": complete,
    }


def human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            if unit == "B":
                return "%d B" % size
            return "%.1f %s" % (size, unit)
        size /= 1024
    return "%.1f TB" % size
