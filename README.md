# OMB-CloneManager

A Python (Tkinter) GUI replacement for `wow335_setup.bat`. It creates and
manages the linked WoW 3.3.5 clones the batch file used to make, one folder
per account, so multiple clients can run side by side.

## Table of contents

1. [Running](#running)
2. [The renamed-folder problem](#the-renamed-folder-problem)
3. [What a clone contains (same layout as the batch file)](#what-a-clone-contains-same-layout-as-the-batch-file)
4. [Managing clones](#managing-clones)
5. [Undo](#undo)
6. [Building a standalone exe](#building-a-standalone-exe)
7. [Files](#files)
8. [Safety notes](#safety-notes)

![OMB-CloneManager GUI](screenshots/OMB-CloneManager.png)

## Running

```
python clone_manager.py
```

Python 3.9+ on Windows is what it was developed against; only the
standard library is used.

Optionally preselect the live folder:

```
python clone_manager.py --source "D:\Games\MyWoW"
```

## The renamed-folder problem

The batch file hard-codes the live folder as `..\Wow\...`, so renaming that
folder breaks every clone's links. This GUI never assumes a name:

* You browse to the live folder (the one containing `Wow.exe`) — any name
  works. The last folder used is remembered between sessions (saved when
  you browse, create, launch, repair, delete, or close the manager, and
  only for folders still containing `Wow.exe`) and restored on the next
  start; if it has moved or been deleted, the manager falls back to
  auto-detecting candidate folders containing `Wow.exe` next to the script.
* Clones are named `<live folder name><N>` (e.g. live folder `MyWoW` →
  `MyWoW1`, `MyWoW2`, ...), mirroring the batch file's `Wow%1` argument.
* Existing legacy `Wow1`, `Wow2`, ... clones are listed too. If they show
  as “Needs repair” after you renamed the live folder, select one and
  click **Repair selected** to repoint its links at the current folder.

## What a clone contains (same layout as the batch file)

| Clone entry | Kind | Points at |
|---|---|---|
| `Data`, `Interface` | junction (symlink fallback) | live folder's same-named folders |
| `Wow.exe` | hard link | live `Wow.exe` |
| `Battle.net.dll`, `dbghelp.dll`, `DivxDecoder.dll`, `ij15.dll`, `msvcr80.dll`, `Scan.dll`, `unicows.dll` | file link (hard-link fallback) | live DLLs |
| `WTF\Account` | junction (symlink fallback) | live `WTF\Account` |
| `WTF\Config.wtf` | copy | live `WTF\Config.wtf` (edit per clone) |

Links for items missing from the live folder are skipped and reported in
the log instead of being created broken.

> **No administrator rights are needed to create or manage clones.**
> Directory junctions need no privilege at all, so they are created first
> (directory symlinks — which would need admin/Developer Mode — are only
> a fallback if a junction fails), and DLLs fall back to hard links when
> file symlinks are denied. The “Relaunch as administrator” button is
> only there in case your live folder sits somewhere your account cannot
> write to (e.g. a locked-down `C:\Games`).

## Managing clones

* **Create clone(s)** — set a Clone # range (e.g. `1 to 5`) and click
  Create to make several clones at once; setting both ends equal makes a
  single clone. Numbers that already exist are skipped. The whole batch
  is recorded as one operation, so one Undo removes all of it, and if any
  clone in the batch fails the clones made by that click are rolled back.
  Batches are capped at 200 (see `MAX_CLONES_PER_BATCH`). The range starts
  at the next free number, shown as a hint.
* **Repair selected** — for every selected clone (Ctrl+click several):
  recreates missing links and repoints broken/wrong
  ones at the live folder. A real file/folder sitting where a link belongs
  is left alone and reported (remove it manually if it should be a link).
  An existing `Config.wtf` is never overwritten.
* **Delete selected** — removes only the selected clones' links and their
  own files (each clone is its own Undo step).
  Directory links are unlinked, never followed, so the live folder's real
  files cannot be deleted this way. You are asked to confirm, and the
  clone's `Config.wtf` (and any other real files) are backed up first.
* **Open folder** — explorer for the (first) selected clone.
* **Launch selected / Launch all clones** — start clones' `Wow.exe`
  (from inside each clone folder, so its own `WTF\Config.wtf` is used).
  Ctrl+click several rows to pick a subset for “selected”; “all” means
  every discovered clone, in number order. Launches are staggered by the
  “Delay between launches” setting (default 10 s, like
  `launchwow335.bat`'s `timeout` — this old client hangs if started too
  fast); the window stays usable meanwhile, further launch clicks queue
  behind, and **Cancel queued launches** stops the rest. Clones without
  a `Wow.exe` are skipped and logged. **The game is never launched as
  administrator:** if the manager itself is elevated, clones are started
  on a de-elevated token borrowed from Explorer instead of inheriting
  the admin token — and if that de-elevated start fails, the clone is
  skipped (with a log line) rather than started elevated.
* **OpenMultiBoxing detection** — the status bar at the bottom shows
  two things, checked at startup and every few seconds: whether a
  process matching `OpenMultiBoxing*.exe` (e.g.
  `OpenMultiBoxing-v11.7.0.exe`) is running (● Running with name/PID,
  or ○ Not running in red, plus a log warning on change), and next to
  it whether a usable executable was found (✓ Found / ✗ Not found —
  your selected pick, else the sibling next to the manager, else the
  exe the running process was started from, learned via the OS —
  e.g. when you opened OpenMultiBoxing yourself; the executable row
  then reads “Running from: …”). A running process alone also counts
  as found even if its path cannot be read. (The manager's own
  `OMB-CloneManager.exe` is ignored by detection, so it
  never mistakes itself for it.)
  * **Finding the executable** — an `OpenMultiBoxing-v<version>.exe` in
    the same folder as the manager (the script folder, or the built
    exe's folder — the highest version wins) is auto-detected. You can
    also pick a different executable with **Browse...** in the
    “OpenMultiBoxing executable” row; the choice is remembered between
    runs, and **Auto-detect** clears it back to the sibling next to the
    manager. A missing selection falls back to that sibling. The
    manager never asks about starting OpenMultiBoxing at startup —
    that only happens when launching clones (next bullet).
  * **Before launching clones** — if OpenMultiBoxing is not running, the
    manager offers to start the selected/sibling exe (on a de-elevated
    token when the manager itself is elevated, like the clones), then
    waits until it is detected before continuing; declining aborts the
    launch. It is started with the manager's own `TCL_LIBRARY`/
    `TK_LIBRARY` (and `_MEI…` PATH entries from the frozen build)
    stripped from its environment, so OpenMultiBoxing's bundled Tcl/Tk
    loads instead of the manager's — otherwise its Tcl 9.1 core dies
    with “version conflict for package Tcl: have 9.1.0, need exactly
    8.6.9” / “can't find package Tk”. With no usable exe found it falls back to asking you to
    start it manually — OK re-checks detection and continues once it is
    running, Cancel aborts the launch. A custom-named selected exe is
    recognised by detection too.

## Undo

The **Undo last operation** button (or `Ctrl+Z`) reverses the most recent
create, delete, or repair. Undo is a stack: press it repeatedly to walk
backwards operation by operation. Specifically:

* Undo *create* removes the clone (or every clone, for a batch create)
  that was created.
* Undo *delete* recreates the clone, including its backed-up `Config.wtf`.
* Undo *repair* removes the links the repair added and restores the old
  link targets it replaced (including removing a `Config.wtf` the repair
  copied in).

History persists between runs in `clone_manager_history.json` next to the
script, with delete-backups in `clone_manager_backups\`. Delete those
folders/files to start fresh. The last-used live folder, the launch
delay, and any selected OpenMultiBoxing executable are stored in
`clone_manager_settings.json`.

## Building a standalone exe

Double-click **`build_exe.bat`** (needs Python 3.9+ on PATH; it creates a
throwaway `.venv-build` environment and installs PyInstaller there, builds
in a fresh `%TEMP%` folder, and copies the result into `dist\`). Close the
manager before rebuilding so its exe can be replaced. It produces a
single-file, windowed executable:

```
dist\OMB-CloneManager.exe
```

The exe needs no Python install on the machine that runs it. Notes:

* Put the exe in a **writable folder** (e.g. next to your clones): when
  frozen, settings, undo history and delete-backups are stored next to
  the exe instead of next to the script.
* Put `OpenMultiBoxing-v<version>.exe` in that same folder and the
  manager auto-detects it (offering to start it when it is not already
  running); otherwise use the “OpenMultiBoxing executable” **Browse...**
  picker in the manager.
* builds are unsigned, so Windows SmartScreen / antivirus may warn on
  first run.
* For a debug build with a console window (error tracebacks visible),
  remove `--windowed` from the PyInstaller command in `build_exe.bat`.

## Files

* `clone_manager.py` — the GUI and all clone/undo logic.
* `test_clone_manager.py` — core-logic tests (no windows opened):
  `python -m unittest -v test_clone_manager`
* `build_exe.bat` — builds the standalone `dist\OMB-CloneManager.exe`.

## Safety notes

* The live folder itself can never be deleted or “repaired” through the
  GUI; only sibling folders matching `<live name><N>` (or legacy `Wow<N>`)
  are treated as clones.
* If anything fails part-way through creating a clone, the partial folder
  is removed automatically.
* Clones are never started with administrator rights, even when the
  manager was relaunched elevated (see “Launch selected” above).
