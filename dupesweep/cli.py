"""Duplicate Sweep command line (for people who prefer the terminal).

The app (dupesweep / Dupesweep.exe) is the easy way in. These commands do the
same work for scripts and power users. Exit code 0 means everything it tried
succeeded; 1 means something was skipped, failed, or only partly done.
"""

from __future__ import annotations

import argparse
import os
import sys

from . import core


def _progress(stage, done, total):
    if stage == "walk":
        print("\rLooking through the folder... %d files so far   " % done,
              end="", flush=True)
    elif stage == "hash":
        print("\rComparing contents... %d of %d possible duplicates   " % (done, total),
              end="", flush=True)
    elif stage in ("sweep", "undo"):
        print("\rWorking... %d of %d   " % (done, total), end="", flush=True)


def cmd_scan(args):
    try:
        result = core.scan(args.folder, progress=_progress)
    except Exception as e:
        print("\nCannot scan: %s" % e)
        return 1
    print()
    s = result.summary()
    print("Files checked:       %d" % s["files_scanned"])
    print("Duplicate groups:    %d" % s["duplicate_groups"])
    print("Extra copies:        %d" % s["duplicate_files"])
    print("Space in extras:     %s" % core.human_bytes(s["wasted_bytes"]))
    if s["offline"]:
        print("Cloud-only skipped:  %d" % s["offline"])
    if s["unreadable"]:
        print("Unreadable skipped:  %d" % s["unreadable"])
    if not s["duplicate_groups"]:
        print("\nNo exact duplicates found. That folder is already tidy.")
        return 0
    print("\nTo move the extra copies, use the sweep command with the same folder.")
    return 0


def cmd_sweep(args):
    try:
        scan = core.scan(args.folder, progress=_progress)
    except Exception as e:
        print("\nCannot scan: %s" % e)
        return 1
    print()
    if not scan.groups:
        print("No exact duplicates found. Nothing to do.")
        return 0
    try:
        result = core.sweep(scan.groups, args.folder, progress=_progress)
    except Exception as e:
        print("\nCannot sweep: %s" % e)
        return 1
    print()
    print("Moved %d extra copies (%s) into:" % (result["moved"], core.human_bytes(result["moved_bytes"])))
    print("  %s" % result["holding"])
    if result["groups_skipped_winner"]:
        print("Left %d group(s) in place because the kept copy changed." % result["groups_skipped_winner"])
    if result["groups_skipped_changed"]:
        print("Left %d group(s) in place because a copy changed." % result["groups_skipped_changed"])
    if result["failed"]:
        print("Could not move %d file(s)." % result["failed"])
    print("To restore recorded copies, use the undo command with the holding folder shown above.")
    return 1 if (result["failed"] or result["groups_skipped_winner"] or result["groups_skipped_changed"]) else 0


def cmd_undo(args):
    # Accept either the holding folder itself or the folder that was swept.
    target = args.holding
    if os.path.basename(os.path.normpath(target)) != core.HOLDING_NAME:
        try:
            target = core.holding_path_for(core.check_root(target))
        except core.UnsafePathError as e:
            print("\nCannot undo: %s" % e)
            return 1
    try:
        result = core.undo(target, progress=_progress)
    except Exception as e:
        print("\nCannot undo: %s" % e)
        return 1
    print()
    print("Restored:            %d" % result["restored"])
    if result["restored_renamed"]:
        print("Restored with new names (old spot was taken): %d" % result["restored_renamed"])
    if result["not_moved"]:
        print("Never moved:         %d" % result["not_moved"])
    if result["missing"]:
        print("No longer in holding: %d" % result["missing"])
    if result["kept_foreign"]:
        print("Changed files kept safe in holding: %d" % result["kept_foreign"])
    if result["kept_unrecorded_payloads"]:
        print("Unmatched held entries left in place: %d" % result["kept_unrecorded_payloads"])
    if result["kept_unrecorded"]:
        print("Unrecorded files kept safe in holding: %d" % result["kept_unrecorded"])
    if result["failed"]:
        print("Failed:              %d" % result["failed"])
    if result["complete"]:
        print("\nNo recorded copies are waiting to be restored.")
        return 0
    print("\nSome files are still in the holding folder; they stay safe there. "
          "Fix what blocked them and run undo again.")
    return 1


def cmd_ui(args):
    from .server import main as gui_main
    gui_argv = ["--port", str(args.port)]
    if args.no_browser:
        gui_argv.append("--no-browser")
    return gui_main(gui_argv)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="dupesweep",
        description="Duplicate Sweep: find exact duplicate files and tidy them "
                    "away safely. Duplicate Sweep itself never deletes.")
    sub = parser.add_subparsers(dest="cmd")
    p = sub.add_parser("scan", help="Look for exact duplicates in a folder")
    p.add_argument("folder")
    p.set_defaults(func=cmd_scan)
    p = sub.add_parser("sweep", help="Move extra copies into a holding folder")
    p.add_argument("folder")
    p.set_defaults(func=cmd_sweep)
    p = sub.add_parser("undo", help="Put everything from a holding folder back")
    p.add_argument("holding", help="the holding folder, or the folder that was swept")
    p.set_defaults(func=cmd_undo)
    p = sub.add_parser("ui", help="Open the app in your browser (the default)")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--no-browser", action="store_true")
    p.set_defaults(func=cmd_ui)
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        from .server import main as gui_main
        return gui_main([])
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
