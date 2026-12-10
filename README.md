# Duplicate Sweep

Find exact copies of your files and tidy the extras away. Safely.

Free, open source, and it works only on your own computer. Nothing is uploaded. Duplicate Sweep moves extra copies to a holding folder rather than permanently deleting them. Restore is available when the recovery record and its copies are intact.

## How to use it (Windows)

This software is provided 'as is', without warranty, to the extent permitted by applicable law. See the included LICENSE for the disclaimer of warranty and limitation of liability. This notice does not limit any rights that cannot be waived under applicable law.

1. Download `DuplicateSweep-windows.zip` from the Releases page and unzip it.
2. Double-click `DuplicateSweep.exe`. A black console window opens and a page opens in your web browser (served only to your own computer). **Keep the console window open** while you use the page. Close it to quit.
3. Type or paste a folder path (the buttons fill in OneDrive, Documents, Pictures or Downloads for you), then press **Scan this folder**.
4. If it finds extra copies, press **Move the extra copies**. The extras move to a folder called `Duplicate Sweep Holding` inside the folder you picked. Press **Put everything back** to undo.

You can also use it from the command line: `DuplicateSweep.exe scan "C:\path\to\folder"`, then `sweep`, then `undo`, with the same folder path.

## What it does

- Checks eligible files in the folder you pick and its subfolders.
- Two files are duplicates only when their **entire contents** are identical, even if the names differ. Same name or same size alone never counts. On Windows, files with alternate data streams are skipped. (Files are first grouped by size, then by a quick check of their first and last bytes, and only the survivors are read in full. In our benchmarks that meant about 20,000 small files in a couple of seconds and a little over a gigabyte per second on a tree of large files; your numbers will depend on your disk.)
- The app aims to leave the copy with the shortest path in place. It checks the group again before starting moves and re-checks each extra copy before moving it. Close apps that might change the files while you sweep.
- Zero-length files, shortcuts (`.lnk`), links and junctions are skipped and never followed. Hard links (two names for the same file) are counted once, never twice. System and app-data folders, including the Recycle Bin, are out of scope. It refuses to scan a whole drive root (like `C:\`), the Windows or program folders, and network drives.
- Cloud "online-only" placeholder files (OneDrive files you have not downloaded) are skipped, because opening one would download it. Download them first if you want them checked.
- Held copies have unique names in the `payloads` subfolder. The recovery record maps each payload to its original path. Keep the record and its payloads together. On a name clash, it tries a numbered name, and may shorten the filename to fit. Nothing is overwritten.
- **Put everything back** reads the record the sweep wrote (`_duplicate_sweep_manifest.jsonl`), re-checks every file's size and content fingerprint before moving it, and never overwrites. If something new took a file's old name, the app tries to restore with a numbered name instead. If it cannot, it keeps the held copy. Files you put in the holding folder yourself are left there. If anything could not be put back, the app says so plainly and keeps recovery available instead of claiming all is well.
- Runs fully offline. The page you use is served by the app to your own computer only (127.0.0.1), behind a fresh random key each time it starts.

## Limits (please read)

- The app is **not code-signed**. Windows SmartScreen may warn the first time: choose "More info", then "Run anyway", only if you downloaded it from this page. Compare the file's SHA-256 with the one in the release notes (the copy inside the zip only detects a damaged download).
- It finds **exact** copies only. Two photos that look alike, or the same song at different quality, are not duplicates to it, and it will not touch them.
- Local folders on this PC only. It does not talk to OneDrive, Google Drive or any cloud service, and it refuses network drives; scanning a cloud-synced folder only sees the files that are actually downloaded on your PC.
- The "one copy stays" pick is by shortest path, which is not necessarily the copy you would have kept. Check the holding folder and the copies that remain before deleting anything yourself.
- Recovery checks the journal against a registration stored in your user profile. That identifies the holding folder, but does not authenticate each journal entry. The app is not a security boundary against someone who can edit your files or recovery data, and it cannot fully control concurrent changes by other programs. Automatic recovery after restarting requires an intact journal registered for that folder. If it cannot recover automatically, keep the holding folder and its journal. Match each ID in `payloads` to the original path in the journal and copy the file back without replacing anything. If you cannot verify the match, keep the folder intact and recover from a backup or get help.
- One folder at a time. There are no filters, schedules, or auto-cleaning, on purpose: pick a folder, look at what it found, then decide.
- While a scan or sweep is running, closing the console window stops the app; a sweep that was half done leaves the moved copies in the holding folder, where you can try "Put everything back" after reopening the app and scanning the same folder, if the recovery record is intact.

## Build and test from source

    python -m pip install pytest
    python -m pytest
    python run.py

No third-party packages are needed; it is all the Python standard library.

## License

MIT (see `LICENSE`). Third-party notices for what the exe bundles are in `THIRD-PARTY-NOTICES.txt` in the release zip.
