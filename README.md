# Duplicate Sweep

Find exact copies of your files and tidy the extras away. Safely.

Free, open source, and it works only on your own computer. Nothing is uploaded anywhere, and Duplicate Sweep itself never deletes anything: extra copies are moved to a holding folder, and one tap puts them back.

## How to use it (Windows)

1. Download `DuplicateSweep-windows.zip` from the Releases page and unzip it.
2. Double-click `DuplicateSweep.exe`. A black console window opens and a page opens in your web browser (served only to your own computer). **Keep the console window open** while you use the page. Close it to quit.
3. Type or paste a folder path (the buttons fill in OneDrive, Documents, Pictures or Downloads for you), then press **Scan this folder**.
4. If it finds extra copies, press **Move the extra copies**. The extras move to a folder called `Duplicate Sweep Holding` inside the folder you picked. Press **Put everything back** to undo.

You can also use it from the command line: `DuplicateSweep.exe scan "C:\path\to\folder"`, then `sweep`, then `undo`, with the same folder path.

## What it does

- Checks the folder you pick **and all its subfolders**, any file type.
- Two files are duplicates only when their **entire contents** are identical, even if the names differ. Same name or same size alone never counts. (Files are first grouped by size, then by a quick check of their first and last bytes, and only the survivors are read in full. In our benchmarks that meant about 20,000 small files in a couple of seconds and a little over a gigabyte per second on a tree of large files; your numbers will depend on your disk.)
- One copy of every group always **stays exactly where it is** (the one with the shortest path). Only the extra copies move, and every copy is re-checked against its content fingerprint right before it moves. If anything in a group changed since the scan, the whole group is left in place.
- Zero-length files, shortcuts (`.lnk`), links and junctions are skipped and never followed. Hard links (two names for the same file) are counted once, never twice. The Recycle Bin, Windows, Program Files, ProgramData and AppData folders are never entered. It refuses to scan a whole drive root (like `C:\`), the Windows or program folders, and network drives.
- Cloud "online-only" placeholder files (OneDrive files you have not downloaded) are skipped, because opening one would download it. Download them first if you want them checked.
- The holding folder keeps the original subfolder layout, so you can see where each copy came from. A name clash gets " (2)" added; nothing is ever overwritten.
- **Put everything back** reads the record the sweep wrote (`_duplicate_sweep_manifest.jsonl`), re-checks every file's size and content fingerprint before moving it, and never overwrites. If something new took a file's old name, the swept copy comes back with " (2)" in its name. Files you put in the holding folder yourself are left there. If anything could not be put back, the app says so plainly and keeps recovery available instead of claiming all is well.
- Runs fully offline. The page you use is served by the app to your own computer only (127.0.0.1), behind a fresh random key each time it starts.

## Limits (please read)

- The app is **not code-signed**. Windows SmartScreen may warn the first time: choose "More info", then "Run anyway", only if you downloaded it from this page. Compare the file's SHA-256 with the one in the release notes (the copy inside the zip only detects a damaged download).
- It finds **exact** copies only. Two photos that look alike, or the same song at different quality, are not duplicates to it, and it will not touch them.
- Local folders on this PC only. It does not talk to OneDrive, Google Drive or any cloud service, and it refuses network drives; scanning a cloud-synced folder only sees the files that are actually downloaded on your PC.
- The "one copy stays" pick is by shortest path, which is not necessarily the copy you would have kept. Everything is reversible, so look in the holding folder before you ever delete it yourself.
- The safety checks trust the record file in the holding folder. Anyone or any program that can write files on your computer can edit or forge that record; the app checks what it can (the record is tied to the folder it was made in, and every file's content is re-verified against it before anything moves), but it cannot protect against other programs changing the same files at the same time.
- One folder at a time. There are no filters, schedules, or auto-cleaning, on purpose: pick a folder, look at what it found, then decide.
- While a scan or sweep is running, closing the console window stops the app; a sweep that was half done leaves the moved copies in the holding folder, where "Put everything back" still finds them (run the app again and scan the same folder).

## Build and test from source

    python -m pip install pytest
    python -m pytest
    python run.py

No third-party packages are needed; it is all the Python standard library.

## License

MIT (see `LICENSE`). Third-party notices for what the exe bundles are in `THIRD-PARTY-NOTICES.txt` in the release zip.
