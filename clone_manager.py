"""OMB-CloneManager.

A small Tkinter GUI that replaces wow335_setup.bat.  Instead of assuming the
live WoW folder is called "Wow", you pick any folder and clones are named
after it (<folder name><N>, e.g. "MyWoW1").  Every create / delete / repair
is recorded in a persistent history stack and can be undone (Ctrl+Z or the
Undo button), including restoring a deleted clone's Config.wtf from a
backup stash.

Run:  python clone_manager.py [--source PATH]
"""
from __future__ import annotations

import argparse
import ctypes
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

EXE_NAME = "Wow.exe"
DLL_NAMES = [
    "Battle.net.dll",
    "dbghelp.dll",
    "DivxDecoder.dll",
    "ij15.dll",
    "msvcr80.dll",
    "Scan.dll",
    "unicows.dll",
]
DIR_LINK_NAMES = ["Data", "Interface"]
CONFIG_REL = "WTF/Config.wtf"
MAX_CLONES_PER_BATCH = 200  # guard against a mistyped range creating 100s
OPENMULTIBOXING_PATTERN = "OpenMultiBoxing*.exe"
# The sibling file shipped next to the manager is versioned like this
# (e.g. OpenMultiBoxing-v11.7.0.exe); discovery also accepts the wider
# pattern above so an unversioned OpenMultiBoxing.exe works too.
OPENMULTIBOXING_SIBLING_PATTERN = "OpenMultiBoxing-v*.exe"
OPENMULTIBOXING_POLL_MS = 3000
OPENMULTIBOXING_START_WAIT_SECONDS = 15
# Our own standalone exe must never count as OpenMultiBoxing itself
# (nor any other manager instance).  The pre-rename name is kept so a
# leftover old exe is still recognised; it is the old name that
# actually matches the glob above.
SELF_PROCESS_NAMES = {"omb-clonemanager.exe",
                      "openmultiboxingclonemanager.exe"}

def _application_dir():
    """Folder holding settings/history/backups.

    When frozen to a standalone exe (PyInstaller), __file__ points into
    the temp extraction folder, so use the exe's own folder instead -
    state files must survive (and sit next to) the exe.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


APP_DIR = _application_dir()
HISTORY_FILE = APP_DIR / "clone_manager_history.json"
BACKUP_DIR = APP_DIR / "clone_manager_backups"
SETTINGS_FILE = APP_DIR / "clone_manager_settings.json"


def _noop(message):
    pass


# --------------------------------------------------------------------------
# Link helpers (Windows junctions are reparse points but are not reported
# by os.path.islink on Python < 3.12, hence the attribute check).
# --------------------------------------------------------------------------

def is_reparse_point(path):
    if os.name != "nt":
        return False
    try:
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
    except Exception:
        return False
    if attrs == 0xFFFFFFFF:
        return False
    return bool(attrs & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT


def is_link_like(path):
    path = Path(path)
    if os.path.islink(path):
        return True
    is_junction = getattr(path, "is_junction", None)
    if callable(is_junction):
        try:
            if is_junction():
                return True
        except OSError:
            pass
    return is_reparse_point(path)


def lexists(path):
    return os.path.lexists(str(path))


def raw_link_target(path):
    """Best-effort raw target of a symlink/junction, for undo bookkeeping."""
    path = Path(path)
    if os.path.islink(path):
        try:
            return os.readlink(path)
        except OSError:
            pass
    return str(Path(os.path.realpath(path)))


def _unlink_link(path):
    path = Path(path)
    try:
        os.unlink(path)
    except OSError:
        os.rmdir(path)  # directory symlink/junction on Windows


def safe_remove_tree(path):
    """Delete a clone tree without ever following directory links.

    Linked folders (Data, Interface, WTF\\Account, ...) are unlinked, never
    recursed into, so the live folder's real files cannot be deleted here.
    """
    path = Path(path)
    if is_link_like(path):
        _unlink_link(path)
        return
    if not path.is_dir():
        if lexists(path):
            os.unlink(path)
        return
    for entry in sorted(os.scandir(path), key=lambda e: e.name.lower()):
        entry_path = Path(entry.path)
        if is_link_like(entry_path):
            _unlink_link(entry_path)
        elif entry.is_dir(follow_symlinks=False):
            safe_remove_tree(entry_path)
        else:
            os.unlink(entry_path)
    os.rmdir(path)


def _iter_regular_files(root):
    stack = [Path(root)]
    found = []
    while stack:
        current = stack.pop()
        for entry in os.scandir(current):
            entry_path = Path(entry.path)
            if is_link_like(entry_path):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry_path)
            elif entry.is_file(follow_symlinks=False):
                found.append(entry_path)
    return sorted(found, key=lambda p: str(p).lower())


# --------------------------------------------------------------------------
# Clone description
# --------------------------------------------------------------------------

@dataclass
class LinkSpec:
    rel: str          # posix-style path inside a clone, e.g. "WTF/Account"
    source_rel: str   # path inside the live folder
    kind: str         # "dir" | "file" | "hardlink" | "copy"

    def rel_path(self, base):
        return Path(base).joinpath(*self.rel.split("/"))

    def source_path(self, source):
        return Path(source).joinpath(*self.source_rel.split("/"))


def expected_specs():
    specs = [LinkSpec(name, name, "dir") for name in DIR_LINK_NAMES]
    specs.append(LinkSpec(EXE_NAME, EXE_NAME, "hardlink"))
    specs += [LinkSpec(name, name, "file") for name in DLL_NAMES]
    specs.append(LinkSpec("WTF/Account", "WTF/Account", "dir"))
    specs.append(LinkSpec(CONFIG_REL, CONFIG_REL, "copy"))
    return specs


def usable_specs(source):
    """Specs whose target actually exists in the live folder."""
    source = Path(source)
    specs, skipped = [], []
    for spec in expected_specs():
        (specs if spec.source_path(source).exists() else skipped).append(spec)
    return specs, skipped


def _junction(link_path, target_path):
    try:
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True, text=True,
        )
    except OSError:
        return False  # no cmd.exe (non-Windows); caller falls back
    return result.returncode == 0


def create_one_link(spec, source, clone, log=_noop):
    """Create a single link/copy inside clone. Returns how it was made."""
    source = Path(source)
    clone = Path(clone)
    target = spec.source_path(source)
    link = spec.rel_path(clone)
    link.parent.mkdir(parents=True, exist_ok=True)

    if spec.kind == "copy":
        shutil.copy2(target, link)
        return "copy"

    rel_target = os.path.relpath(str(target), str(link.parent))
    if spec.kind == "dir":
        # Junctions first: they need no admin rights or Developer Mode,
        # so manipulating clones never requires elevating this app.
        # (Directory symlinks are only a fallback where junctions fail.)
        if os.name == "nt" and _junction(link, target):
            return "junction"
        try:
            os.symlink(rel_target, str(link), target_is_directory=True)
            return "symlink"
        except OSError as exc:
            log("  %s: junction and symlink both failed (%s)"
                % (spec.rel, exc))
            raise
    if spec.kind == "file":
        try:
            os.symlink(rel_target, str(link))
            return "symlink"
        except OSError as exc:
            os.link(str(target), str(link))  # hard link needs no privilege
            log("  %s: symlink failed (%s); used a hard link instead"
                % (spec.rel, exc))
            return "hardlink"
    if spec.kind == "hardlink":
        try:
            os.link(str(target), str(link))
            return "hardlink"
        except OSError:
            try:
                os.symlink(rel_target, str(link))
                return "symlink"
            except OSError:
                shutil.copy2(target, link)
                log("  %s: could not link; copied instead (will not "
                    "auto-update)" % spec.rel)
                return "copy"
    raise ValueError("unknown link kind: %r" % spec.kind)


def link_status(spec, source, clone):
    """Return 'ok' | 'missing' | 'broken' | 'wrong' | 'conflict'."""
    link = spec.rel_path(clone)
    target = spec.source_path(source)
    if not lexists(link):
        return "missing"
    if is_link_like(link):
        if not link.exists():  # follows the link; False means dangling
            return "broken"
        if Path(os.path.realpath(link)) == Path(os.path.realpath(target)):
            return "ok"
        return "wrong"
    if spec.kind == "copy":
        return "ok" if link.is_file() else "conflict"
    if spec.kind == "dir":
        return "conflict"  # a real folder sits where a link belongs
    # file / hardlink expected, but a regular file is there
    if link.is_file():
        try:
            if os.path.samefile(link, target):
                return "ok"  # hard link (symlink-fallback clones land here)
        except OSError:
            pass
        return "wrong"
    return "conflict"


@dataclass
class CloneInfo:
    path: Path
    number: int
    legacy: bool = False  # matched Wow<N> while the source has another name


@dataclass
class CloneStatus:
    info: CloneInfo
    total: int
    ok: int
    missing: list = field(default_factory=list)
    broken: list = field(default_factory=list)
    wrong: list = field(default_factory=list)
    conflict: list = field(default_factory=list)
    skipped_source: list = field(default_factory=list)

    @property
    def complete(self):
        return self.total > 0 and self.ok == self.total

    @property
    def config_exists(self):
        cfg = self.info.path.joinpath(*CONFIG_REL.split("/"))
        return cfg.is_file() and not is_link_like(cfg)


def clone_status(source, info):
    specs, skipped = usable_specs(source)
    status = CloneStatus(info=info, total=len(specs), ok=0,
                         skipped_source=[s.rel for s in skipped])
    for spec in specs:
        state = link_status(spec, source, info.path)
        if state == "ok":
            status.ok += 1
        else:
            getattr(status, state).append(spec.rel)
    return status


def clone_patterns(source):
    source = Path(source)
    pattern = re.compile(r"^%s(\d+)$" % re.escape(source.name), re.IGNORECASE)
    legacy = None
    if source.name.lower() != "wow":
        legacy = re.compile(r"^wow(\d+)$", re.IGNORECASE)
    return pattern, legacy


def discover_clones(source):
    """Sibling folders named <source><N> (plus legacy Wow<N> clones)."""
    source = Path(source)
    parent = source.parent
    if not parent.is_dir():
        return []
    pattern, legacy = clone_patterns(source)
    found = []
    for child in parent.iterdir():
        if not child.is_dir() or is_link_like(child):
            continue
        match = pattern.match(child.name)
        is_legacy = False
        if not match and legacy:
            match = legacy.match(child.name)
            is_legacy = bool(match)
        if match:
            found.append(CloneInfo(path=child, number=int(match.group(1)),
                                   legacy=is_legacy))
    return sorted(found, key=lambda c: (c.number, c.path.name.lower()))


def next_free_number(source):
    used = {info.number for info in discover_clones(source)}
    number = 1
    while number in used:
        number += 1
    return number


def validate_source(source):
    """Return (wow_exe_ok, [(label, exists, required), ...])."""
    source = Path(source)
    checks = [(EXE_NAME, (source / EXE_NAME).is_file(), True)]
    for name in DIR_LINK_NAMES:
        checks.append((name, (source / name).is_dir(), False))
    for name in DLL_NAMES:
        checks.append((name, (source / name).is_file(), False))
    checks.append(("WTF\\Account",
                   (source / "WTF" / "Account").is_dir(), False))
    checks.append(("WTF\\Config.wtf",
                   (source / "WTF" / "Config.wtf").is_file(), False))
    return checks[0][1], checks


def check_clone_path(source, clone):
    """Refuse anything that is not a plausible sibling clone of source."""
    source, clone = Path(source), Path(clone)
    if clone.resolve() == source.resolve():
        raise ValueError("That is the live folder itself; refusing.")
    if clone.parent.resolve() != source.parent.resolve():
        raise ValueError("Clone must sit next to the live folder: %s" % clone)
    pattern, legacy = clone_patterns(source)
    if not (pattern.match(clone.name) or (legacy and legacy.match(clone.name))):
        raise ValueError(
            "%s does not look like a clone of %s (expected %s<N>)."
            % (clone.name, source.name, source.name))


def stash_nonlink_files(clone, source, stash_dir):
    """Copy a clone's real (non-link) files aside so delete can be undone."""
    clone, source, stash_dir = Path(clone), Path(source), Path(stash_dir)
    stash_dir.mkdir(parents=True, exist_ok=True)
    stashed = []
    for file_path in _iter_regular_files(clone):
        rel = file_path.relative_to(clone)
        counterpart = source / rel
        try:
            if counterpart.exists() and os.path.samefile(file_path, counterpart):
                continue  # hard-linked to the live file; recreatable
        except OSError:
            pass
        destination = stash_dir / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file_path, destination)
        stashed.append(rel.as_posix())
    return stashed


def restore_stashed_files(stash_dir, clone):
    stash_dir, clone = Path(stash_dir), Path(clone)
    for file_path in _iter_regular_files(stash_dir):
        rel = file_path.relative_to(stash_dir)
        destination = clone / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file_path, destination)


# --------------------------------------------------------------------------
# Persistent undo history
# --------------------------------------------------------------------------

@dataclass
class HistoryEntry:
    id: str
    op: str                      # "create" | "delete" | "repair"
    description: str
    source: str
    clone_name: str
    clone_path: str
    created_links: list = field(default_factory=list)   # create
    clone_paths: list = field(default_factory=list)     # create (batch: all)
    created_config: bool = False                        # create / repair
    added_links: list = field(default_factory=list)     # repair
    replaced_links: list = field(default_factory=list)  # repair: dicts
    stashed_files: list = field(default_factory=list)   # delete
    backup_dir: str = None                              # delete
    skipped: list = field(default_factory=list)
    timestamp: str = ""


class HistoryStore:
    def __init__(self, directory=APP_DIR):
        directory = Path(directory)
        self.file = directory / HISTORY_FILE.name
        self.backup_root = directory / BACKUP_DIR.name
        self.entries = []
        self.load()

    def load(self):
        try:
            raw = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        known = {f.name for f in fields(HistoryEntry)}
        for item in raw if isinstance(raw, list) else []:
            if isinstance(item, dict):
                try:
                    self.entries.append(HistoryEntry(
                        **{k: v for k, v in item.items() if k in known}))
                except TypeError:
                    pass  # incomplete/hand-edited entry; skip it
        # Entries whose constructor needs required fields are filtered above;
        # drop anything still incomplete.
        self.entries = [e for e in self.entries
                        if e.id and e.op and e.clone_path]

    def save(self):
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            self.file.write_text(
                json.dumps([asdict(e) for e in self.entries], indent=2),
                encoding="utf-8")
        except OSError:
            pass

    def push(self, entry):
        entry.timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
        self.entries.append(entry)
        self.save()

    def peek(self):
        return self.entries[-1] if self.entries else None

    def pop(self):
        entry = self.entries.pop()
        self.save()
        return entry

    def stash_dir_for(self, entry):
        if not entry.backup_dir:
            return None
        return self.backup_root / entry.backup_dir

    def discard_stash(self, entry):
        stash = self.stash_dir_for(entry)
        if stash is not None and stash.is_dir():
            shutil.rmtree(stash, ignore_errors=True)


def _entry(op, description, source, clone, **kwargs):
    return HistoryEntry(
        id=uuid.uuid4().hex[:12], op=op, description=description,
        source=str(Path(source)), clone_name=Path(clone).name,
        clone_path=str(Path(clone)), **kwargs)


# --------------------------------------------------------------------------
# Operations (each returns its HistoryEntry, or None for a no-op repair)
# --------------------------------------------------------------------------

def _require_live_source(source):
    ok, _ = validate_source(source)
    if not ok:
        raise ValueError("No %s in %s - pick the live WoW folder first."
                         % (EXE_NAME, source))


def _create_clone_dir(source, number, log=_noop):
    """Create one clone folder (no history). Returns (clone, created, skipped).

    On any failure the partial folder is removed before re-raising.
    """
    source = Path(source)
    clone = source.parent / ("%s%d" % (source.name, number))
    siblings = {p.name.lower() for p in source.parent.iterdir()} \
        if source.parent.is_dir() else set()
    if clone.name.lower() in siblings:
        raise FileExistsError("%s already exists - repair it instead." % clone)

    specs, skipped = usable_specs(source)
    created = []
    try:
        clone.mkdir()
        (clone / "WTF").mkdir()
        for spec in specs:
            if spec.kind == "copy":
                continue
            create_one_link(spec, source, clone, log)
            created.append(spec.rel)
        for spec in specs:
            if spec.kind == "copy":
                create_one_link(spec, source, clone, log)
                created.append(spec.rel)
    except Exception:
        safe_remove_tree(clone)  # never leave a half-made clone behind
        raise
    return clone, created, [s.rel for s in skipped]


def create_clone(source, number, history=None, log=_noop):
    source = Path(source)
    if not isinstance(number, int) or number < 1:
        raise ValueError("Clone number must be a positive whole number.")
    _require_live_source(source)
    clone, created, skipped = _create_clone_dir(source, number, log)
    entry = _entry("create", "Create clone %s" % clone.name, source, clone,
                   created_links=created, clone_paths=[str(clone)],
                   created_config=CONFIG_REL in created, skipped=skipped)
    if skipped:
        log("Skipped (not in live folder): %s" % ", ".join(skipped))
    if history is not None:
        history.push(entry)
    log("Created %s (%d links)" % (clone, len(created)))
    return entry


def create_clones(source, numbers, history=None, log=_noop):
    """Create several clones as ONE undoable operation.

    Numbers that already exist are skipped (and logged).  If creating any
    clone fails, clones already made by this call are rolled back and no
    history entry is pushed.  Returns the HistoryEntry, or None when every
    requested clone already existed.
    """
    source = Path(source)
    try:
        requested = list(numbers)
    except TypeError:
        raise ValueError("Clone numbers must be an iterable of whole numbers.")
    if any(not isinstance(n, int) or n < 1 for n in requested):
        raise ValueError("Clone numbers must be positive whole numbers.")
    todo_numbers = sorted(set(requested))
    if not todo_numbers:
        raise ValueError("No clone numbers given.")
    if len(todo_numbers) > MAX_CLONES_PER_BATCH:
        raise ValueError("Refusing to create %d clones at once (max %d). "
                         "Split the range into smaller batches."
                         % (len(todo_numbers), MAX_CLONES_PER_BATCH))
    _require_live_source(source)

    siblings = {p.name.lower() for p in source.parent.iterdir()} \
        if source.parent.is_dir() else set()
    to_create, already = [], []
    for number in todo_numbers:
        name = "%s%d" % (source.name, number)
        (already if name.lower() in siblings else to_create).append(
            Path(source.parent / name))
    for path in already:
        log("Skipped %s: already exists" % path.name)
    if not to_create:
        log("Nothing to create: every requested clone already exists.")
        return None

    made, created_links, skipped_specs, made_config = [], [], [], False
    try:
        for clone_path in to_create:
            number = int(clone_path.name[len(source.name):])
            clone, created, skipped = _create_clone_dir(source, number, log)
            made.append(clone)
            created_links += ["%s/%s" % (clone.name, rel) for rel in created]
            made_config = made_config or CONFIG_REL in created
            for rel in skipped:
                if rel not in skipped_specs:
                    skipped_specs.append(rel)
    except Exception:
        for clone in made:  # all-or-nothing: roll the batch back
            safe_remove_tree(clone)
        log("Batch create failed; rolled back %d clone(s) made by this call."
            % len(made))
        raise

    if skipped_specs:
        log("Skipped (not in live folder): %s" % ", ".join(skipped_specs))
    names = ", ".join(c.name for c in made)
    entry = _entry("create", "Create clones %s" % names, source, made[0],
                   created_links=created_links,
                   clone_paths=[str(c) for c in made],
                   created_config=made_config,
                   skipped=[c.name for c in already])
    if history is not None:
        history.push(entry)
    log("Created %d clone(s): %s" % (len(made), names))
    return entry


def delete_clone(source, clone, history=None, log=_noop):
    source, clone = Path(source), Path(clone)
    check_clone_path(source, clone)
    if not clone.is_dir():
        raise ValueError("Clone folder is gone: %s" % clone)

    entry = _entry("delete", "Delete clone %s" % clone.name, source, clone)
    stash_dir = None
    if history is not None:
        stash_dir = history.backup_root / entry.id
        entry.backup_dir = entry.id
        entry.stashed_files = stash_nonlink_files(clone, source, stash_dir)
    try:
        safe_remove_tree(clone)
    except Exception:
        if stash_dir is not None:
            shutil.rmtree(stash_dir, ignore_errors=True)
        raise
    if history is not None:
        history.push(entry)
    log("Deleted %s%s" % (clone, " (backed up %s for Undo)"
                          % ", ".join(entry.stashed_files)
                          if entry.stashed_files else ""))
    return entry


def repair_clone(source, clone, history=None, log=_noop):
    source, clone = Path(source), Path(clone)
    check_clone_path(source, clone)
    if not clone.is_dir():
        raise ValueError("Clone folder is gone: %s" % clone)
    ok, _ = validate_source(source)
    if not ok:
        raise ValueError("No %s in %s." % (EXE_NAME, source))

    specs, _skipped = usable_specs(source)
    added, replaced, conflicts = [], [], []
    for spec in specs:
        state = link_status(spec, source, clone)
        if state == "ok":
            continue
        link = spec.rel_path(clone)
        if state == "missing":
            create_one_link(spec, source, clone, log)
            added.append(spec.rel)
        elif state in ("broken", "wrong") and is_link_like(link):
            old_target = raw_link_target(link)
            _unlink_link(link)
            try:
                create_one_link(spec, source, clone, log)
            except Exception:
                try:
                    if spec.kind == "dir":
                        os.symlink(old_target, str(link),
                                   target_is_directory=True)
                    else:
                        os.symlink(old_target, str(link))
                except OSError:
                    pass
                raise
            replaced.append({"rel": spec.rel, "old_target": old_target,
                             "kind": spec.kind})
            log("Repointed %s -> %s"
                % (spec.rel, spec.source_path(source)))
        else:
            conflicts.append(spec.rel)
            log("Skipped %s: a real file/folder is in the way (%s); "
                "remove it manually if it should be a link."
                % (spec.rel, state))

    if conflicts:
        log("Repair conflicts for %s: %s" % (clone.name, ", ".join(conflicts)))
    if not added and not replaced:
        log("%s needs no repair." % clone.name)
        return None

    entry = _entry("repair", "Repair clone %s" % clone.name, source, clone,
                   added_links=added, replaced_links=replaced,
                   created_config=CONFIG_REL in added, skipped=conflicts)
    if history is not None:
        history.push(entry)
    log("Repaired %s: added %s, repointed %s"
        % (clone.name, added or "-", [r["rel"] for r in replaced] or "-"))
    return entry


def partition_launchable(clones):
    """Split clone paths into (has Wow.exe, missing Wow.exe), order kept."""
    ready, missing = [], []
    for clone in clones:
        clone = Path(clone)
        (ready if (clone / EXE_NAME).exists() else missing).append(clone)
    return ready, missing


class _StartupInfoW(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32), ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p), ("lpTitle", ctypes.c_wchar_p),
        ("dwX", ctypes.c_uint32), ("dwY", ctypes.c_uint32),
        ("dwXSize", ctypes.c_uint32), ("dwYSize", ctypes.c_uint32),
        ("dwXCountChars", ctypes.c_uint32), ("dwYCountChars", ctypes.c_uint32),
        ("dwFillAttribute", ctypes.c_uint32), ("dwFlags", ctypes.c_uint32),
        ("wShowWindow", ctypes.c_uint16), ("cbReserved2", ctypes.c_uint16),
        ("lpReserved2", ctypes.c_void_p), ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p), ("hStdError", ctypes.c_void_p),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p), ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_uint32), ("dwThreadId", ctypes.c_uint32),
    ]


class _Luid(ctypes.Structure):
    _fields_ = [("LowPart", ctypes.c_uint32), ("HighPart", ctypes.c_long)]


class _LuidAndAttributes(ctypes.Structure):
    _fields_ = [("Luid", _Luid), ("Attributes", ctypes.c_uint32)]


class _TokenPrivileges(ctypes.Structure):
    _fields_ = [("PrivilegeCount", ctypes.c_uint32),
                ("Privileges", _LuidAndAttributes)]


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32), ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", ctypes.c_uint32), ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32), ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32), ("szExeFile", ctypes.c_wchar * 260),
    ]


def _win32_error(message):
    code = ctypes.get_last_error()
    return OSError(code, "%s (Win32 error %d: %s)"
                   % (message, code, ctypes.FormatError(code)))


def _find_explorer_pid(kernel32):
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        raise _win32_error("Could not enumerate processes")
    try:
        def session_of(pid):
            sid = ctypes.c_uint32()
            if kernel32.ProcessIdToSessionId(pid, ctypes.byref(sid)):
                return sid.value
            return None

        own_session = session_of(kernel32.GetCurrentProcessId())
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(entry)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise _win32_error("Could not read the process list")
        first_explorer = None
        while True:
            if entry.szExeFile.lower() == "explorer.exe":
                if first_explorer is None:
                    first_explorer = entry.th32ProcessID
                if own_session is None \
                        or session_of(entry.th32ProcessID) == own_session:
                    return entry.th32ProcessID
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
        if first_explorer is not None:
            return first_explorer
        raise OSError("explorer.exe not found; cannot borrow an unelevated token")
    finally:
        kernel32.CloseHandle(snapshot)


def matching_processes(processes, pattern=OPENMULTIBOXING_PATTERN,
                       exclude_pids=()):
    """(pid, name) pairs whose exe name matches pattern (case-insensitive glob).

    The manager's own process (exclude_pids) and any process running
    under this manager's own exe name are never counted - pre-rename
    standalone builds were called OpenMultiBoxingCloneManager.exe,
    which the glob would otherwise match, making detection
    permanently report "running".
    """
    wanted = pattern.lower()
    excluded = set(exclude_pids)
    return sorted(
        ((pid, name) for pid, name in processes
         if pid not in excluded
         and str(name).lower() not in SELF_PROCESS_NAMES
         and fnmatch.fnmatchcase(str(name).lower(), wanted)),
        key=lambda item: item[0])


def _enumerate_processes():
    """Snapshot of running processes as (pid, exe_name) pairs."""
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        kernel32.CreateToolhelp32Snapshot.argtypes = [
            ctypes.c_uint32, ctypes.c_uint32]
        kernel32.Process32FirstW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W)]
        kernel32.Process32NextW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)
        if not snapshot or snapshot == ctypes.c_void_p(-1).value:
            raise _win32_error("Could not enumerate processes")
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(entry)
            if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                return []
            processes = []
            while True:
                processes.append((entry.th32ProcessID, entry.szExeFile))
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
            return processes
        finally:
            kernel32.CloseHandle(snapshot)
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    processes = []
    for child in proc.iterdir():
        if not child.name.isdigit():
            continue
        try:
            name = (child / "comm").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        processes.append((int(child.name), name.strip()))
    return processes


def detect_openmultiboxing(pattern=OPENMULTIBOXING_PATTERN, also_names=()):
    """Running OpenMultiBoxing processes as (pid, exe_name) pairs.

    also_names names additional exe basenames to count (exact,
    case-insensitive) - used for a user-selected executable whose name
    does not match the usual OpenMultiBoxing*.exe pattern.
    """
    processes = _enumerate_processes()
    found = matching_processes(processes, pattern,
                               exclude_pids={os.getpid()})
    wanted = {str(name).lower() for name in also_names if name}
    if wanted:
        seen = {pid for pid, _name in found}
        found += [(pid, name) for pid, name in processes
                  if pid != os.getpid() and pid not in seen
                  and str(name).lower() not in SELF_PROCESS_NAMES
                  and str(name).lower() in wanted]
        found.sort(key=lambda item: item[0])
    return found


def _openmultiboxing_version_key(path):
    """Numeric components of an exe name, e.g. v11.7.0 -> (11, 7, 0)."""
    return tuple(int(n) for n in re.findall(r"\d+", Path(path).stem))


def _is_own_executable(path):
    """True when path is this manager's own running executable."""
    try:
        return Path(path).resolve() == Path(sys.executable).resolve()
    except (OSError, RuntimeError, ValueError):
        return False


def _is_openmultiboxing_candidate(path):
    path = Path(path)
    return (path.is_file()
            and path.name.lower() not in SELF_PROCESS_NAMES
            and fnmatch.fnmatchcase(path.name.lower(),
                                    OPENMULTIBOXING_PATTERN.lower())
            and not _is_own_executable(path))


def sibling_openmultiboxing_candidates(folder=None):
    """OpenMultiBoxing exes sitting next to the manager, best first.

    "Best" is the highest version in the file name (v11.7.0 beats
    v11.6.0), then the most recently modified.  The manager's own exe
    (OMB-CloneManager.exe when frozen) is never a candidate.
    """
    folder = APP_DIR if folder is None else Path(folder)
    if not folder.is_dir():
        return []

    def mtime(path):
        try:
            return path.stat().st_mtime
        except OSError:
            return 0

    candidates = [p for p in folder.iterdir()
                  if _is_openmultiboxing_candidate(p)]
    return sorted(
        candidates,
        key=lambda p: (_openmultiboxing_version_key(p), mtime(p),
                       p.name.lower()),
        reverse=True)


def find_sibling_openmultiboxing(folder=None):
    """The sibling OpenMultiBoxing exe to offer/start, or None."""
    candidates = sibling_openmultiboxing_candidates(folder)
    return candidates[0] if candidates else None


def _is_usable_exe_file(path):
    """An existing file that is not this manager's own executable."""
    if path is None:
        return False
    path = Path(path)
    return (path.is_file()
            and path.name.lower() not in SELF_PROCESS_NAMES
            and not _is_own_executable(path))


def resolve_openmultiboxing_executable(configured=None, folder=None,
                                       log=_noop, running_exe=None):
    """Exe to use: selection if usable, else sibling, else running exe.

    A configured path only has to be an existing file that is not this
    manager itself - it is not required to match the OpenMultiBoxing*
    name pattern.  A missing/invalid selection falls back to the
    auto-detected sibling next to the manager, then to the executable
    a running OpenMultiBoxing process was started from (running_exe):
    someone who opened OpenMultiBoxing themselves from elsewhere
    still proves where its executable lives.
    """
    if configured is not None and str(configured).strip():
        chosen = Path(str(configured).strip()).expanduser()
        if _is_usable_exe_file(chosen):
            return chosen
        sibling = find_sibling_openmultiboxing(folder)
        if sibling is not None:
            log("Selected OpenMultiBoxing executable not found (%s); "
                "using sibling %s instead." % (chosen, sibling))
            return sibling
        if _is_usable_exe_file(running_exe):
            log("Selected OpenMultiBoxing executable not found (%s); "
                "using running %s instead." % (chosen, running_exe))
            return Path(running_exe)
        log("Selected OpenMultiBoxing executable not found: %s"
            % chosen)
        return None
    sibling = find_sibling_openmultiboxing(folder)
    if sibling is not None:
        return sibling
    if _is_usable_exe_file(running_exe):
        return Path(running_exe)
    return None


def process_image_path(pid):
    """Full executable path of a running process, or None if unavailable.

    Process enumeration only yields exe names; this asks the OS for
    the image path (QueryFullProcessImageNameW on Windows, /proc on
    POSIX).  Returns None when access is denied or the pid is gone.
    """
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool,
                                         ctypes.c_uint32]
        kernel32.QueryFullProcessImageNameW.restype = ctypes.c_bool
        kernel32.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_wchar_p,
            ctypes.POINTER(ctypes.c_ulong)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        # PROCESS_QUERY_LIMITED_INFORMATION
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            size = ctypes.c_ulong(32768)
            buffer = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(
                    handle, 0, buffer, ctypes.byref(size)):
                return Path(buffer.value)
            return None
        finally:
            kernel32.CloseHandle(handle)
    try:
        proc_exe = Path("/proc") / str(int(pid)) / "exe"
        if proc_exe.exists():
            return Path(os.path.realpath(str(proc_exe)))
    except (OSError, ValueError):
        pass
    return None


def running_openmultiboxing_executable(processes=None):
    """Exe path a running OpenMultiBoxing process was started from.

    processes defaults to a fresh detection; pass the last detection
    result to avoid re-enumerating.  None when nothing is running or
    no image path could be read.
    """
    if processes is None:
        try:
            processes = detect_openmultiboxing()
        except Exception:
            return None
    for pid, _name in processes or []:
        path = process_image_path(pid)
        if _is_usable_exe_file(path):
            return Path(path)
    return None


def _set_privilege(advapi32, kernel32, name, enabled):
    """Enable/disable one privilege in the current process token.

    Returns True when the privilege is held and adjusted.  Returns False
    when the token does not hold it at all (ERROR_NOT_ALL_ASSIGNED) -
    callers may still try their operation, which may then fail with
    ERROR_PRIVILEGE_NOT_HELD.  Raises OSError on other failures.
    """
    token = ctypes.c_void_p()
    # TOKEN_ADJUST_PRIVILEGES | TOKEN_QUERY
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(),
                                     0x0020 | 0x0008, ctypes.byref(token)):
        raise _win32_error("Could not open own token to adjust %s" % name)
    try:
        luid = _Luid()
        if not advapi32.LookupPrivilegeValueW(None, name, ctypes.byref(luid)):
            raise _win32_error("Could not look up %s" % name)
        privileges = _TokenPrivileges()
        privileges.PrivilegeCount = 1
        privileges.Privileges.Luid = luid
        privileges.Privileges.Attributes = 0x2 if enabled else 0  # SE_PRIVILEGE_ENABLED
        if not advapi32.AdjustTokenPrivileges(token, False,
                                               ctypes.byref(privileges),
                                               0, None, None):
            raise _win32_error("Could not adjust %s" % name)
        code = ctypes.get_last_error()
        if code == 1300:  # ERROR_NOT_ALL_ASSIGNED: token doesn't hold it
            return False
        if code != 0:
            raise _win32_error("Adjusting %s failed" % name)
        return True
    finally:
        kernel32.CloseHandle(token)


# Environment variables a frozen (PyInstaller) manager carries for its
# OWN bundled Tcl/Tk: the pyi_rth__tkinter runtime hook sets
# TCL_LIBRARY=<manager _MEI...>/_tcl_data and TK_LIBRARY=.../_tk_data
# (Tcl/Tk 8.6) in this process's environment. A child Tcl/Tk program
# such as OpenMultiBoxing (bundled Tcl 9.1, zipfs-packaged) must not
# inherit them: its Tcl core would source the manager's Tcl 8.6
# init.tcl and die with "version conflict for package Tcl: have 9.1.0,
# need exactly 8.6.9", or fail with "can't find package Tk". Strip them
# (and any _MEI extraction dirs on PATH) from every child we start
# this way; the child then falls back to its own bundled Tcl/Tk,
# exactly as when launched from Explorer/the shortcut.
_CHILD_ENV_STRIP = {"TCL_LIBRARY", "TK_LIBRARY", "TCLLIBPATH",
                    "PYTHONHOME", "PYTHONPATH"}


def _is_mei_path(entry):
    parts = re.split(r"[\\/]+", str(entry).strip().strip('"'))
    return any(part.upper().startswith("_MEI") for part in parts)


def _clean_child_env(source=None):
    """os.environ copy safe to hand to a Tcl/Tk (or foreign) child."""
    env = dict(os.environ if source is None else source)
    for key in list(env):
        if key.upper() in _CHILD_ENV_STRIP:
            del env[key]
    path = env.get("PATH")
    if path:
        kept = [entry for entry in path.split(os.pathsep)
                if entry and not _is_mei_path(entry)]
        if kept:
            env["PATH"] = os.pathsep.join(kept)
        else:
            del env["PATH"]
    return env


def _environment_block_text(env):
    """lpEnvironment block text: NAME=value NUL-separated, double NUL."""
    nul = chr(0)
    return "".join("%s=%s%s" % (k, v, nul) for k, v in env.items()) + nul


def _unicode_environment_block(env):
    """ctypes buffer holding _environment_block_text(env) as wide chars."""
    text = _environment_block_text(env)
    buffer = ctypes.create_unicode_buffer(len(text) + 1)
    raw = text.encode("utf-16-le")
    ctypes.memmove(buffer, raw, len(raw))
    return buffer


def _launch_via_explorer_token(exe, cwd):
    """Start exe with a standard (medium-integrity) token from Explorer.

    Used when this manager itself is elevated: a normal child would
    inherit the administrator token, and the game must NOT run elevated.
    Returns the new process id.  Raises OSError on failure - callers must
    not fall back to launching elevated.
    """
    if os.name != "nt":
        raise OSError("Unelevated launch is only available on Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
    kernel32.Process32FirstW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.Process32NextW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W)]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool,
                                     ctypes.c_uint32]
    kernel32.GetCurrentProcessId.restype = ctypes.c_uint32
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.GetCurrentProcess.argtypes = []
    advapi32.LookupPrivilegeValueW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.POINTER(_Luid)]
    advapi32.AdjustTokenPrivileges.argtypes = [
        ctypes.c_void_p, ctypes.c_bool, ctypes.POINTER(_TokenPrivileges),
        ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
    kernel32.ProcessIdToSessionId.argtypes = [
        ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32)]
    advapi32.OpenProcessToken.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.DuplicateTokenEx.argtypes = [
        ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int,
        ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    userenv = None
    try:
        # CreateEnvironmentBlock lives in userenv.dll, not advapi32.
        userenv = ctypes.WinDLL("userenv", use_last_error=True)
        userenv.CreateEnvironmentBlock.argtypes = [
            ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.c_bool]
        userenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
    except (OSError, AttributeError):
        userenv = None  # environment block is optional
    kernel32.CreateProcessAsUserW.restype = ctypes.c_bool
    kernel32.CreateProcessAsUserW.argtypes = [
        ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_bool, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_wchar_p, ctypes.POINTER(_StartupInfoW),
        ctypes.POINTER(_ProcessInformation)]

    explorer_pid = _find_explorer_pid(kernel32)
    # PROCESS_QUERY_INFORMATION | PROCESS_QUERY_LIMITED_INFORMATION
    # (OpenProcessToken needs query access on the process handle)
    process = kernel32.OpenProcess(0x0400 | 0x1000, False, explorer_pid)
    if not process:
        raise _win32_error("Could not open the Explorer process")
    token = primary = environment = None
    environment_ok = False
    try:
        token = ctypes.c_void_p()
        # TOKEN_DUPLICATE | TOKEN_QUERY (TOKEN_ASSIGN_PRIMARY is
        # privilege-gated and not needed to duplicate the token)
        if not advapi32.OpenProcessToken(process, 0x0002 | 0x0008,
                                         ctypes.byref(token)):
            raise _win32_error("Could not open the Explorer token")
        primary = ctypes.c_void_p()
        # TOKEN_ALL_ACCESS, SecurityImpersonation, TokenPrimary
        if not advapi32.DuplicateTokenEx(token, 0xF01FF, None, 2, 1,
                                         ctypes.byref(primary)):
            raise _win32_error("Could not duplicate the Explorer token")
        environment = ctypes.c_void_p()
        if userenv is not None:
            environment_ok = bool(userenv.CreateEnvironmentBlock(
                ctypes.byref(environment), primary, False))
        fallback_buffer = None
        if environment_ok:
            environment_arg = environment
        else:
            # Never fall back to inheriting this process's environment:
            # a frozen manager's TCL_LIBRARY/TK_LIBRARY point at its
            # own bundled Tcl/Tk and break a Tcl/Tk child (see
            # _clean_child_env). Pass a cleaned block instead; the
            # buffer must stay alive until CreateProcessAsUserW runs.
            fallback_buffer = _unicode_environment_block(_clean_child_env())
            environment_arg = ctypes.cast(fallback_buffer, ctypes.c_void_p)
        command = ctypes.create_unicode_buffer(
            subprocess.list2cmdline([str(exe)]))
        startup = _StartupInfoW()
        startup.cb = ctypes.sizeof(startup)
        info = _ProcessInformation()
        # CreateProcessAsUser requires these privileges ENABLED in the
        # calling token; elevated tokens hold them but disabled, which
        # otherwise fails with Win32 error 1314.  Enable, launch, restore.
        enabled_privileges = []
        for privilege in ("SeAssignPrimaryTokenPrivilege",
                          "SeIncreaseQuotaPrivilege"):
            if _set_privilege(advapi32, kernel32, privilege, True):
                enabled_privileges.append(privilege)
        try:
            if not kernel32.CreateProcessAsUserW(
                    primary, None, ctypes.cast(command, ctypes.c_void_p),
                    None, None, False, 0x400,  # CREATE_UNICODE_ENVIRONMENT
                    environment_arg, str(cwd),
                    ctypes.byref(startup), ctypes.byref(info)):
                raise _win32_error(
                "Could not start %s unelevated (privileges enabled: %s)"
                % (exe, ", ".join(enabled_privileges) or "none"))
            pid = info.dwProcessId
            kernel32.CloseHandle(info.hProcess)
            kernel32.CloseHandle(info.hThread)
        finally:
            for privilege in enabled_privileges:
                try:
                    _set_privilege(advapi32, kernel32, privilege, False)
                except Exception:
                    pass  # best-effort restore; launch already happened
        return pid
    finally:
        if environment_ok and environment and userenv is not None:
            userenv.DestroyEnvironmentBlock(environment)
        if primary:
            kernel32.CloseHandle(primary)
        if token:
            kernel32.CloseHandle(token)
        kernel32.CloseHandle(process)


def _launch_via_scheduled_task(exe, cwd):
    """Start exe via a one-off LeastPrivilege scheduled task.

    Fallback de-elevation method: Task Scheduler creates the process
    with a filtered (medium-integrity) token for the interactive user,
    without needing CreateProcessAsUser privileges in this process.
    The task definition is deleted again right after triggering it;
    the started process keeps running.  Returns 0 (the scheduler does
    not report the child pid here).  Raises OSError on failure.
    """
    if os.name != "nt":
        raise OSError("Scheduled-task launch is only available on Windows")
    task_name = "OMBCloneManager-Launch-%d-%s" % (
        os.getpid(), uuid.uuid4().hex[:8])
    xml_text = (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<Task version="1.2" '
        'xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        '<RegistrationInfo><Description>Temporary unelevated launch '
        'by OMB-CloneManager</Description></RegistrationInfo>'
        '<Triggers><TimeTrigger id="Trigger1">'
        '<StartBoundary>2000-01-01T12:00:00</StartBoundary>'
        '<Enabled>true</Enabled></TimeTrigger></Triggers>'
        '<Principals><Principal id="Author">'
        '<LogonType>InteractiveToken</LogonType>'
        '<RunLevel>LeastPrivilege</RunLevel>'
        '</Principal></Principals>'
        '<Settings>'
        '<MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>'
        '<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>'
        '<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>'
        '<AllowHardTerminate>true</AllowHardTerminate>'
        '<StartWhenAvailable>true</StartWhenAvailable>'
        '<RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>'
        '<IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd>'
        '<RestartOnIdle>false</RestartOnIdle></IdleSettings>'
        '<AllowStartOnDemand>true</AllowStartOnDemand>'
        '<Enabled>true</Enabled><Hidden>false</Hidden>'
        '<RunOnlyIfIdle>false</RunOnlyIfIdle><WakeToRun>false</WakeToRun>'
        '<ExecutionTimeLimit>PT0S</ExecutionTimeLimit><Priority>7</Priority>'
        '</Settings>'
        '<Actions Context="Author"><Exec>'
        '<Command>%s</Command>'
        '<WorkingDirectory>%s</WorkingDirectory>'
        '</Exec></Actions></Task>'
    ) % (_xml_escape(str(Path(exe))), _xml_escape(str(Path(cwd))))

    def schtasks(*args):
        return subprocess.run(["schtasks"] + list(args),
                              capture_output=True, text=True)

    xml_path = None
    try:
        with tempfile.NamedTemporaryFile(
                "wb", suffix=".xml", delete=False) as handle:
            handle.write(xml_text.encode("utf-16"))  # schtasks wants UTF-16
            xml_path = Path(handle.name)
        created = schtasks("/Create", "/TN", task_name,
                           "/XML", str(xml_path), "/F")
        if created.returncode != 0:
            raise OSError(
                "schtasks /Create failed (%d): %s"
                % (created.returncode,
                   (created.stdout + created.stderr).strip()))
        try:
            started = schtasks("/Run", "/TN", task_name)
            if started.returncode != 0:
                raise OSError(
                    "schtasks /Run failed (%d): %s"
                    % (started.returncode,
                       (started.stdout + started.stderr).strip()))
        finally:
            schtasks("/Delete", "/TN", task_name, "/F")  # result ignored
        return 0
    finally:
        if xml_path is not None:
            try:
                xml_path.unlink()
            except OSError:
                pass


def _launch_unelevated_windows(exe, cwd):
    """Start exe unelevated: Explorer-token launch first, then a
    LeastPrivilege scheduled task.  Never falls back to launching with
    this process's own (possibly elevated) token.  Returns a pid when
    the creating method reports one, else 0.  Raises OSError naming
    both failures if neither method worked."""
    failures = []
    try:
        return _launch_via_explorer_token(exe, cwd)
    except Exception as exc:
        failures.append("Explorer-token launch failed: %s" % exc)
    try:
        return _launch_via_scheduled_task(exe, cwd)
    except Exception as exc:
        failures.append("scheduled-task launch failed: %s" % exc)
    raise OSError("Could not start %s unelevated. %s"
                  % (exe, "; ".join(failures)))


def launch_clone(clone, log=_noop, popen=None, unelevated=False,
                 unelevated_launcher=None):
    """Launch one clone's Wow.exe from inside the clone folder.

    Working directory is the clone itself so the client picks up that
    clone's own WTF\\Config.wtf (launchwow335.bat relies on the caller's
    directory instead).  Raises FileNotFoundError if there is no Wow.exe.

    With unelevated=True (the manager is elevated) the game is started
    with a de-elevated token via unelevated_launcher - it must NOT inherit
    administrator rights.  If that fails the OSError propagates and the
    game is deliberately not started elevated as a fallback.
    """
    clone = Path(clone)
    exe = clone / EXE_NAME
    if not exe.exists():
        raise FileNotFoundError("%s not found in %s" % (EXE_NAME, clone))
    if popen is not None:
        popen([str(exe)], cwd=str(clone))
    elif unelevated and os.name == "nt":
        (unelevated_launcher or _launch_unelevated_windows)(exe, clone)
    else:
        subprocess.Popen([str(exe)], cwd=str(clone))
    log("Launched %s" % exe)
    return exe


def launch_openmultiboxing(exe, log=_noop, popen=None, unelevated=False,
                           unelevated_launcher=None):
    """Start the OpenMultiBoxing executable from its own folder.

    Mirrors launch_clone: with unelevated=True (the manager is elevated)
    OpenMultiBoxing is started with a de-elevated token and never
    inherits administrator rights; a failure there propagates instead of
    falling back to an elevated start.  Raises FileNotFoundError when
    the exe does not exist.

    The child is always started with _clean_child_env(): a frozen
    manager's TCL_LIBRARY/TK_LIBRARY (its bundled Tcl/Tk 8.6 under
    _MEI...) otherwise leak into OpenMultiBoxing's Tcl 9.1 core, which
    then fails to start ("version conflict for package Tcl: have
    9.1.0, need exactly 8.6.9" / "can't find package Tk").
    """
    exe = Path(exe).expanduser()
    if not exe.is_file():
        raise FileNotFoundError("OpenMultiBoxing executable not found: %s"
                                % exe)
    cwd = exe.parent if str(exe.parent) else Path(".")
    if popen is not None:
        popen([str(exe)], cwd=str(cwd), env=_clean_child_env())
    elif unelevated and os.name == "nt":
        (unelevated_launcher or _launch_unelevated_windows)(exe, cwd)
    else:
        subprocess.Popen([str(exe)], cwd=str(cwd), env=_clean_child_env())
    log("Launched OpenMultiBoxing: %s" % exe)
    return exe


def undo_last(history, log=_noop):
    """Undo the most recent recorded operation. Returns its entry."""
    entry = history.peek()
    if entry is None:
        return None
    source = Path(entry.source)
    clone = Path(entry.clone_path)

    if entry.op == "create":
        # clone_paths holds every clone of a batch create; older history
        # entries only have the single clone_path.
        paths = [Path(p) for p in entry.clone_paths] or [clone]
        present = [p for p in paths if lexists(p)]
        for path in present:  # validate all before deleting any
            check_clone_path(source, path)
        for path in present:
            safe_remove_tree(path)
        log("Undo: removed created clone(s) %s"
            % ", ".join(p.name for p in paths))
    elif entry.op == "delete":
        if lexists(clone):
            raise ValueError("%s already exists; cannot restore the "
                             "deleted clone over it." % clone)
        ok, _ = validate_source(source)
        if not ok:
            raise ValueError("Live folder %s is missing %s; cannot restore."
                             % (source, EXE_NAME))
        stash_dir = history.stash_dir_for(entry)
        if entry.stashed_files and (stash_dir is None or not stash_dir.is_dir()):
            raise ValueError("Backup for %s is missing (%s); cannot restore "
                             "its Config.wtf." % (clone.name, stash_dir))
        specs, _skipped = usable_specs(source)
        try:
            clone.mkdir()
            (clone / "WTF").mkdir()
            for spec in specs:
                if spec.kind != "copy":
                    create_one_link(spec, source, clone, log)
            if stash_dir is not None and stash_dir.is_dir():
                restore_stashed_files(stash_dir, clone)
            if not clone.joinpath(*CONFIG_REL.split("/")).exists():
                for spec in specs:
                    if spec.kind == "copy":
                        create_one_link(spec, source, clone, log)
        except Exception:
            if lexists(clone):
                safe_remove_tree(clone)
            raise
        log("Undo: restored deleted clone %s" % clone)
    elif entry.op == "repair":
        for rel in reversed(entry.added_links):
            link = clone.joinpath(*rel.split("/"))
            if not lexists(link):
                continue
            if is_link_like(link) or link.is_file():
                if is_link_like(link):
                    _unlink_link(link)
                else:
                    os.unlink(link)
        for item in reversed(entry.replaced_links):
            link = clone.joinpath(*item["rel"].split("/"))
            if lexists(link):
                if is_link_like(link):
                    _unlink_link(link)
                elif link.is_file():
                    os.unlink(link)
                else:
                    continue
            link.parent.mkdir(parents=True, exist_ok=True)
            try:
                if item.get("kind") == "dir":
                    os.symlink(item["old_target"], str(link),
                               target_is_directory=True)
                else:
                    os.symlink(item["old_target"], str(link))
            except OSError as exc:
                if item.get("kind") == "dir" and _junction(
                        link, Path(item["old_target"])):
                    continue
                log("Undo repair: could not restore old link %s (%s)"
                    % (item["rel"], exc))
        log("Undo: reverted repair of %s" % clone.name)
    else:
        raise ValueError("Unknown history operation: %r" % entry.op)

    history.pop()
    history.discard_stash(entry)
    return entry


# --------------------------------------------------------------------------
# Settings / auto-detection
# --------------------------------------------------------------------------

def load_settings():
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        SETTINGS_FILE.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def autodetect_source(log=_noop):
    roots, seen = [], set()
    for candidate in (Path.cwd(), APP_DIR, APP_DIR.parent):
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    found = []
    for root in roots:
        if (root / EXE_NAME).is_file():
            found.append(root)
            continue
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            if child.is_dir() and not is_link_like(child) \
                    and (child / EXE_NAME).is_file() \
                    and (child / "Data").exists():
                found.append(child)
    if found:
        log("Auto-detected live folder: %s" % found[0])
        if len(found) > 1:
            log("Other candidates ignored: %s"
                % ", ".join(str(p) for p in found[1:]))
        return found[0]
    return None


def is_admin():
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class CloneManagerApp(tk.Tk):
    def __init__(self, initial_source=None):
        super().__init__()
        self.title("OMB-CloneManager")
        self.geometry("880x800")
        self.minsize(740, 700)

        self.history = HistoryStore(APP_DIR)
        self.settings = load_settings()
        self._clone_paths = {}   # tree item id -> Path
        self._clones = []

        self.source_var = tk.StringVar()
        self.from_var = tk.StringVar(value="1")
        self.to_var = tk.StringVar(value="1")
        self.preview_var = tk.StringVar(value="(pick a live folder)")
        self.source_status_var = tk.StringVar(value="No live folder selected.")
        self.hint_var = tk.StringVar(value="")
        self.undo_var = tk.StringVar(value="No operations to undo.")
        try:
            delay = int(self.settings.get("launch_delay_seconds", 10))
        except (TypeError, ValueError):
            delay = 10
        self.delay_var = tk.StringVar(value=str(max(0, min(60, delay))))
        saved_omb_exe = self.settings.get("openmultiboxing_exe")
        self.omb_exe_var = tk.StringVar(
            value=str(saved_omb_exe) if saved_omb_exe else "")
        self.omb_exe_status_var = tk.StringVar(value="")
        self._launch_queue = []      # clone paths waiting to be launched
        self._launch_after_id = None  # pending after() while queue drains
        self._omb_processes = None   # last OpenMultiBoxing detection result
        self._omb_after_id = None    # pending after() for the next poll
        self._omb_start_requested_at = None  # monotonic time we started it

        self._build_ui()

        initial = None
        deferred_logs = []
        if initial_source:
            initial = Path(initial_source).expanduser()
            deferred_logs.append("Live folder from --source: %s" % initial)
        elif self.settings.get("last_source"):
            candidate = Path(self.settings["last_source"]).expanduser()
            if (candidate / EXE_NAME).is_file():
                initial = candidate
                deferred_logs.append("Live folder (last used): %s" % candidate)
        if initial is None:
            initial = autodetect_source(deferred_logs.append)
        # Set the field only after the log widget exists, and replay any
        # detection messages through it.
        if initial is not None:
            self.source_var.set(str(initial))
        self._update_source_ui()
        self.refresh_clones()
        for message in deferred_logs:
            self.log(message)
        if initial is None:
            self.log("Pick your live WoW folder above (any name works, "
                     "not just 'Wow').")

        self.from_var.trace_add("write", lambda *_a: self._update_preview())
        self.to_var.trace_add("write", lambda *_a: self._update_preview())
        self.source_var.trace_add("write", lambda *_a: self._update_preview())
        self.bind("<Control-z>", lambda _e: self.on_undo())
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._set_default_range()
        self.omb_exe_var.trace_add(
            "write", lambda *_a: self._update_omb_exe_ui())
        self._update_omb_exe_ui()
        self._poll_openmultiboxing()
        # Deliberately no startup prompt: starting OpenMultiBoxing is
        # only offered when launching clones (see
        # _ensure_openmultiboxing_before_launch).

    # -- construction -----------------------------------------------------

    def _build_ui(self):
        ttk.Style(self).theme_use("vista") if os.name == "nt" else None
        root = ttk.Frame(self, padding=10)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(3, weight=1)

        # Live folder
        src_frame = ttk.LabelFrame(
            root, text="Live WoW folder (source) - any name, not just 'Wow'")
        src_frame.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        src_frame.columnconfigure(0, weight=1)
        ttk.Entry(src_frame, textvariable=self.source_var).grid(
            row=0, column=0, sticky="ew", padx=6, pady=6)
        ttk.Button(src_frame, text="Browse...", command=self.on_browse).grid(
            row=0, column=1, padx=(0, 6), pady=6)
        self.source_status = ttk.Label(src_frame, textvariable=self.source_status_var)
        self.source_status.grid(row=1, column=0, columnspan=2, sticky="w",
                                padx=6, pady=(0, 6))

        # Create clones (single number, or a from-to range for several)
        create_frame = ttk.LabelFrame(root, text="Create clone(s)")
        create_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        create_frame.columnconfigure(4, weight=1)
        ttk.Label(create_frame, text="Clone #s:").grid(row=0, column=0, padx=6, pady=6)
        self.from_spin = ttk.Spinbox(
            create_frame, from_=1, to=9999, width=6,
            textvariable=self.from_var, command=self._update_preview)
        self.from_spin.grid(row=0, column=1, padx=6, pady=6)
        ttk.Label(create_frame, text="to").grid(row=0, column=2, padx=2, pady=6)
        self.to_spin = ttk.Spinbox(
            create_frame, from_=1, to=9999, width=6,
            textvariable=self.to_var, command=self._update_preview)
        self.to_spin.grid(row=0, column=3, padx=6, pady=6)
        ttk.Label(create_frame, textvariable=self.preview_var).grid(
            row=0, column=4, padx=6, pady=6, sticky="w")
        self.create_btn = ttk.Button(create_frame, text="Create clone(s)",
                                     command=self.on_create)
        self.create_btn.grid(row=0, column=5, padx=6, pady=6, sticky="e")
        ttk.Label(create_frame, textvariable=self.hint_var).grid(
            row=1, column=0, columnspan=7, sticky="w", padx=6, pady=(0, 6))
        if os.name == "nt" and not is_admin():
            ttk.Button(create_frame, text="Relaunch as administrator",
                       command=self.on_elevate).grid(row=0, column=6, padx=6, pady=6)
            ttk.Label(
                create_frame,
                text="No admin needed: junctions/hard links used. "
                     "Clones launch unelevated.").grid(
                row=2, column=0, columnspan=7, sticky="w", padx=6, pady=(0, 6))

        # Undo bar
        undo_frame = ttk.LabelFrame(root, text="Undo")
        undo_frame.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        undo_frame.columnconfigure(1, weight=1)
        self.undo_btn = ttk.Button(undo_frame, text="Undo last operation",
                                   command=self.on_undo)
        self.undo_btn.grid(row=0, column=0, padx=6, pady=6)
        ttk.Label(undo_frame, textvariable=self.undo_var).grid(
            row=0, column=1, sticky="w", padx=6, pady=6)

        # Clone list
        list_frame = ttk.LabelFrame(
            root, text="Existing clones (Ctrl+click to select several)")
        list_frame.grid(row=3, column=0, sticky="nsew", pady=(0, 8))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        columns = ("name", "status", "links", "config", "folder")
        self.tree = ttk.Treeview(list_frame, columns=columns,
                                 show="headings", selectmode="extended",
                                 height=8)
        for col, width in (("name", 110), ("status", 170), ("links", 70),
                           ("config", 90), ("folder", 330)):
            self.tree.heading(col, text=col.capitalize())
            self.tree.column(col, width=width)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical",
                                  command=self.tree.yview)
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._update_buttons())

        buttons = ttk.Frame(list_frame)
        buttons.grid(row=1, column=0, columnspan=2, sticky="w", pady=6)
        self.refresh_btn = ttk.Button(buttons, text="Refresh", command=self.refresh_clones)
        self.repair_btn = ttk.Button(buttons, text="Repair selected", command=self.on_repair)
        self.delete_btn = ttk.Button(buttons, text="Delete selected", command=self.on_delete)
        self.open_btn = ttk.Button(buttons, text="Open folder", command=self.on_open)
        for btn in (self.refresh_btn, self.repair_btn, self.delete_btn,
                    self.open_btn):
            btn.pack(side="left", padx=3)

        launch_row = ttk.Frame(list_frame)
        launch_row.grid(row=2, column=0, columnspan=2, sticky="w", pady=(0, 6))
        self.launch_selected_btn = ttk.Button(
            launch_row, text="Launch selected", command=self.on_launch_selected)
        self.launch_all_btn = ttk.Button(
            launch_row, text="Launch all clones", command=self.on_launch_all)
        self.cancel_launch_btn = ttk.Button(
            launch_row, text="Cancel queued launches",
            command=self.on_cancel_launches)
        for btn in (self.launch_selected_btn, self.launch_all_btn,
                    self.cancel_launch_btn):
            btn.pack(side="left", padx=3)
        ttk.Label(launch_row, text="Delay between launches:").pack(
            side="left", padx=(10, 2))
        ttk.Spinbox(launch_row, from_=0, to=60, width=4,
                    textvariable=self.delay_var).pack(side="left", padx=2)
        ttk.Label(launch_row, text="sec (this old client hangs if "
                    "launched too fast)").pack(side="left", padx=2)

        # OpenMultiBoxing executable (user pick, or sibling auto-detected)
        omb_frame = ttk.LabelFrame(root, text="OpenMultiBoxing executable (optional)")
        omb_frame.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        omb_frame.columnconfigure(0, weight=1)
        ttk.Entry(omb_frame, textvariable=self.omb_exe_var).grid(
            row=0, column=0, sticky="ew", padx=6, pady=6)
        ttk.Button(omb_frame, text="Browse...",
                   command=self.on_browse_omb_exe).grid(
            row=0, column=1, padx=(0, 6), pady=6)
        ttk.Button(omb_frame, text="Auto-detect",
                   command=self.on_clear_omb_exe).grid(
            row=0, column=2, padx=(0, 6), pady=6)
        ttk.Label(omb_frame, textvariable=self.omb_exe_status_var).grid(
            row=1, column=0, columnspan=3, sticky="w", padx=6, pady=(0, 6))

        # Log
        log_frame = ttk.LabelFrame(root, text="Log")
        log_frame.grid(row=5, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = scrolledtext.ScrolledText(log_frame, height=6, wrap="word")
        self.log_text.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        self.log_text.configure(state="disabled")

        # OpenMultiBoxing status bar: running state, then (next to it)
        # whether an executable was found on disk, updated by the poll.
        status_bar = ttk.Frame(root)
        status_bar.grid(row=6, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(status_bar, text="OpenMultiBoxing:").pack(side="left", padx=3)
        self.omb_status = ttk.Label(status_bar, text="checking...")
        self.omb_status.pack(side="left", padx=3)
        ttk.Label(status_bar, text="\u2502").pack(side="left", padx=3)
        self.omb_found_status = ttk.Label(
            status_bar, text="Executable: checking...")
        self.omb_found_status.pack(side="left", padx=3)

    # -- helpers ----------------------------------------------------------

    def log(self, message):
        stamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", "[%s] %s\n" % (stamp, message))
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def source(self):
        text = self.source_var.get().strip()
        return Path(text).expanduser() if text else None

    def clone_range(self):
        """(first, last) inclusive clone range, or None if not usable yet."""
        try:
            first = int(self.from_var.get().strip())
            last = int(self.to_var.get().strip())
        except (ValueError, AttributeError):
            return None
        if first < 1 or last < first:
            return None
        if last - first + 1 > MAX_CLONES_PER_BATCH:
            return None
        return first, last

    def _range_taken(self, source, first, last):
        """How many numbers in the range already have a clone folder."""
        taken = {info.path.name.lower() for info in self._clones}
        return sum(1 for n in range(first, last + 1)
                   if ("%s%d" % (source.name, n)).lower() in taken)

    def _set_default_range(self):
        """Point the range at the next free number (single-clone create)."""
        source = self.source()
        if source is None or not source.is_dir():
            return
        try:
            free = next_free_number(source)
        except OSError:
            return
        self.from_var.set(str(free))
        self.to_var.set(str(free))

    def _update_source_ui(self):
        source = self.source()
        if source is None or not str(source):
            self.source_status_var.set("No live folder selected.")
            return
        ok, checks = validate_source(source)
        errors = [label for label, exists, required in checks
                  if required and not exists]
        warnings = [label for label, exists, required in checks
                    if not required and not exists]
        text = "%s found in %s" % (EXE_NAME, source) if ok \
            else "%s NOT found in %s - pick the folder that contains it." \
            % (EXE_NAME, source)
        if warnings:
            text += "  Optional items missing (links will be skipped): " \
                    + ", ".join(warnings)
        self.source_status_var.set(text)
        self._update_preview()

    def _update_preview(self, *_args):
        source = self.source()
        rng = self.clone_range()
        if source is None or not str(source):
            self.preview_var.set("(pick a live folder)")
        elif rng is None:
            try:
                first = int(self.from_var.get().strip())
                last = int(self.to_var.get().strip())
            except (ValueError, AttributeError):
                self.preview_var.set("(enter clone numbers)")
            else:
                if last < first:
                    self.preview_var.set("(start must be <= end)")
                else:
                    self.preview_var.set("(max %d clones at once)"
                                         % MAX_CLONES_PER_BATCH)
        else:
            first, last = rng
            count = last - first + 1
            if first == last:
                text = "-> %s%d" % (source.name, first)
            else:
                text = "-> %s%d \u2026 %s%d (%d clones)" % (
                    source.name, first, source.name, last, count)
            existing = self._range_taken(source, first, last)
            if existing:
                text += " \u00b7 %d exist (skipped)" % existing
                if existing == count:
                    text += " \u00b7 none to create"
            self.preview_var.set(text)
        self._update_buttons()

    def _selected_clones(self):
        """Selected clone paths, in clone-list (number) order."""
        wanted = {self._clone_paths[i] for i in self.tree.selection()
                  if i in self._clone_paths}
        ordered = [info.path for info in self._clones if info.path in wanted]
        ordered += sorted((p for p in wanted if p not in ordered),
                          key=lambda p: p.name.lower())
        return ordered

    def _selected_clone(self):
        selected = self._selected_clones()
        return selected[0] if selected else None

    def _update_buttons(self):
        source = self.source()
        source_ok = source is not None and (source / EXE_NAME).is_file()
        rng = self.clone_range()
        create_ok = False
        if source_ok and rng is not None:
            first, last = rng
            create_ok = self._range_taken(source, first, last) < last - first + 1
        self.create_btn.configure(state="normal" if create_ok else "disabled")

        selected = self._selected_clones()
        for btn in (self.repair_btn, self.delete_btn, self.open_btn):
            btn.configure(state="normal" if selected else "disabled")
        any_selected_ready = any((p / EXE_NAME).exists() for p in selected)
        self.launch_selected_btn.configure(
            state="normal" if any_selected_ready else "disabled")
        any_ready = any((info.path / EXE_NAME).exists()
                        for info in self._clones)
        self.launch_all_btn.configure(
            state="normal" if any_ready else "disabled")
        self.cancel_launch_btn.configure(
            state="normal" if (self._launch_queue
                               or self._launch_after_id is not None)
            else "disabled")

        last = self.history.peek()
        if last is None:
            self.undo_btn.configure(state="disabled")
            self.undo_var.set("No operations to undo.")
        else:
            self.undo_btn.configure(state="normal")
            self.undo_var.set("Last: %s (%s) - %d operation(s) in history. "
                              "Ctrl+Z also works."
                              % (last.description, last.timestamp,
                                 len(self.history.entries)))

    # -- clone list -------------------------------------------------------

    def refresh_clones(self):
        keep = set(self._selected_clones())
        for item in self.tree.get_children():
            self.tree.delete(item)
        self._clone_paths = {}
        source = self.source()
        self._clones = []
        if source is None or not source.is_dir():
            self.hint_var.set("")
            self._update_buttons()
            return
        try:
            self._clones = discover_clones(source)
        except OSError as exc:
            self.log("Could not scan %s: %s" % (source.parent, exc))
            self._clones = []
        selected_items = []
        for index, info in enumerate(self._clones):
            status = clone_status(source, info)
            if status.complete:
                label = "Complete"
            else:
                problems = []
                if status.missing:
                    problems.append("missing: " + ", ".join(status.missing))
                if status.broken:
                    problems.append("broken: " + ", ".join(status.broken))
                if status.wrong:
                    problems.append("wrong: " + ", ".join(status.wrong))
                if status.conflict:
                    problems.append("conflict: " + ", ".join(status.conflict))
                label = "Needs repair (%s)" % "; ".join(problems)
            if info.legacy:
                label += " [legacy Wow<N>]"
            item = "clone%d" % index
            self._clone_paths[item] = info.path
            self.tree.insert("", "end", iid=item, values=(
                info.path.name, label, "%d/%d" % (status.ok, status.total),
                "Yes" if status.config_exists else "No", str(info.path)))
            if info.path in keep:
                selected_items.append(item)
        if selected_items:
            self.tree.selection_set(selected_items)
            self.tree.focus(selected_items[0])
        try:
            free = next_free_number(source)
            self.hint_var.set("Next free clone number: %d (%s%d)"
                              % (free, source.name, free))
        except OSError:
            self.hint_var.set("")
        self._update_buttons()

    # -- actions ----------------------------------------------------------

    def _remember_source(self):
        """Persist the current live folder as the last-used one.

        Only folders actually containing Wow.exe are remembered, so a
        half-typed path can never overwrite a good saved folder.
        """
        source = self.source()
        if source is not None and (source / EXE_NAME).is_file():
            self.settings["last_source"] = str(source)
            save_settings(self.settings)

    def on_browse(self):
        source = self.source()
        initial = str(source.parent) if source and source.parent.is_dir() \
            else str(APP_DIR)
        chosen = filedialog.askdirectory(
            title="Pick the live WoW folder (the one containing Wow.exe)",
            initialdir=initial)
        if chosen:
            self.source_var.set(chosen)
            self._remember_source()
            self._update_source_ui()
            self.refresh_clones()
            self._set_default_range()
            self.log("Live folder: %s" % chosen)

    # -- OpenMultiBoxing executable selection ----------------------------

    def _omb_exe_text(self):
        var = getattr(self, "omb_exe_var", None)
        return var.get().strip() if var is not None else ""

    def _configured_omb_exe_path(self):
        text = self._omb_exe_text()
        return Path(text).expanduser() if text else None

    def _effective_omb_exe(self, log=_noop):
        """Selected exe if usable, else sibling, else the running exe."""
        processes = getattr(self, "_omb_processes", None) or []
        running = running_openmultiboxing_executable(processes)
        return resolve_openmultiboxing_executable(
            self._omb_exe_text() or None, APP_DIR, log=log,
            running_exe=running)

    def _update_omb_found_status(self):
        """Bottom-bar right side: is a usable executable on disk?"""
        label = getattr(self, "omb_found_status", None)
        if label is None:
            return
        # A running matching process proves an executable exists even
        # when its path could not be read (query access denied).
        if (self._effective_omb_exe() is not None
                or getattr(self, "_omb_processes", None)):
            label.configure(text="Executable: \u2713 Found",
                            foreground="#107010")
        else:
            label.configure(text="Executable: \u2717 Not found",
                            foreground="#b00020")

    def _update_omb_exe_ui(self, *_args):
        sibling = find_sibling_openmultiboxing(APP_DIR)
        configured = self._configured_omb_exe_path()
        running = running_openmultiboxing_executable(
            getattr(self, "_omb_processes", None) or [])
        if configured is not None:
            if (configured.is_file()
                    and configured.name.lower() not in SELF_PROCESS_NAMES
                    and not _is_own_executable(configured)):
                text = "Selected: %s" % configured
            elif sibling is not None:
                text = ("Selected exe not found (%s) - sibling will "
                        "be used: %s" % (configured, sibling))
            elif running is not None:
                text = ("Selected exe not found (%s) - running from: "
                        "%s" % (configured, running))
            else:
                text = ("Selected exe not found: %s - browse to pick "
                        "an existing exe." % configured)
        elif sibling is not None:
            text = "Auto-detected sibling: %s" % sibling
        elif running is not None:
            text = "Running from: %s" % running
        elif getattr(self, "_omb_processes", None):
            text = ("Running, but its executable path could not be "
                    "detected - browse to select it.")
        else:
            text = ("No %s found next to the manager - browse to "
                    "select one, or start OpenMultiBoxing manually."
                    % OPENMULTIBOXING_SIBLING_PATTERN)
        self.omb_exe_status_var.set(text)
        self._update_omb_found_status()

    def _remember_omb_exe(self):
        """Persist the selected exe (only when it exists, like source)."""
        configured = self._configured_omb_exe_path()
        if configured is None:
            if "openmultiboxing_exe" in self.settings:
                del self.settings["openmultiboxing_exe"]
                save_settings(self.settings)
            return
        if (configured.is_file()
                and configured.name.lower() not in SELF_PROCESS_NAMES
                and not _is_own_executable(configured)):
            self.settings["openmultiboxing_exe"] = str(configured)
            save_settings(self.settings)

    def on_browse_omb_exe(self):
        configured = self._configured_omb_exe_path()
        initial = str(configured.parent) \
            if configured is not None and configured.parent.is_dir() \
            else str(APP_DIR)
        chosen = filedialog.askopenfilename(
            title="Pick the OpenMultiBoxing executable",
            initialdir=initial,
            filetypes=(("OpenMultiBoxing executable",
                        OPENMULTIBOXING_PATTERN),
                       ("Executable", "*.exe"),
                       ("All files", "*.*")))
        if chosen:
            self.omb_exe_var.set(chosen)
            self._remember_omb_exe()
            self._update_omb_exe_ui()
            self._refresh_omb_detection()
            self.log("OpenMultiBoxing executable: %s" % chosen)

    def on_clear_omb_exe(self):
        """Forget the selection; fall back to the sibling auto-detect."""
        if not self._omb_exe_text():
            self._update_omb_exe_ui()
            return
        self.omb_exe_var.set("")
        self._remember_omb_exe()
        self._update_omb_exe_ui()
        self._refresh_omb_detection()
        self.log("OpenMultiBoxing executable cleared - auto-detecting "
                 "a sibling %s next to the manager."
                 % OPENMULTIBOXING_SIBLING_PATTERN)

    def on_create(self):
        source = self.source()
        rng = self.clone_range()
        if source is None or rng is None:
            messagebox.showerror(
                "Create clones",
                "Pick a live folder and a valid clone range first "
                "(start <= end, max %d at once)." % MAX_CLONES_PER_BATCH,
                parent=self)
            return
        first, last = rng
        try:
            entry = create_clones(source, range(first, last + 1),
                                  self.history, self.log)
        except Exception as exc:
            self.log("Create failed: %s" % exc)
            messagebox.showerror("Create clones failed", str(exc), parent=self)
            return
        self._remember_source()
        self.refresh_clones()
        if entry is not None and entry.clone_paths:
            target = Path(entry.clone_paths[0])
            for item, path in self._clone_paths.items():
                if path == target:
                    self.tree.selection_set(item)
                    self.tree.focus(item)
                    break
        self._set_default_range()
        self._update_buttons()

    def on_delete(self):
        clones = self._selected_clones()
        if not clones:
            return
        names = ", ".join(c.name for c in clones)
        if not messagebox.askyesno(
                "Delete clone(s)",
                "Delete %d clone(s): %s?\n\nOnly their links and their own "
                "Config.wtf copies are removed - the live folder's real "
                "files are never touched. Config.wtf files are backed up "
                "so Undo can restore them (one Undo per clone)."
                % (len(clones), names), parent=self):
            return
        errors = []
        for clone in clones:
            try:
                delete_clone(self.source(), clone, self.history, self.log)
            except Exception as exc:
                self.log("Delete failed for %s: %s" % (clone.name, exc))
                errors.append("%s: %s" % (clone.name, exc))
        self._remember_source()
        self.refresh_clones()
        if errors:
            messagebox.showerror(
                "Delete failed for %d clone(s)" % len(errors),
                "\n".join(errors), parent=self)

    def on_repair(self):
        clones = self._selected_clones()
        if not clones:
            return
        errors = []
        for clone in clones:
            try:
                repair_clone(self.source(), clone, self.history, self.log)
            except Exception as exc:
                self.log("Repair failed for %s: %s" % (clone.name, exc))
                errors.append("%s: %s" % (clone.name, exc))
        self._remember_source()
        self.refresh_clones()
        if errors:
            messagebox.showerror(
                "Repair failed for %d clone(s)" % len(errors),
                "\n".join(errors), parent=self)

    def on_undo(self):
        try:
            entry = undo_last(self.history, self.log)
        except Exception as exc:
            self.log("Undo failed: %s" % exc)
            messagebox.showerror("Undo failed", str(exc), parent=self)
            self._update_buttons()
            return
        if entry is None:
            self.log("Nothing to undo.")
        self.refresh_clones()

    def on_open(self):
        clone = self._selected_clone()
        if clone is None:
            return
        try:
            if os.name == "nt":
                os.startfile(str(clone))  # noqa: S606 - user picked the folder
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(clone)])
            else:
                subprocess.Popen(["xdg-open", str(clone)])
        except OSError as exc:
            self.log("Could not open folder: %s" % exc)

    # -- launching (staggered, like launchwow335.bat's timeout) -----------

    def _launch_delay(self):
        try:
            value = float(self.delay_var.get())
        except (TypeError, ValueError):
            return 10
        return max(0, min(60, int(round(value))))

    def _remember_launch_delay(self):
        self.settings["launch_delay_seconds"] = self._launch_delay()
        save_settings(self.settings)

    def _refresh_omb_detection(self):
        """Re-check OpenMultiBoxing now, updating status (no scheduling)."""
        error = None
        also_names = ()
        configured = self._configured_omb_exe_path()
        if configured is not None and configured.name:
            also_names = (configured.name,)
        try:
            found = detect_openmultiboxing(also_names=also_names)
        except Exception as exc:  # best-effort; treat failure as not detected
            found, error = [], exc
        was_running = None if self._omb_processes is None \
            else bool(self._omb_processes)
        self._omb_processes = found
        # Refreshes both the found indicator and the exe row text
        # (e.g. "Running from: ..." when opened outside the manager).
        self._update_omb_exe_ui()
        if found:
            pid, name = found[0]
            self.omb_status.configure(
                text="\u25cf Running \u2014 %s (PID %d)" % (name, pid),
                foreground="#107010")
            if was_running is not True:
                self.log("OpenMultiBoxing detected: %s (PID %d)" % (name, pid))
        else:
            self.omb_status.configure(
                text="\u25cb Not running", foreground="#b00020")
            if was_running is not False:
                message = ("WARNING: OpenMultiBoxing is not running "
                           "(no %s process found). Start OpenMultiBoxing "
                           "before launching clones."
                           % OPENMULTIBOXING_PATTERN)
                if error is not None:
                    message += " (detection error: %s)" % error
                self.log(message)
        return found

    def _poll_openmultiboxing(self):
        self._omb_after_id = None
        self._refresh_omb_detection()
        self._omb_after_id = self.after(
            OPENMULTIBOXING_POLL_MS, self._poll_openmultiboxing)

    def _try_start_openmultiboxing(self, candidate):
        """Start candidate (unelevated if elevated); dialog on failure."""
        try:
            launch_openmultiboxing(candidate, self.log,
                                   unelevated=is_admin())
        except Exception as exc:
            self.log("Could not start OpenMultiBoxing (%s): %s"
                     % (candidate, exc))
            messagebox.showerror("Start OpenMultiBoxing failed",
                                 str(exc), parent=self)
            return False
        self._omb_start_requested_at = time.monotonic()
        return True

    def _wait_for_openmultiboxing(self, timeout_seconds):
        """Poll detection until OpenMultiBoxing appears or time runs out."""
        deadline = time.monotonic() + timeout_seconds
        while True:
            if self._refresh_omb_detection():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                self.update_idletasks()
            except tk.TclError:  # window closed while waiting
                return False
            time.sleep(min(0.3, remaining))

    def _ensure_openmultiboxing_before_launch(self):
        """True when OpenMultiBoxing is running (started if needed)."""
        if self._refresh_omb_detection():
            return True
        # A start requested moments ago (e.g. an earlier launch attempt
        # in this session) may still be coming up; give it its grace
        # window instead of launching a second copy.
        requested_at = self._omb_start_requested_at
        if requested_at is not None:
            elapsed = time.monotonic() - requested_at
            remaining = OPENMULTIBOXING_START_WAIT_SECONDS - elapsed
            if remaining > 0:
                self.log("Waiting for OpenMultiBoxing to be detected...")
                if self._wait_for_openmultiboxing(remaining):
                    return True
        candidate = self._effective_omb_exe(log=self.log)
        if candidate is not None:
            if not messagebox.askyesno(
                    "Start OpenMultiBoxing?",
                    "OpenMultiBoxing is not running.\n\n"
                    "Start it now?\n\n%s\n\n"
                    "Yes: start it and continue launching clones when "
                    "detected.\n"
                    "No: abort launching clones." % candidate,
                    parent=self):
                return False
            if self._try_start_openmultiboxing(candidate):
                self.log("Waiting for OpenMultiBoxing to be detected...")
                if self._wait_for_openmultiboxing(
                        OPENMULTIBOXING_START_WAIT_SECONDS):
                    return True
                self.log("OpenMultiBoxing started but not detected yet.")
            # fall through to the manual prompt below
        while not self._omb_processes:
            if not messagebox.askokcancel(
                    "OpenMultiBoxing not running",
                    "OpenMultiBoxing (%s) was not detected.\n\n"
                    "Please start OpenMultiBoxing now, then click OK "
                    "to continue.\n"
                    "Click Cancel to abort launching clones."
                    % OPENMULTIBOXING_PATTERN,
                    parent=self):
                return False
            self._refresh_omb_detection()  # re-check; loop re-prompts if absent
        return True

    def _queue_launches(self, clones, label):
        ready, missing = partition_launchable(clones)
        for path in missing:
            self.log("Skipped %s: no %s" % (path.name, EXE_NAME))
        if not ready:
            self.log("No launchable clones (%s)." % label)
            return
        self._remember_source()
        self._remember_omb_exe()
        if not self._ensure_openmultiboxing_before_launch():
            self.log("Launch cancelled: OpenMultiBoxing not detected.")
            return
        self._launch_queue.extend(ready)
        self._remember_launch_delay()
        self.log("Queued %d launch(es) [%s]; %d waiting in total."
                 % (len(ready), label, len(self._launch_queue)))
        if is_admin():
            self.log("Manager is elevated: clones will be launched "
                     "unelevated (Explorer token), never as administrator.")
        if self._launch_after_id is None:
            self._launch_next()
        self._update_buttons()

    def _launch_next(self):
        self._launch_after_id = None
        if not self._launch_queue:
            return
        clone = self._launch_queue.pop(0)
        try:
            launch_clone(clone, self.log, unelevated=is_admin())
        except Exception as exc:  # keep draining the queue after a failure
            self.log("Launch failed for %s: %s" % (clone.name, exc))
        if self._launch_queue:
            delay = self._launch_delay()
            if delay:
                self.log("Next launch (%s) in %ds..."
                         % (self._launch_queue[0].name, delay))
            self._launch_after_id = self.after(
                int(delay * 1000), self._launch_next)
        else:
            self.log("Launch queue finished.")
        self._update_buttons()

    def on_launch_selected(self):
        clones = self._selected_clones()
        if clones:
            self._queue_launches(clones, "selected")

    def on_launch_all(self):
        self._queue_launches([info.path for info in self._clones], "all")

    def on_cancel_launches(self):
        if self._launch_after_id is not None:
            try:
                self.after_cancel(self._launch_after_id)
            except tk.TclError:
                pass
            self._launch_after_id = None
        waiting = len(self._launch_queue)
        self._launch_queue = []
        if waiting:
            self.log("Cancelled %d queued launch(es)." % waiting)
        else:
            self.log("No queued launches to cancel.")
        self._update_buttons()

    def _on_close(self):
        if self._launch_after_id is not None:
            try:
                self.after_cancel(self._launch_after_id)
            except tk.TclError:
                pass
            self._launch_after_id = None
        if self._omb_after_id is not None:
            try:
                self.after_cancel(self._omb_after_id)
            except tk.TclError:
                pass
            self._omb_after_id = None
        self._remember_source()  # last folder wins, even for typed/auto-detected
        self._remember_omb_exe()
        self._launch_queue = []
        self.destroy()

    def on_elevate(self):
        if getattr(sys, "frozen", False):
            params = ""  # the exe itself is the program; no script argument
        else:
            params = '"%s"' % str(Path(__file__).resolve())
        source = self.source()
        if source is not None and str(source):
            params += ' --source "%s"' % source
        result = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", sys.executable, params, None, 1)
        if int(result) <= 32:
            messagebox.showerror(
                "Relaunch as administrator",
                "Elevation was cancelled or failed (ShellExecute=%s)."
                % result, parent=self)
            return
        self.log("Relaunching elevated...")
        self.destroy()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Manage linked WoW clones (GUI replacement for "
                    "wow335_setup.bat).")
    parser.add_argument("--source", help="live WoW folder to select")
    args = parser.parse_args(argv)
    app = CloneManagerApp(initial_source=args.source)
    app.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
