"""Duplicate Sweep core: find exact duplicate files and move them to a safe
holding folder, with a verified undo. Nothing is ever permanently deleted.

Design rules (the product's safety contract):
- A file is a duplicate only when its full content hash matches another file.
- Exactly one copy per content group is always kept in place (the "winner").
- Sweeping MOVES the other copies into a holding folder; it never deletes.
- Undo reads a manifest written by the sweep, re-checks every file's hash
  before moving it back, and never overwrites an existing file.
- Risky roots (system drive root, Windows folders) and links are refused.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import threading
from concurrent.futures import ThreadPoolExecutor

HOLDING_NAME = "Duplicate Sweep Holding"
MANIFEST_NAME = "_duplicate_sweep_manifest.jsonl"
MANIFEST_HEADER = "duplicate-sweep-manifest-v1"
CHUNK = 1024 * 1024          # 1 MB read chunks for full hashing
QUICK_BYTES = 64 * 1024      # first/last bytes used for the quick pass
WORKERS = 4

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


class UnsafePathError(Exception):
    """Raised when a scan or move target is somewhere we refuse to touch."""


def _is_link(path: str) -> bool:
    if os.path.islink(path):
        return True
    if os.name == "nt" and hasattr(os.path, "isjunction"):
        try:
            return os.path.isjunction(path)
        except OSError:
            return True
    return False


def _system_drive_root() -> str:
    if os.name == "nt":
        drive = os.environ.get("SystemDrive", "C:")
        return os.path.normcase(os.path.normpath(drive + os.sep))
    return os.path.normcase(os.path.normpath(os.sep))


def check_root(root: str) -> str:
    """Validate a scan root. Returns the normalized absolute path.

    Refuses: links, system-drive root, anything inside the Windows folder,
    and non-directories.
    """
    if not root or not str(root).strip():
        raise UnsafePathError("Choose a folder to scan.")
    root = os.path.abspath(os.path.expanduser(str(root).strip()))
    if _is_link(root):
        raise UnsafePathError("That folder is a link. Pick the real folder.")
    if not os.path.isdir(root):
        raise UnsafePathError("That folder does not exist: " + root)
    norm = os.path.normcase(os.path.normpath(root))
    if norm == _system_drive_root() or re.match(r"^[a-z]:\\\\?$", norm):
        raise UnsafePathError(
            "Scanning a whole drive is not allowed. "
            "Pick a folder inside it, like Documents or Pictures."
        )
    win = os.environ.get("SystemRoot", r"C:\Windows" if os.name == "nt" else "/nonexistent")
    win = os.path.normcase(os.path.normpath(win))
    if norm == win or norm.startswith(win + os.sep):
        raise UnsafePathError("Folders inside Windows are off limits.")
    for special in ("/etc", "/usr", "/bin", "/sbin", "/boot", "/proc", "/sys", "/dev"):
        if os.name != "nt" and (norm == special or norm.startswith(special + os.sep)):
            raise UnsafePathError("System folders are off limits: " + root)
    return root


def iter_files(root: str):
    """Yield (path, size) for every regular, non-link file under root.

    scandir-based (faster than os.walk + os.stat per file). Never follows
    directory links and skips system/cache folders and the holding folder.
    """
    root = os.path.abspath(root)
    stack = [root]
    while stack:
        dirpath = stack.pop()
        try:
            entries = list(os.scandir(dirpath))
        except OSError:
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
                    yield entry.path, entry.stat(follow_symlinks=False).st_size
            except OSError:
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
    """Full-content identity: blake2b of the size and every byte.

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


def _group_by(items, keyfunc):
    groups = {}
    for item in items:
        groups.setdefault(keyfunc(item), []).append(item)
    return groups


class ScanResult:
    def __init__(self):
        self.groups = []          # list of {"hash": str, "size": int, "files": [paths]}
        self.scanned = 0          # files walked
        self.unreadable = 0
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
            "zero_byte": self.zero_byte,
        }


def scan(root: str, progress=None, workers: int = WORKERS) -> ScanResult:
    """Find groups of exact duplicate files under root.

    Three passes keep big scans fast: group by size, then by a quick
    first/last-bytes hash, then by a full content hash. Only groups that
    survive every pass are duplicates.
    progress(stage, done, total) is called as work advances.
    """
    root = check_root(root)
    result = ScanResult()

    def report(stage, done, total):
        if progress:
            progress(stage, done, total)

    # Pass 1: walk and group by size.
    files = []
    for path, size in iter_files(root):
        result.scanned += 1
        if size == 0:
            result.zero_byte += 1
            continue
        files.append((path, size))
        if result.scanned % 2000 == 0:
            report("walk", result.scanned, 0)
    report("walk", result.scanned, 0)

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
    result.unreadable = unreadable[0]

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
    result.unreadable = unreadable[0]

    for (size, fh), paths in sorted(full.items()):
        if len(paths) > 1:
            paths.sort()
            result.groups.append({"hash": fh, "size": size, "files": paths})
            result.duplicate_files += len(paths) - 1
            result.wasted_bytes += (len(paths) - 1) * size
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


def _safe_rel(root: str, path: str) -> str:
    rel = os.path.relpath(path, root)
    if rel.startswith("..") or os.path.isabs(rel):
        raise UnsafePathError("File escaped the scan folder: " + path)
    return rel


def _safe_record_name(name) -> str | None:
    """Validate a manifest name field. Returns it normalized, or None."""
    if not isinstance(name, str) or not name:
        return None
    norm = os.path.normpath(name)
    if norm.startswith("..") or os.path.isabs(name) or norm == ".":
        return None
    if re.match(r"^[A-Za-z]:", name):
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


def _manifest_is_ours(manifest: str) -> bool:
    try:
        with open(manifest, "r", encoding="utf-8") as f:
            first = f.readline()
        return json.loads(first).get("manifest") == MANIFEST_HEADER
    except (OSError, json.JSONDecodeError, AttributeError):
        return False


def sweep(groups, root: str, rule: str = "shortest", progress=None) -> dict:
    """Move every non-winner copy into the holding folder.

    Each file is re-hashed right before the move; a file that changed since
    the scan is left alone. Returns counts. Nothing is deleted.
    """
    root = check_root(root)
    holding = holding_path_for(root)
    manifest = os.path.join(holding, MANIFEST_NAME)

    if os.path.exists(holding) or _is_link(holding):
        if _is_link(holding) or not os.path.isdir(holding):
            raise UnsafePathError("The holding folder path is a link or a file.")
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

    new_manifest = not os.path.exists(manifest) or os.path.getsize(manifest) == 0
    moved = skipped_changed = failed = 0
    moved_bytes = 0
    failures = []
    lock = threading.Lock()

    with open(manifest, "a", encoding="utf-8") as mf:
        if new_manifest:
            mf.write(json.dumps({"manifest": MANIFEST_HEADER}) + "\n")
            mf.flush()

        def sweep_one(job):
            path, size, fh, rel = job
            try:
                if _is_link(path) or not os.path.isfile(path):
                    return ("failed", path, "not a plain file", 0)
                if _content_id(path, size) != fh:
                    return ("changed", path, None, 0)
                dest = _unique_dest(os.path.join(holding, rel))
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                try:
                    os.rename(path, dest)
                except OSError:
                    shutil.copy2(path, dest)
                    if _content_id(dest, size) != fh:
                        os.remove(dest)
                        raise
                    os.remove(path)
                rec = {
                    "name": os.path.relpath(dest, holding),
                    "original": rel,
                    "sha256": fh,
                    "size": size,
                }
                with lock:
                    mf.write(json.dumps(rec) + "\n")
                    mf.flush()
                return ("moved", path, None, size)
            except OSError as e:
                return ("failed", path, str(e), 0)

        jobs = []
        for g in groups:
            winner = pick_winner(g["files"], rule)
            for p in g["files"]:
                if p == winner:
                    continue
                jobs.append((p, g["size"], g["hash"], _safe_rel(root, p)))

        total = len(jobs)
        done = 0
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            for status, path, err, size in pool.map(sweep_one, jobs):
                done += 1
                if status == "moved":
                    moved += 1
                    moved_bytes += size
                elif status == "changed":
                    skipped_changed += 1
                else:
                    failed += 1
                    failures.append(os.path.basename(path))
                if progress and (done % 100 == 0 or done == total):
                    progress("sweep", done, total)

    return {
        "moved": moved,
        "moved_bytes": moved_bytes,
        "skipped_changed": skipped_changed,
        "failed": failed,
        "failed_names": failures,
        "holding": holding,
    }


def undo(holding: str, progress=None) -> dict:
    """Move swept files back to their original spots.

    Only works inside a folder really named HOLDING_NAME, only on files whose
    recorded hash still matches, and never overwrites an existing file or
    follows a link.
    """
    holding = os.path.abspath(os.path.expanduser(str(holding).strip()))
    if _is_link(holding):
        raise UnsafePathError("That folder is a link.")
    if os.path.basename(os.path.normpath(holding)).lower() != HOLDING_NAME.lower():
        raise UnsafePathError(
            "Undo only works inside a folder named '%s'." % HOLDING_NAME
        )
    manifest = os.path.join(holding, MANIFEST_NAME)
    if not os.path.isfile(manifest):
        raise UnsafePathError("No Duplicate Sweep record found in that folder.")
    root = os.path.dirname(holding)

    with open(manifest, "r", encoding="utf-8") as f:
        lines = f.read().splitlines()
    if not lines:
        raise UnsafePathError("The Duplicate Sweep record is empty.")
    try:
        header = json.loads(lines[0])
    except json.JSONDecodeError:
        raise UnsafePathError("The Duplicate Sweep record is not readable.")
    if not isinstance(header, dict) or header.get("manifest") != MANIFEST_HEADER:
        raise UnsafePathError("The Duplicate Sweep record is not ours.")

    restored = restored_renamed = missing = kept_foreign = failed = 0
    failures = []
    seen = set()
    referenced = set()
    for line in lines[1:]:
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            kept_foreign += 1
            continue
        if not isinstance(rec, dict):
            kept_foreign += 1
            continue
        name = _safe_record_name(rec.get("name"))
        original = _safe_record_name(rec.get("original"))
        sha = rec.get("sha256")
        size = rec.get("size")
        if (name is None or original is None or not isinstance(sha, str)
                or not isinstance(size, int)):
            kept_foreign += 1
            continue
        if name == MANIFEST_NAME or original == MANIFEST_NAME:
            kept_foreign += 1
            continue
        key = (name, original)
        if key in seen:
            kept_foreign += 1
            continue
        seen.add(key)
        referenced.add(name)

        src = os.path.join(holding, name)
        dest = os.path.join(root, original)
        if not os.path.exists(src):
            missing += 1
            continue
        if _is_link(src) or not os.path.isfile(src):
            kept_foreign += 1
            continue
        try:
            if _content_id(src, size) != sha:
                kept_foreign += 1
                continue
        except OSError:
            failed += 1
            failures.append(os.path.basename(src))
            continue
        renamed = False
        if os.path.exists(dest) or _is_link(dest):
            # Something (a newer file, or an earlier restore) already has the
            # original name. Never overwrite: bring ours back with a suffix.
            dest = _unique_dest(dest)
            renamed = True
        try:
            parent = os.path.dirname(dest)
            if parent:
                os.makedirs(parent, exist_ok=True)
            os.rename(src, dest)
            if renamed:
                restored_renamed += 1
            else:
                restored += 1
        except OSError as e:
            failed += 1
            failures.append(os.path.basename(src) + " (" + str(e) + ")")
        if progress:
            progress("undo", restored + restored_renamed, len(lines) - 1)

    # Files in the holding folder that no record mentions were put there by
    # the user; they are left alone and reported.
    kept_unrecorded = 0
    for dirpath, dirnames, filenames in os.walk(holding):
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

    return {
        "restored": restored,
        "restored_renamed": restored_renamed,
        "missing": missing,
        "kept_unrecorded": kept_unrecorded,
        "kept_foreign": kept_foreign,
        "failed": failed,
        "failed_names": failures,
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
