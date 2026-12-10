"""Duplicate Sweep command line: scan, sweep, undo, ui."""

import argparse
import sys

from . import core
from . import server


def _print_progress(stage, done, total):
    if stage == "walk":
        print("\rLooking at files... %d" % done, end="", flush=True)
    elif stage == "quick":
        print("\rQuick check... %d/%d" % (done, total), end="", flush=True)
    elif stage == "full":
        print("\rFull check... %d/%d" % (done, total), end="", flush=True)
    elif stage in ("sweep", "undo"):
        print("\rWorking... %d/%d" % (done, total), end="", flush=True)
    elif stage == "done":
        print("")


def cmd_scan(args):
    r = core.scan(args.folder, progress=_print_progress)
    s = r.summary()
    print("Looked at %d files." % s["files_scanned"])
    if s["duplicate_groups"] == 0:
        print("No duplicates found. Nothing to do.")
        return 0
    print("Found %d extra %s in %d %s, taking %s." % (
        s["duplicate_files"],
        "copy" if s["duplicate_files"] == 1 else "copies",
        s["duplicate_groups"],
        "group" if s["duplicate_groups"] == 1 else "groups",
        core.human_bytes(s["wasted_bytes"])))
    print("Run: dupesweep sweep \"%s\"" % args.folder)
    return 0


def cmd_sweep(args):
    r = core.scan(args.folder, progress=_print_progress)
    if not r.groups:
        print("No duplicates found. Nothing to do.")
        return 0
    out = core.sweep(r.groups, args.folder, progress=_print_progress)
    print("")
    print("Moved %d extra copies (%s) into '%s'." % (
        out["moved"], core.human_bytes(out["moved_bytes"]), core.HOLDING_NAME))
    print("Your originals were not touched. Nothing was deleted.")
    if out["skipped_changed"]:
        print("%d file(s) changed since the scan and were left alone."
              % out["skipped_changed"])
    if out["failed"]:
        print("%d file(s) could not be moved: %s"
              % (out["failed"], ", ".join(out["failed_names"][:5])))
    print("Changed your mind? Run: dupesweep undo \"%s\"" % args.folder)
    return 0


def cmd_undo(args):
    holding = core.holding_path_for(core.check_root(args.folder))
    back = core.undo(holding, progress=_print_progress)
    print("")
    total = back["restored"] + back["restored_renamed"]
    print("Put %d file(s) back where they were." % total)
    if back["restored_renamed"]:
        print("%d came back with ' (2)' in the name because a newer file "
              "already had the old name." % back["restored_renamed"])
    if back["kept_unrecorded"]:
        print("%d file(s) you put in the holding folder yourself were left "
              "alone." % back["kept_unrecorded"])
    if back["missing"]:
        print("%d recorded file(s) were no longer in the holding folder."
              % back["missing"])
    if back["failed"]:
        print("%d file(s) could not be moved back: %s"
              % (back["failed"], ", ".join(back["failed_names"][:5])))
    return 0


def cmd_ui(args):
    argv = []
    if args.no_browser:
        argv.append("--no-browser")
    return server.main(argv)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="dupesweep",
        description="Find exact duplicate files and tidy them away safely. "
                    "Nothing is ever deleted.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn, help_text in (
        ("scan", cmd_scan, "Look for duplicates and report what it found."),
        ("sweep", cmd_sweep, "Move extra copies into a safe holding folder."),
        ("undo", cmd_undo, "Put swept files back where they were."),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("folder", help="The folder to work on.")
        p.set_defaults(fn=fn)
    p = sub.add_parser("ui", help="Open the app in your web browser.")
    p.add_argument("--no-browser", action="store_true",
                   help="Do not open the browser window automatically")
    p.set_defaults(fn=cmd_ui)
    args = parser.parse_args(argv)
    try:
        return args.fn(args)
    except core.UnsafePathError as e:
        print("Not done: %s" % e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
