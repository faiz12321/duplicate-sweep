import json
import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dupesweep import core


def write(path, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)


def sha(path):
    return core._content_id(path, os.path.getsize(path))


class TempTreeCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ds_test_")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def p(self, *parts):
        return os.path.join(self.dir, *parts)


class TestScan(TempTreeCase):
    def test_finds_exact_duplicates_with_different_names(self):
        write(self.p("a", "photo one.jpg"), b"same-content-123")
        write(self.p("b", "deep", "totally different name.bin"), b"same-content-123")
        write(self.p("c", "unique.txt"), b"unique-content")
        r = core.scan(self.dir)
        self.assertEqual(len(r.groups), 1)
        self.assertEqual(len(r.groups[0]["files"]), 2)
        self.assertEqual(r.duplicate_files, 1)
        self.assertEqual(r.wasted_bytes, len(b"same-content-123"))

    def test_same_size_different_content_is_not_a_duplicate(self):
        write(self.p("x.bin"), b"aaaaaaaa")
        write(self.p("y.bin"), b"aaaaaaab")
        r = core.scan(self.dir)
        self.assertEqual(len(r.groups), 0)

    def test_three_copies_one_group(self):
        for n in ("1.txt", "2.txt", "3.txt"):
            write(self.p(n), b"triple")
        r = core.scan(self.dir)
        self.assertEqual(len(r.groups), 1)
        self.assertEqual(r.duplicate_files, 2)

    def test_zero_byte_files_are_counted_not_grouped(self):
        write(self.p("z1"), b"")
        write(self.p("z2"), b"")
        r = core.scan(self.dir)
        self.assertEqual(r.zero_byte, 2)
        self.assertEqual(len(r.groups), 0)

    def test_large_files_same_prefix_different_tail(self):
        head = b"H" * (core.QUICK_BYTES)
        write(self.p("big1.bin"), head + b"X" * core.QUICK_BYTES)
        write(self.p("big2.bin"), head + b"Y" * core.QUICK_BYTES)
        write(self.p("big3.bin"), head + b"X" * core.QUICK_BYTES)
        r = core.scan(self.dir)
        self.assertEqual(len(r.groups), 1)
        self.assertEqual(sorted(os.path.basename(p) for p in r.groups[0]["files"]),
                         ["big1.bin", "big3.bin"])

    def test_links_are_skipped(self):
        write(self.p("real.txt"), b"data")
        link = self.p("link.txt")
        try:
            os.symlink(self.p("real.txt"), link)
        except (OSError, NotImplementedError):
            self.skipTest("no symlink permission")
        r = core.scan(self.dir)
        for g in r.groups:
            self.assertNotIn(link, g["files"])

    def test_skip_dirs_not_walked(self):
        write(self.p("AppData", "secret.dat"), b"dup")
        write(self.p("normal", "secret.dat"), b"dup")
        write(self.p("another", "copy.dat"), b"dup")
        r = core.scan(self.dir)
        skipped_root = os.path.join(self.dir, "AppData")
        allfiles = [p for g in r.groups for p in g["files"]]
        self.assertFalse(any(p.startswith(skipped_root + os.sep)
                             for p in allfiles))
        self.assertEqual(r.duplicate_files, 1)

    def test_refuses_system_root(self):
        with self.assertRaises(core.UnsafePathError):
            core.scan(os.path.abspath(os.sep))

    def test_refuses_missing_folder(self):
        with self.assertRaises(core.UnsafePathError):
            core.scan(self.p("nope"))

    def test_refuses_linked_root(self):
        real = self.p("real")
        os.makedirs(real)
        link = self.p("rootlink")
        try:
            os.symlink(real, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("no symlink permission")
        with self.assertRaises(core.UnsafePathError):
            core.scan(link)


class TestSweepAndUndo(TempTreeCase):
    def make_dupes(self, n=3):
        content = b"dup-content-" + str(time.time()).encode()
        paths = []
        for i in range(n):
            p = self.p("folder%d" % i, "file%d.txt" % i)
            write(p, content)
            paths.append(p)
        return paths, content

    def test_sweep_moves_all_but_winner_and_undo_restores(self):
        paths, content = self.make_dupes(3)
        r = core.scan(self.dir)
        out = core.sweep(r.groups, self.dir)
        self.assertEqual(out["moved"], 2)
        self.assertEqual(out["failed"], 0)
        remaining = [p for p in paths if os.path.exists(p)]
        self.assertEqual(len(remaining), 1)  # the winner stays
        holding = core.holding_path_for(self.dir)
        self.assertTrue(os.path.isdir(holding))

        back = core.undo(holding)
        self.assertEqual(back["restored"], 2)
        self.assertEqual(back["kept_foreign"], 0)
        for p in paths:
            self.assertTrue(os.path.exists(p))
            with open(p, "rb") as f:
                self.assertEqual(f.read(), content)

    def test_sweep_never_touches_winner_bytes(self):
        paths, content = self.make_dupes(2)
        winner = core.pick_winner(paths)
        before_hash = sha(winner)
        before_mtime = os.path.getmtime(winner)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        self.assertEqual(sha(winner), before_hash)
        self.assertEqual(os.path.getmtime(winner), before_mtime)

    def test_changed_file_is_skipped_not_moved(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        loser = [p for p in paths if p != core.pick_winner(paths)][0]
        write(loser, b"edited after scan")
        out = core.sweep(r.groups, self.dir)
        self.assertEqual(out["moved"], 0)
        self.assertEqual(out["skipped_changed"], 1)
        self.assertTrue(os.path.exists(loser))

    def test_foreign_holding_folder_is_refused(self):
        holding = core.holding_path_for(self.dir)
        os.makedirs(holding)
        write(os.path.join(holding, "someone.txt"), b"not ours")
        paths, _ = self.make_dupes(2)
        r = core.scan(self.dir)
        with self.assertRaises(core.UnsafePathError):
            core.sweep(r.groups, self.dir)

    def test_second_sweep_appends(self):
        self.make_dupes(2)
        r = core.scan(self.dir)
        out1 = core.sweep(r.groups, self.dir)
        self.assertEqual(out1["moved"], 1)
        self.make_dupes(2)
        r2 = core.scan(self.dir)
        out2 = core.sweep(r2.groups, self.dir)
        self.assertEqual(out2["moved"], 1)
        back = core.undo(core.holding_path_for(self.dir))
        self.assertEqual(back["restored"] + back["restored_renamed"], 2)
        # both batches shared the original path, so one came back renamed
        self.assertEqual(back["restored_renamed"], 1)

    def test_undo_refuses_wrong_folder_name(self):
        other = self.p("random folder")
        os.makedirs(other)
        with self.assertRaises(core.UnsafePathError):
            core.undo(other)

    def test_undo_refuses_missing_manifest(self):
        holding = core.holding_path_for(self.dir)
        os.makedirs(holding)
        with self.assertRaises(core.UnsafePathError):
            core.undo(holding)

    def test_undo_refuses_bad_header(self):
        holding = core.holding_path_for(self.dir)
        os.makedirs(holding)
        write(os.path.join(holding, core.MANIFEST_NAME), b'{"manifest": "other"}\n')
        with self.assertRaises(core.UnsafePathError):
            core.undo(holding)

    def test_forged_record_outside_root_deletes_nothing(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        precious = self.p("precious.txt")
        write(precious, b"precious")
        manifest = os.path.join(holding, core.MANIFEST_NAME)
        with open(manifest, "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "name": "../precious.txt",
                "original": "../precious.txt",
                "sha256": core._content_id(precious, os.path.getsize(precious)),
                "size": 8,
            }) + "\n")
            f.write(json.dumps({
                "name": "..\\precious.txt",
                "original": "..\\precious.txt",
                "sha256": "x",
                "size": 8,
            }) + "\n")
        back = core.undo(holding)
        self.assertEqual(back["kept_foreign"], 2)
        self.assertTrue(os.path.exists(precious))

    def test_user_file_in_holding_is_kept(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        mine = os.path.join(holding, "my own file.txt")
        write(mine, b"mine")
        back = core.undo(holding)
        self.assertTrue(os.path.exists(mine))
        self.assertEqual(back["kept_unrecorded"], 1)

    def test_undo_conflict_keeps_holding_copy(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        loser = [p for p in paths if not os.path.exists(p)][0]
        write(loser, b"brand new different file")
        back = core.undo(core.holding_path_for(self.dir))
        # the swept copy comes back renamed; the new file is never overwritten
        self.assertEqual(back["restored_renamed"], 1)
        with open(loser, "rb") as f:
            self.assertEqual(f.read(), b"brand new different file")
        base, ext = os.path.splitext(loser)
        self.assertTrue(os.path.exists(base + " (2)" + ext))

    def test_edited_holding_copy_is_not_restored(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        moved = []
        for dirpath, _, files in os.walk(holding):
            for fn in files:
                if fn != core.MANIFEST_NAME:
                    moved.append(os.path.join(dirpath, fn))
        self.assertEqual(len(moved), 1)
        write(moved[0], b"tampered")
        back = core.undo(holding)
        self.assertEqual(back["restored"], 0)
        self.assertEqual(back["kept_foreign"], 1)

    def test_manifest_rejects_junk_lines(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        manifest = os.path.join(holding, core.MANIFEST_NAME)
        with open(manifest, "a", encoding="utf-8") as f:
            f.write("not json\n")
            f.write(json.dumps(["a", "list"]) + "\n")
            f.write(json.dumps({"name": 42, "original": None}) + "\n")
        back = core.undo(holding)
        self.assertEqual(back["restored"], 1)
        self.assertGreaterEqual(back["kept_foreign"], 3)


class TestWinnerRule(TempTreeCase):
    def test_shortest_path_wins_by_default(self):
        deep = self.p("a", "b", "c", "file.txt")
        shallow = self.p("file.txt")
        write(deep, b"x")
        write(shallow, b"x")
        self.assertEqual(core.pick_winner([deep, shallow]), shallow)

    def test_oldest_rule(self):
        old = self.p("old.txt")
        new = self.p("new.txt")
        write(old, b"x")
        write(new, b"x")
        os.utime(old, (1000000, 1000000))
        self.assertEqual(core.pick_winner([new, old], rule="oldest"), old)


class TestBigScenario(TempTreeCase):
    def test_many_files_scans_and_sweeps_fast(self):
        # 300 dup groups x 3 copies + 600 unique files = 1500 files.
        for i in range(300):
            content = ("content-%d" % i).encode() * 50
            for j in range(3):
                write(self.p("d%d" % (i % 10), "f%d_%d.bin" % (i, j)), content)
        for i in range(600):
            write(self.p("u", "unique%d.bin" % i), ("u%d" % i).encode() * 100)
        t0 = time.time()
        r = core.scan(self.dir)
        scan_s = time.time() - t0
        self.assertEqual(len(r.groups), 300)
        self.assertEqual(r.duplicate_files, 600)
        t0 = time.time()
        out = core.sweep(r.groups, self.dir)
        sweep_s = time.time() - t0
        self.assertEqual(out["moved"], 600)
        self.assertEqual(out["failed"], 0)
        t0 = time.time()
        back = core.undo(core.holding_path_for(self.dir))
        undo_s = time.time() - t0
        self.assertEqual(back["restored"], 600)
        # Generous bounds for slow CI runners; typical local is far faster.
        self.assertLess(scan_s, 60)
        self.assertLess(sweep_s, 60)
        self.assertLess(undo_s, 60)
        total = scan_s + sweep_s + undo_s
        print("\nbig scenario: scan %.1fs sweep %.1fs undo %.1fs" %
              (scan_s, sweep_s, undo_s))


class TestHumanBytes(unittest.TestCase):
    def test_units(self):
        self.assertEqual(core.human_bytes(0), "0 B")
        self.assertEqual(core.human_bytes(512), "512 B")
        self.assertEqual(core.human_bytes(2048), "2.0 KB")
        self.assertEqual(core.human_bytes(5 * 1024 * 1024), "5.0 MB")
        self.assertEqual(core.human_bytes(3 * 1024 ** 3), "3.0 GB")


if __name__ == "__main__":
    unittest.main()
