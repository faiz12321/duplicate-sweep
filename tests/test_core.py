import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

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
        self.dir = tempfile.mkdtemp(prefix="ds_test_", dir=os.environ.get("DUPE_SWEEP_TEST_TMP"))
        self._old_reg = os.environ.get("DUPE_SWEEP_REGISTRY")
        os.environ["DUPE_SWEEP_REGISTRY"] = os.path.join(self.dir, "registry.json")

    def tearDown(self):
        if self._old_reg is None:
            os.environ.pop("DUPE_SWEEP_REGISTRY", None)
        else:
            os.environ["DUPE_SWEEP_REGISTRY"] = self._old_reg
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
        self.assertEqual(out["groups_skipped_changed"], 1)
        self.assertTrue(os.path.exists(loser))

    def test_foreign_holding_folder_is_refused(self):
        holding = core.holding_path_for(self.dir)
        os.makedirs(holding)
        write(os.path.join(holding, "someone.txt"), b"not ours")
        paths, _ = self.make_dupes(2)
        r = core.scan(self.dir)
        with self.assertRaises(core.UnsafePathError):
            core.sweep(r.groups, self.dir)

    def test_second_sweep_after_edit_undoes_cleanly(self):
        # The reviewer's repro: sweep, undo, edit both copies to a new
        # matching version, sweep again, undo: everything must come back.
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        back1 = core.undo(core.holding_path_for(self.dir))
        self.assertTrue(back1["complete"])
        new_content = b"version two " + content
        for p in paths:
            write(p, new_content)
        r2 = core.scan(self.dir)
        self.assertEqual(len(r2.groups), 1)
        out2 = core.sweep(r2.groups, self.dir)
        self.assertEqual(out2["moved"], 1)
        back2 = core.undo(core.holding_path_for(self.dir))
        self.assertEqual(back2["restored"], 1)
        self.assertTrue(back2["complete"])
        self.assertEqual(back2["pending_after"], 0)
        for p in paths:
            self.assertTrue(os.path.exists(p))
            with open(p, "rb") as f:
                self.assertEqual(f.read(), new_content)

    def test_undo_retry_after_conflict_is_idempotent(self):
        # A restore that lands under a suffix must not become "missing"
        # on a retry: resolution records make the second run a no-op.
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        loser = [p for p in paths if not os.path.exists(p)][0]
        write(loser, b"brand new different file")
        back = core.undo(core.holding_path_for(self.dir))
        self.assertEqual(back["restored_renamed"], 1)
        self.assertTrue(back["complete"])
        back2 = core.undo(core.holding_path_for(self.dir))
        self.assertEqual(back2["restored"] + back2["restored_renamed"], 0)
        self.assertEqual(back2["missing"], 0)
        self.assertTrue(back2["complete"])

    def test_cap_reserves_room_for_undo_across_sweeps(self):
        paths, content = self.make_dupes(3)
        with mock.patch.object(core, "MAX_MANIFEST_LINES", 4):
            first = core.sweep(core.scan(self.dir).groups, self.dir)
            self.assertEqual(first["moved"], 1)
            second = core.sweep(core.scan(self.dir).groups, self.dir)
            self.assertEqual(second["moved"], 0)
            self.assertTrue(core.undo(core.holding_path_for(self.dir))["complete"])
        for p in paths:
            with open(p, "rb") as f:
                self.assertEqual(f.read(), content)

    def test_retry_after_interrupted_renamed_restore(self):
        paths, content = self.make_dupes(2)
        core.sweep(core.scan(self.dir).groups, self.dir)
        loser = next(p for p in paths if not os.path.exists(p))
        write(loser, b"new file at original path")
        holding = core.holding_path_for(self.dir)
        with mock.patch.object(core._Journal, "record_resolution", side_effect=OSError("test fault")):
            self.assertFalse(core.undo(holding)["complete"])
        recovered = core.undo(holding)
        self.assertTrue(recovered["complete"])
        self.assertEqual(recovered["restored_renamed"], 1)
        stem, ext = os.path.splitext(loser)
        with open(stem + " (2)" + ext, "rb") as f:
            self.assertEqual(f.read(), content)
        with open(loser, "rb") as f:
            self.assertEqual(f.read(), b"new file at original path")

    def test_restore_conflict_at_cap_can_retry_and_rollover(self):
        paths, content = self.make_dupes(2)
        with mock.patch.object(core, "MAX_MANIFEST_LINES", 4):
            first = core.sweep(core.scan(self.dir).groups, self.dir)
            self.assertEqual(first["moved"], 1)
            loser = next(p for p in paths if not os.path.exists(p))
            actual = core._move_no_replace
            def collide(src, dst, size, digest, before_move=None):
                def finish():
                    before_move()
                    write(dst, b"new file after intent")
                return actual(src, dst, size, digest, finish)
            with mock.patch.object(core, "_move_no_replace", side_effect=collide):
                blocked = core.undo(first["holding"])
                self.assertFalse(blocked["complete"])
                self.assertEqual(blocked["failed"], 1)
            recovered = core.undo(first["holding"])
            self.assertTrue(recovered["complete"])
            self.assertEqual(recovered["restored_renamed"], 1)
            with open(loser, "rb") as f:
                self.assertEqual(f.read(), b"new file after intent")
            stem, ext = os.path.splitext(loser)
            with open(stem + " (2)" + ext, "rb") as f:
                self.assertEqual(f.read(), content)
            again = core.sweep(core.scan(self.dir).groups, self.dir)
            self.assertEqual(again["moved"], 1)
            self.assertTrue(core.undo(again["holding"])["complete"])

    def test_registry_bootstrap_retries_only_empty_holding(self):
        paths, content = self.make_dupes(2)
        groups = core.scan(self.dir).groups
        with mock.patch.object(core, "_registry_save", side_effect=OSError("test registry write failure")):
            with self.assertRaises(OSError):
                core.sweep(groups, self.dir)
        for p in paths:
            with open(p, "rb") as f:
                self.assertEqual(f.read(), content)
        self.assertEqual(core.sweep(groups, self.dir)["moved"], 1)

    @unittest.skipIf(os.name == "nt", "legacy Windows path limit depends on host policy")
    def test_restore_suffix_fits_maximum_basename(self):
        original = self.p("a.txt")
        long_leaf = self.p("z" * 251 + ".txt")
        write(original, b"sample")
        write(long_leaf, b"sample")
        sweep = core.sweep(core.scan(self.dir).groups, self.dir)
        self.assertEqual(sweep["moved"], 1)
        write(long_leaf, b"new file")
        back = core.undo(sweep["holding"])
        self.assertTrue(back["complete"])
        self.assertEqual(back["restored_renamed"], 1)
        with open(self.p("z" * 247 + " (2).txt"), "rb") as f:
            self.assertEqual(f.read(), b"sample")

    def test_unrecorded_payload_blocks_all_clear(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        # A payload no journal record mentions (interrupted write).
        write(os.path.join(holding, core.PAYLOAD_DIR, "0" * 32), b"stray")
        back = core.undo(holding)
        self.assertEqual(back["restored"], 1)
        self.assertEqual(back["kept_unrecorded_payloads"], 1)
        self.assertFalse(back["complete"])

    def test_unregistered_holding_is_refused(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        os.remove(os.environ["DUPE_SWEEP_REGISTRY"])
        with self.assertRaises(core.UnsafePathError):
            core.undo(core.holding_path_for(self.dir))

    def test_holding_folder_itself_is_refused_as_root(self):
        paths, _ = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        with self.assertRaises(core.UnsafePathError):
            core.scan(holding)
        with self.assertRaises(core.UnsafePathError):
            core.scan(os.path.join(holding, core.PAYLOAD_DIR))

    def test_cache_folder_named_directly_is_refused(self):
        appdata = self.p("AppData")
        os.makedirs(appdata)
        with self.assertRaises(core.UnsafePathError):
            core.scan(appdata)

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
        fh = core._content_id(precious, os.path.getsize(precious))
        manifest = os.path.join(holding, core.MANIFEST_NAME)
        with open(manifest, "a", encoding="utf-8") as f:
            for i, bad_name in enumerate(("../precious.txt", "..\\precious.txt")):
                rid = ("f" if i == 0 else "e") * 32
                f.write(json.dumps({
                    "id": rid,
                    "payload": "payloads/" + rid,
                    "original": bad_name,
                    "hash": fh,
                    "size": 8,
                    "algo": core.HASH_ALGO,
                }) + "\n")
        payloads = os.path.join(holding, core.PAYLOAD_DIR)
        before = os.listdir(payloads)
        with self.assertRaises(core.UnsafePathError):
            core.undo(holding)
        self.assertEqual(os.listdir(payloads), before)
        self.assertTrue(os.path.exists(precious))
        with open(precious, "rb") as f:
            self.assertEqual(f.read(), b"precious")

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

    def test_torn_final_manifest_line_refuses_automatic_restore(self):
        # An interrupted append can leave half a JSON line at the end.
        # A damaged journal must leave its payload intact and never report an all-clear.
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        manifest = os.path.join(holding, core.MANIFEST_NAME)
        with open(manifest, "a", encoding="utf-8") as f:
            f.write('{"id": "abc123", "payload": "payloads/abc')
        pending = os.listdir(os.path.join(holding, core.PAYLOAD_DIR))
        with self.assertRaises(core.UnsafePathError):
            core.undo(holding)
        self.assertEqual(os.listdir(os.path.join(holding, core.PAYLOAD_DIR)), pending)

    def test_damaged_journal_refuses_new_sweep(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        manifest = os.path.join(holding, core.MANIFEST_NAME)
        with open(manifest, "a", encoding="utf-8") as f:
            f.write('{"id": "abc123", "payload": "payloads/abc')
        self.make_dupes(2)
        r2 = core.scan(self.dir)
        with self.assertRaises(core.UnsafePathError):
            core.sweep(r2.groups, self.dir)

    def test_manifest_root_binding_is_enforced(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        manifest = os.path.join(holding, core.MANIFEST_NAME)
        # Rebind the journal header to a different folder: undo must refuse.
        with open(manifest, "r", encoding="utf-8") as f:
            lines = f.readlines()
        header = json.loads(lines[0])
        header["root"] = self.p("somewhere", "else")
        lines[0] = json.dumps(header) + "\n"
        with open(manifest, "w", encoding="utf-8") as f:
            f.writelines(lines)
        with self.assertRaises(core.UnsafePathError):
            core.undo(holding)

    def test_undo_refuses_wrong_case_folder_name(self):
        wrong = self.p("duplicate sweep holding")  # lowercase: not ours
        os.makedirs(wrong)
        write(os.path.join(wrong, core.MANIFEST_NAME),
              b'{"manifest": "' + core.MANIFEST_HEADER.encode() + b'", "root": "/x"}\n')
        with self.assertRaises(core.UnsafePathError):
            core.undo(wrong)

    def test_size_mismatch_in_holding_is_kept_foreign(self):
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
        write(moved[0], b"different length content entirely")
        back = core.undo(holding)
        self.assertEqual(back["restored"], 0)
        self.assertEqual(back["kept_foreign"], 1)
        self.assertFalse(back["complete"])

    def test_partial_undo_reports_incomplete_and_retry_works(self):
        paths, content = self.make_dupes(2)
        r = core.scan(self.dir)
        core.sweep(r.groups, self.dir)
        holding = core.holding_path_for(self.dir)
        moved = []
        for dirpath, _, files in os.walk(holding):
            for fn in files:
                if fn != core.MANIFEST_NAME:
                    moved.append(os.path.join(dirpath, fn))
        write(moved[0], b"tampered while in holding")
        back = core.undo(holding)
        self.assertFalse(back["complete"])
        self.assertEqual(back["kept_foreign"], 1)
        # Fix the held copy and retry: now it restores cleanly.
        write(moved[0], content)
        back2 = core.undo(holding)
        self.assertTrue(back2["complete"])
        self.assertEqual(back2["restored"], 1)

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
        with self.assertRaises(core.UnsafePathError):
            core.undo(holding)


class TestSweepSafety(TempTreeCase):
    def make_dupes(self, n=2):
        content = b"dup-content-" + str(time.time()).encode()
        paths = []
        for i in range(n):
            p = self.p("folder%d" % i, "file%d.txt" % i)
            write(p, content)
            paths.append(p)
        return paths, content

    def test_member_changed_after_scan_skips_whole_group(self):
        # Editing any copy after the scan must leave the whole set alone:
        # partial sweeps of a changed set are how copies get lost.
        paths, content = self.make_dupes(3)
        r = core.scan(self.dir)
        write(paths[0], b"one copy was edited after the scan")
        out = core.sweep(r.groups, self.dir)
        self.assertEqual(out["moved"], 0)
        self.assertGreaterEqual(out["groups_skipped_changed"] + out["groups_skipped_winner"], 1)
        for p in paths:
            self.assertTrue(os.path.exists(p))

    def test_winner_deleted_after_scan_skips_whole_group(self):
        paths, content = self.make_dupes(3)
        r = core.scan(self.dir)
        winner = core.pick_winner(paths)
        os.remove(winner)
        out = core.sweep(r.groups, self.dir)
        self.assertEqual(out["moved"], 0)
        self.assertEqual(out["groups_skipped_winner"], 1)

    def test_hard_linked_copies_are_one_file(self):
        content = b"hardlink-content"
        a = self.p("a.txt")
        write(a, content)
        b = self.p("b.txt")
        try:
            os.link(a, b)
        except (OSError, NotImplementedError):
            self.skipTest("no hard links here")
        r = core.scan(self.dir)
        self.assertEqual(len(r.groups), 0)

    def test_original_named_like_the_manifest_round_trips(self):
        content = b"manifest-lookalike"
        write(self.p("one", core.MANIFEST_NAME), content)
        write(self.p("two", core.MANIFEST_NAME), content)
        r = core.scan(self.dir)
        self.assertEqual(len(r.groups), 1)
        out = core.sweep(r.groups, self.dir)
        self.assertEqual(out["moved"], 1)
        back = core.undo(core.holding_path_for(self.dir))
        self.assertEqual(back["restored"], 1)
        self.assertTrue(back["complete"])
        for sub in ("one", "two"):
            p = self.p(sub, core.MANIFEST_NAME)
            self.assertTrue(os.path.exists(p))
            with open(p, "rb") as f:
                self.assertEqual(f.read(), content)

    def test_odd_name_round_trips(self):
        content = b"odd-name-content"
        write(self.p("a", "..notes"), content)
        write(self.p("b", "..notes"), content)
        r = core.scan(self.dir)
        self.assertEqual(len(r.groups), 1)
        out = core.sweep(r.groups, self.dir)
        self.assertEqual(out["moved"], 1)
        back = core.undo(core.holding_path_for(self.dir))
        self.assertEqual(back["restored"], 1)
        self.assertTrue(back["complete"])

    def test_concurrent_sweep_is_refused(self):
        self.make_dupes(2)
        r = core.scan(self.dir)
        with core.RootLock(self.dir):
            with self.assertRaises(core.UnsafePathError):
                core.sweep(r.groups, self.dir)

    def test_linked_ancestor_root_is_refused(self):
        real = self.p("real")
        os.makedirs(real)
        link = self.p("linkdir")
        try:
            os.symlink(real, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("no symlink permission")
        with self.assertRaises(core.UnsafePathError):
            core.scan(os.path.join(link, "sub"))


class TestRecordNames(unittest.TestCase):
    def test_reserved_and_dangerous_names_rejected(self):
        for bad in ("..", "../x", "a/../b", "NUL", "con.txt", "aux",
                    "COM1", "lpt9.dat", "a:b", "C:\\temp\\x", "/abs/path",
                    "trail ", "trail.", "x" * 2000, "", None, 42):
            self.assertIsNone(core._safe_record_name(bad), bad)

    def test_ordinary_names_allowed(self):
        for good in ("..notes", "file.txt", "sub/dir/file.bin", "a b.txt",
                     ".hidden", "noext"):
            self.assertEqual(core._safe_record_name(good),
                             os.path.normpath(good), good)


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


@unittest.skipUnless(os.name == "nt", "requires native Windows")
class TestWindowsConfinement(TempTreeCase):
    def test_alternate_stream_is_excluded(self):
        a = self.p("a.txt")
        b = self.p("b.txt")
        write(a, b"same unnamed stream")
        write(b, b"same unnamed stream")
        with open(b + ":annotation", "wb") as f:
            f.write(b"unique stream")
        result = core.scan(self.dir)
        self.assertEqual(result.duplicate_files, 0)
        self.assertTrue(result.unreadable)
        with open(b + ":annotation", "rb") as f:
            self.assertEqual(f.read(), b"unique stream")

    def test_real_junction_is_refused(self):
        import subprocess
        target = self.p("plain")
        os.mkdir(target)
        junction = self.p("junction")
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", junction, target], check=True, capture_output=True)
        try:
            self.assertTrue(core._is_link(junction))
            with self.assertRaises(core.UnsafePathError):
                core.scan(junction)
        finally:
            os.rmdir(junction)

    def test_unknown_or_network_drive_is_refused(self):
        for drive_type in (None, 0, 1, 4):
            with mock.patch.object(core, "_win_drive_type", return_value=drive_type):
                with self.assertRaises(core.UnsafePathError):
                    core.check_root(self.dir)


class TestHumanBytes(unittest.TestCase):
    def test_units(self):
        self.assertEqual(core.human_bytes(0), "0 B")
        self.assertEqual(core.human_bytes(512), "512 B")
        self.assertEqual(core.human_bytes(2048), "2.0 KB")
        self.assertEqual(core.human_bytes(5 * 1024 * 1024), "5.0 MB")
        self.assertEqual(core.human_bytes(3 * 1024 ** 3), "3.0 GB")


if __name__ == "__main__":
    unittest.main()
