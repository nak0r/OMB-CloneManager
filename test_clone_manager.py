"""Tests for clone_manager core logic (no GUI windows are opened)."""
import ctypes
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import clone_manager as cm


def make_live_wo_wow(parent, name="MyWoW"):
    """Build a minimal fake live folder. Default name is NOT 'Wow'."""
    live = Path(parent) / name
    (live / "Data").mkdir(parents=True)
    (live / "Interface" / "AddOns").mkdir(parents=True)
    (live / "WTF" / "Account").mkdir(parents=True)
    (live / EXE).write_bytes(b"fake wow exe")
    (live / "Data" / "patch.mpq").write_text("data")
    (live / "Interface" / "AddOns" / "x.toc").write_text("interface")
    (live / "WTF" / "Account" / "SETTINGS.wtf").write_text("account-settings")
    (live / "WTF" / "Config.wtf").write_text("source-config")
    for dll in cm.DLL_NAMES:
        (live / dll).write_bytes(b"dll:" + dll.encode())
    return live


EXE = cm.EXE_NAME


def make_fake_privilege_dlls(adjust_error=0):
    """Fake kernel32/advapi32 for _set_privilege; records every call."""

    class FakeKernel32:
        def GetCurrentProcess(self):
            return 0x1234

        def CloseHandle(self, handle):
            records["closed"].append(getattr(handle, "value", handle))
            return True

    class FakeAdvapi32:
        def OpenProcessToken(self, handle, access, out_token):
            ctypes.cast(out_token, ctypes.POINTER(ctypes.c_void_p)) \
                .contents.value = 999
            records["token_access"] = access
            return True

        def LookupPrivilegeValueW(self, system, name, out_luid):
            luid = ctypes.cast(out_luid, ctypes.POINTER(cm._Luid)).contents
            luid.LowPart, luid.HighPart = 100, 2
            records["lookup"] = name
            return True

        def AdjustTokenPrivileges(self, token, disable, out_privs,
                                  length, previous, returning):
            privs = ctypes.cast(
                out_privs, ctypes.POINTER(cm._TokenPrivileges)).contents
            records["adjust"].append(
                (getattr(token, "value", token), privs.PrivilegeCount,
                 privs.Privileges.Luid.LowPart, privs.Privileges.Luid.HighPart,
                 privs.Privileges.Attributes))
            ctypes.set_last_error(adjust_error)
            return True

    records = {"closed": [], "adjust": []}
    return FakeKernel32(), FakeAdvapi32(), records


class CloneManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="omb-test-"))
        self.live = make_live_wo_wow(self.tmp)
        self.history = cm.HistoryStore(self.tmp / "hist")
        (self.tmp / "hist").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def clone(self, number=1):
        return self.live.parent / ("MyWoW%d" % number)

    # -- create -----------------------------------------------------------

    def test_create_with_renamed_source(self):
        entry = cm.create_clone(self.live, 1, self.history)
        clone = self.clone(1)
        self.assertTrue(clone.is_dir())
        # Directory links resolve into the live folder, whatever its name.
        self.assertEqual(cm.Path(os.path.realpath(clone / "Data")),
                         cm.Path(os.path.realpath(self.live / "Data")))
        self.assertEqual((clone / "Data" / "patch.mpq").read_text(), "data")
        self.assertEqual(
            cm.Path(os.path.realpath(clone / "WTF" / "Account")),
            cm.Path(os.path.realpath(self.live / "WTF" / "Account")))
        # Wow.exe is a hard link to the same file.
        self.assertTrue(os.path.samefile(clone / EXE, self.live / EXE))
        # DLLs are links resolving to the live DLLs, or hard links to them
        # when symlink creation lacks privilege on this machine.
        for dll in cm.DLL_NAMES:
            link, target = clone / dll, self.live / dll
            self.assertTrue(
                os.path.samefile(link, target)
                or cm.Path(os.path.realpath(link))
                == cm.Path(os.path.realpath(target)), dll)
        # Config.wtf is an independent copy.
        self.assertEqual((clone / "WTF" / "Config.wtf").read_text(),
                         "source-config")
        self.assertFalse(os.path.samefile(clone / "WTF" / "Config.wtf",
                                          self.live / "WTF" / "Config.wtf"))
        self.assertEqual(self.history.peek().op, "create")
        self.assertIs(entry, self.history.peek())

    def test_create_duplicate_refused(self):
        cm.create_clone(self.live, 1, self.history)
        with self.assertRaises(FileExistsError):
            cm.create_clone(self.live, 1, self.history)

    def test_discovery_and_next_free(self):
        cm.create_clone(self.live, 2, self.history)
        found = cm.discover_clones(self.live)
        self.assertEqual([c.path.name for c in found], ["MyWoW2"])
        self.assertEqual(cm.next_free_number(self.live), 1)
        status = cm.clone_status(self.live, found[0])
        self.assertTrue(status.complete, vars(status))
        self.assertTrue(status.config_exists)

    # -- create several at once --------------------------------------------

    def test_create_multiple_and_single_undo(self):
        entry = cm.create_clones(self.live, [1, 2, 3], self.history)
        for n in (1, 2, 3):
            self.assertTrue(self.clone(n).is_dir(), n)
            self.assertEqual(
                (self.clone(n) / "WTF" / "Config.wtf").read_text(),
                "source-config")
        self.assertEqual([Path(p).name for p in entry.clone_paths],
                         ["MyWoW1", "MyWoW2", "MyWoW3"])
        self.assertEqual(len(self.history.entries), 1)  # one operation

        cm.undo_last(self.history)  # one undo removes the whole batch
        for n in (1, 2, 3):
            self.assertFalse(self.clone(n).exists(), n)
        self.assertEqual((self.live / "Data" / "patch.mpq").read_text(), "data")
        self.assertIsNone(self.history.peek())

    def test_create_multiple_skips_existing(self):
        cm.create_clone(self.live, 2, self.history)
        entry = cm.create_clones(self.live, [1, 2, 3], self.history)
        self.assertEqual([Path(p).name for p in entry.clone_paths],
                         ["MyWoW1", "MyWoW3"])
        cm.undo_last(self.history)  # undo batch: 1 and 3 go, 2 stays
        self.assertFalse(self.clone(1).exists())
        self.assertTrue(self.clone(2).is_dir())
        self.assertFalse(self.clone(3).exists())

    def test_create_multiple_all_exist_is_noop(self):
        cm.create_clone(self.live, 1, self.history)
        depth = len(self.history.entries)
        self.assertIsNone(cm.create_clones(self.live, [1], self.history))
        self.assertEqual(len(self.history.entries), depth)

    def test_create_multiple_validates_up_front(self):
        with self.assertRaises(ValueError):
            cm.create_clones(self.live, [1, 0, 2], self.history)
        self.assertFalse(self.clone(1).exists())
        self.assertEqual(self.history.entries, [])

        too_many = list(range(1, cm.MAX_CLONES_PER_BATCH + 2))
        with self.assertRaises(ValueError):
            cm.create_clones(self.live, too_many, self.history)
        self.assertFalse(self.clone(1).exists())
        self.assertEqual(self.history.entries, [])

        # Duplicates are de-duplicated and created in number order.
        entry = cm.create_clones(self.live, [2, 2, 1], self.history,
                                 log=lambda _m: None)
        self.assertEqual([Path(p).name for p in entry.clone_paths],
                         ["MyWoW1", "MyWoW2"])

    def test_create_multiple_rolls_back_on_failure(self):
        real_create = cm.create_one_link

        def flaky(spec, source, clone, log=cm._noop):
            if Path(clone).name == "MyWoW2":
                raise RuntimeError("boom")
            return real_create(spec, source, clone, log)

        with mock.patch.object(cm, "create_one_link", flaky):
            with self.assertRaises(RuntimeError):
                cm.create_clones(self.live, [1, 2, 3], self.history)
        for n in (1, 2, 3):
            self.assertFalse(self.clone(n).exists(), n)
        self.assertEqual(self.history.entries, [])
        self.assertEqual((self.live / "Data" / "patch.mpq").read_text(), "data")

    # -- undo create / safe deletion -------------------------------------

    def test_undo_create_removes_clone_but_not_live_data(self):
        cm.create_clone(self.live, 1, self.history)
        cm.undo_last(self.history)
        self.assertFalse(self.clone(1).exists())
        self.assertEqual((self.live / "Data" / "patch.mpq").read_text(), "data")
        self.assertEqual((self.live / "WTF" / "Config.wtf").read_text(),
                         "source-config")
        self.assertIsNone(self.history.peek())

    # -- delete + undo delete ---------------------------------------------

    def test_delete_then_undo_restores_config(self):
        cm.create_clone(self.live, 1, self.history)
        clone = self.clone(1)
        (clone / "WTF" / "Config.wtf").write_text("per-account-config")
        cm.delete_clone(self.live, clone, self.history)
        self.assertFalse(clone.exists())
        self.assertEqual((self.live / "Data" / "patch.mpq").read_text(), "data")

        cm.undo_last(self.history)  # undo the delete (top of stack)
        self.assertTrue((clone / "WTF" / "Account").exists())
        self.assertEqual((clone / "WTF" / "Config.wtf").read_text(),
                         "per-account-config")
        self.assertTrue(os.path.samefile(clone / EXE, self.live / EXE))
        self.assertEqual(
            cm.Path(os.path.realpath(clone / "Data")),
            cm.Path(os.path.realpath(self.live / "Data")))

    def test_checkout_refuses_to_delete_live_folder(self):
        with self.assertRaises(ValueError):
            cm.delete_clone(self.live, self.live, self.history)
        self.assertTrue((self.live / EXE).exists())

    # -- repair + undo repair ----------------------------------------------

    def test_repair_and_undo_repair(self):
        cm.create_clone(self.live, 1, self.history)
        clone = self.clone(1)
        # Break things: remove a DLL link, delete the config copy,
        # and point the Data link at the wrong folder (a junction, so
        # this test needs no symlink privilege).
        wrong_dir = self.tmp / "elsewhere"
        wrong_dir.mkdir()
        os.unlink(clone / "Scan.dll")
        os.unlink(clone / "WTF" / "Config.wtf")
        cm._unlink_link(clone / "Data")
        self.assertTrue(cm._junction(clone / "Data", wrong_dir))

        cm.repair_clone(self.live, clone, self.history)
        self.assertEqual(
            cm.Path(os.path.realpath(clone / "Data")),
            cm.Path(os.path.realpath(self.live / "Data")))
        self.assertTrue((clone / "Scan.dll").exists())
        self.assertEqual((clone / "WTF" / "Config.wtf").read_text(),
                         "source-config")

        cm.undo_last(self.history)  # undo the repair
        self.assertFalse(os.path.lexists(clone / "Scan.dll"))
        self.assertFalse((clone / "WTF" / "Config.wtf").exists())
        # The old wrong-target Data link is restored.
        self.assertTrue(cm.is_link_like(clone / "Data"))
        self.assertEqual(cm.Path(os.path.realpath(clone / "Data")),
                         cm.Path(os.path.realpath(wrong_dir)))

    def test_repair_noop_pushes_no_history(self):
        cm.create_clone(self.live, 1, self.history)
        depth = len(self.history.entries)
        self.assertIsNone(cm.repair_clone(self.live, self.clone(1),
                                          self.history))
        self.assertEqual(len(self.history.entries), depth)

    # -- launching ------------------------------------------------------------

    def test_launch_clone_uses_clone_dir_as_cwd(self):
        cm.create_clone(self.live, 1, self.history)
        calls = []

        def fake_popen(args, cwd=None):
            calls.append((args, cwd))
            return object()

        exe = cm.launch_clone(self.clone(1), popen=fake_popen)
        self.assertEqual(exe, self.clone(1) / EXE)
        self.assertEqual(calls, [([str(exe)], str(self.clone(1)))])

    def test_launch_clone_missing_exe_never_calls_popen(self):
        calls = []
        with self.assertRaises(FileNotFoundError):
            cm.launch_clone(self.clone(9),
                            popen=lambda *a, **kw: calls.append(a))
        self.assertEqual(calls, [])

    def test_launch_clone_unelevated_uses_deelevated_launcher(self):
        cm.create_clone(self.live, 1, self.history)
        calls = []

        def fake_launcher(exe, cwd):
            calls.append((exe, cwd))
            return 4242

        with mock.patch.object(cm.subprocess, "Popen") as popen:
            cm.launch_clone(self.clone(1), unelevated=True,
                            unelevated_launcher=fake_launcher)
        self.assertEqual(calls, [(self.clone(1) / EXE, self.clone(1))])
        popen.assert_not_called()

    def test_launch_clone_unelevated_failure_never_launches_elevated(self):
        cm.create_clone(self.live, 1, self.history)

        def boom(exe, cwd):
            raise OSError(5, "Access is denied")

        with mock.patch.object(cm.subprocess, "Popen") as popen:
            with self.assertRaises(OSError):
                cm.launch_clone(self.clone(1), unelevated=True,
                                unelevated_launcher=boom)
        popen.assert_not_called()  # no fallback to an elevated Popen

    def test_dir_link_prefers_junction_without_symlink_attempt(self):
        clone = self.tmp / "manual-clone"
        clone.mkdir()
        spec = cm.expected_specs()[0]
        self.assertEqual(spec.kind, "dir")
        with mock.patch.object(cm, "_junction", return_value=True) as junction, \
                mock.patch("os.symlink",
                           side_effect=AssertionError("symlink attempted")):
            self.assertEqual(
                cm.create_one_link(spec, self.live, clone), "junction")
        junction.assert_called_once()

    def test_set_privilege_enable_disable_and_not_assigned(self):
        kernel32, advapi32, records = make_fake_privilege_dlls()
        try:
            self.assertTrue(cm._set_privilege(
                advapi32, kernel32, "SeAssignPrimaryTokenPrivilege", True))
            self.assertTrue(cm._set_privilege(
                advapi32, kernel32, "SeAssignPrimaryTokenPrivilege", False))
        finally:
            ctypes.set_last_error(0)
        self.assertEqual(records["lookup"], "SeAssignPrimaryTokenPrivilege")
        self.assertEqual(records["adjust"],
                         [(999, 1, 100, 2, 0x2), (999, 1, 100, 2, 0)])
        self.assertEqual(records["closed"], [999, 999])

        # Token doesn't hold the privilege (ERROR_NOT_ALL_ASSIGNED).
        kernel32, advapi32, _records = make_fake_privilege_dlls(
            adjust_error=1300)
        try:
            self.assertFalse(cm._set_privilege(
                advapi32, kernel32, "SeAssignPrimaryTokenPrivilege", True))
        finally:
            ctypes.set_last_error(0)

    def test_scheduled_task_launch_creates_least_privilege_task(self):
        calls, xml_texts = [], []

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        def fake_run(args, **kwargs):
            calls.append(list(args))
            if "/XML" in args:
                xml_path = Path(args[args.index("/XML") + 1])
                xml_texts.append(xml_path.read_text(encoding="utf-16"))
            return Result()

        exe = self.live / EXE
        with mock.patch.object(cm.subprocess, "run", fake_run):
            result = cm._launch_via_scheduled_task(exe, self.live)
        self.assertEqual(result, 0)
        self.assertEqual([c[1] for c in calls], ["/Create", "/Run", "/Delete"])
        self.assertIn("<RunLevel>LeastPrivilege</RunLevel>", xml_texts[0])
        self.assertIn("<Command>%s</Command>" % exe, xml_texts[0])
        self.assertIn("<WorkingDirectory>%s</WorkingDirectory>" % self.live,
                      xml_texts[0])

    def test_unelevated_orchestrator_falls_back_to_scheduled_task(self):
        with mock.patch.object(cm, "_launch_via_explorer_token",
                               side_effect=OSError(1314, "boom")), \
                mock.patch.object(cm, "_launch_via_scheduled_task",
                                  return_value=0) as task_launch:
            self.assertEqual(
                cm._launch_unelevated_windows(Path("x") / EXE, Path("x")), 0)
        task_launch.assert_called_once_with(Path("x") / EXE, Path("x"))

    def test_unelevated_orchestrator_never_falls_back_to_elevated(self):
        with mock.patch.object(cm, "_launch_via_explorer_token",
                               side_effect=OSError(1314, "explorer boom")), \
                mock.patch.object(cm, "_launch_via_scheduled_task",
                                  side_effect=OSError("task boom")), \
                mock.patch.object(cm.subprocess, "Popen") as popen:
            with self.assertRaises(OSError) as caught:
                cm._launch_unelevated_windows(Path("x") / EXE, Path("x"))
        popen.assert_not_called()
        self.assertIn("explorer boom", str(caught.exception))
        self.assertIn("task boom", str(caught.exception))

    def test_launch_openmultiboxing_uses_exe_folder_as_cwd(self):
        folder = self.tmp / "manager"
        folder.mkdir()
        exe = folder / "OpenMultiBoxing-v11.7.0.exe"
        exe.write_bytes(b"fake omb")
        calls = []

        def fake_popen(args, cwd=None, env=None):
            calls.append((args, cwd, env))
            return object()

        self.assertEqual(cm.launch_openmultiboxing(exe, popen=fake_popen),
                         exe)
        self.assertEqual(calls[0][0], [str(exe)])
        self.assertEqual(calls[0][1], str(folder))
        self.assertIsNotNone(calls[0][2])
        self.assertNotIn("TCL_LIBRARY", calls[0][2])

    def test_launch_openmultiboxing_missing_exe_never_calls_popen(self):
        calls = []
        with self.assertRaises(FileNotFoundError):
            cm.launch_openmultiboxing(
                self.tmp / "OpenMultiBoxing-v1.0.0.exe",
                popen=lambda *a, **kw: calls.append(a))
        self.assertEqual(calls, [])

    def test_launch_openmultiboxing_unelevated_never_falls_back(self):
        folder = self.tmp / "manager"
        folder.mkdir()
        exe = folder / "OpenMultiBoxing-v11.7.0.exe"
        exe.write_bytes(b"fake omb")
        calls = []

        def fake_launcher(path, cwd):
            calls.append((path, cwd))
            return 4242

        with mock.patch.object(cm.subprocess, "Popen") as popen:
            cm.launch_openmultiboxing(exe, unelevated=True,
                                      unelevated_launcher=fake_launcher)
        self.assertEqual(calls, [(exe, folder)])
        popen.assert_not_called()

        def boom(path, cwd):
            raise OSError(5, "Access is denied")

        with mock.patch.object(cm.subprocess, "Popen") as popen:
            with self.assertRaises(OSError):
                cm.launch_openmultiboxing(exe, unelevated=True,
                                          unelevated_launcher=boom)
        popen.assert_not_called()

    def test_clean_child_env_strips_manager_tcl_vars_and_mei_path(self):
        # A frozen manager's pyi_rth__tkinter hook sets these in its own
        # environment; inheriting them makes OpenMultiBoxing's bundled
        # Tcl 9.1 source the manager's Tcl 8.6 init.tcl and fail.
        mei = r"C:\Users\rob\AppData\Local\Temp\_MEI00006b782"
        source = {
            "TCL_LIBRARY": mei + r"\_tcl_data",
            "TK_LIBRARY": mei + r"\_tk_data",
            "TCLLIBPATH": mei,
            "PYTHONHOME": mei,
            "PYTHONPATH": mei,
            "PATH": os.pathsep.join([mei, r"C:\Windows\System32",
                                     r"C:\Games"]),
            "SomeOtherVar": "keep-me",
        }
        cleaned = cm._clean_child_env(source)
        for name in ("TCL_LIBRARY", "TK_LIBRARY", "TCLLIBPATH",
                     "PYTHONHOME", "PYTHONPATH"):
            self.assertNotIn(name, cleaned)
        self.assertEqual(cleaned["SomeOtherVar"], "keep-me")
        self.assertEqual(cleaned["PATH"],
                         os.pathsep.join([r"C:\Windows\System32",
                                          r"C:\Games"]))
        self.assertIn("TCL_LIBRARY", source)  # caller's dict untouched

    def test_environment_block_text(self):
        nul = chr(0)
        self.assertEqual(cm._environment_block_text({"A": "1", "B": "2"}),
                         "A=1" + nul + "B=2" + nul + nul)

    @unittest.skipUnless(os.name == "nt", "wide-char environment block")
    def test_unicode_environment_block_roundtrip(self):
        env = cm._clean_child_env({"TCL_LIBRARY": "x", "A": "1"})
        buffer = cm._unicode_environment_block(env)
        text = cm._environment_block_text(env)
        raw = ctypes.string_at(ctypes.addressof(buffer), len(text) * 2)
        self.assertEqual(raw.decode("utf-16-le"), text)
        self.assertNotIn("TCL_LIBRARY", text)

    def test_launch_openmultiboxing_strips_tcl_env_from_child(self):
        folder = self.tmp / "manager"
        folder.mkdir()
        exe = folder / "OpenMultiBoxing-v11.7.0.exe"
        exe.write_bytes(b"fake omb")
        seen = {}

        def fake_popen(args, cwd=None, env=None):
            seen["args"], seen["cwd"], seen["env"] = args, cwd, env
            return object()

        polluted = {
            "TCL_LIBRARY": r"C:\Temp\_MEI00006b782\_tcl_data",
            "TK_LIBRARY": r"C:\Temp\_MEI00006b782\_tk_data",
            "PYTHONPATH": r"C:\Temp\_MEI00006b782",
        }
        with mock.patch.dict(os.environ, polluted):
            cm.launch_openmultiboxing(exe, popen=fake_popen)
        self.assertEqual(seen["args"], [str(exe)])
        self.assertEqual(seen["cwd"], str(folder))
        for name in polluted:
            self.assertNotIn(name, seen["env"])
        self.assertIn("PATH", seen["env"])  # the rest of the env survives

    def test_partition_launchable(self):
        cm.create_clone(self.live, 1, self.history)
        stub = self.tmp / "MyWoW9"
        stub.mkdir()
        ready, missing = cm.partition_launchable([stub, self.clone(1)])
        self.assertEqual(ready, [self.clone(1)])
        self.assertEqual(missing, [stub])

    # -- OpenMultiBoxing detection --------------------------------------------

    def test_matching_processes_glob(self):
        procs = [(30, "Wow.exe"), (10, "OpenMultiBoxing-v11.7.0.exe"),
                 (11, "openmultiboxing.exe"), (12, "NotOpenMultiBoxing.exe")]
        self.assertEqual(
            [pid for pid, _name in cm.matching_processes(procs)], [10, 11])
        self.assertEqual(
            [pid for pid, _name in
             cm.matching_processes(procs, "OpenMultiBoxing.exe")], [11])

    def test_matching_processes_excludes_self(self):
        procs = [(99, "OMB-CloneManager.exe"),
                 (98, "OpenMultiBoxingCloneManager.exe"),
                 (10, "OpenMultiBoxing-v11.7.0.exe"),
                 (95, "OpenMultiBoxing.exe")]
        # Own exe names never count (any manager instance, current or
        # pre-rename); own pid is excluded even under the real
        # OpenMultiBoxing name.
        self.assertEqual(
            [pid for pid, _n in cm.matching_processes(procs)], [10, 95])
        self.assertEqual(
            [pid for pid, _n in
             cm.matching_processes(procs, exclude_pids={95})], [10])

    def test_find_sibling_openmultiboxing_picks_highest_version(self):
        folder = self.tmp / "manager"
        folder.mkdir()
        for name in ("OpenMultiBoxing-v11.6.0.exe",
                     "OpenMultiBoxing-v11.7.0.exe",
                     "OpenMultiBoxing-v2.0.0.exe",
                     "OpenMultiBoxing.exe",
                     "OpenMultiBoxingCloneManager.exe",
                     "OMB-CloneManager.exe",
                     "NotOpenMultiBoxing.exe"):
            (folder / name).write_bytes(b"x")
        (folder / "OpenMultiBoxing-v99.0.0.exe").mkdir()  # a directory
        self.assertEqual(cm.find_sibling_openmultiboxing(folder),
                         folder / "OpenMultiBoxing-v11.7.0.exe")
        candidates = cm.sibling_openmultiboxing_candidates(folder)
        self.assertEqual(candidates[0].name, "OpenMultiBoxing-v11.7.0.exe")
        self.assertNotIn("OpenMultiBoxingCloneManager.exe",
                         [p.name for p in candidates])
        self.assertNotIn("OMB-CloneManager.exe",
                         [p.name for p in candidates])

    def test_sibling_openmultiboxing_ignores_own_executable(self):
        folder = self.tmp / "manager"
        folder.mkdir()
        exe = folder / "OpenMultiBoxing-v11.7.0.exe"
        exe.write_bytes(b"x")
        with mock.patch.object(sys, "executable", str(exe)):
            self.assertIsNone(cm.find_sibling_openmultiboxing(folder))

    def test_resolve_openmultiboxing_executable_prefers_selection(self):
        sibling_dir = self.tmp / "manager"
        sibling_dir.mkdir()
        (sibling_dir / "OpenMultiBoxing-v11.7.0.exe").write_bytes(b"x")
        custom = self.tmp / "elsewhere" / "MyBoxing.exe"
        custom.parent.mkdir()
        custom.write_bytes(b"x")
        # A selected exe wins even when its name is not OpenMultiBoxing*.
        self.assertEqual(
            cm.resolve_openmultiboxing_executable(custom, sibling_dir),
            custom)
        self.assertEqual(
            cm.resolve_openmultiboxing_executable(None, sibling_dir),
            sibling_dir / "OpenMultiBoxing-v11.7.0.exe")

    def test_resolve_openmultiboxing_executable_falls_back_to_sibling(self):
        sibling_dir = self.tmp / "manager"
        sibling_dir.mkdir()
        sibling = sibling_dir / "OpenMultiBoxing-v11.7.0.exe"
        sibling.write_bytes(b"x")
        manager_exe = sibling_dir / "OMB-CloneManager.exe"
        manager_exe.write_bytes(b"x")
        logs = []
        resolved = cm.resolve_openmultiboxing_executable(
            self.tmp / "missing" / "OpenMultiBoxing-v1.0.0.exe",
            sibling_dir, log=logs.append)
        self.assertEqual(resolved, sibling)
        self.assertTrue(any("not found" in m for m in logs))
        # Selecting the manager itself also falls back to the sibling.
        self.assertEqual(
            cm.resolve_openmultiboxing_executable(manager_exe, sibling_dir),
            sibling)
        # Nothing configured and no sibling -> None.
        self.assertIsNone(cm.resolve_openmultiboxing_executable(
            None, self.tmp / "empty"))
        self.assertIsNone(cm.resolve_openmultiboxing_executable(
            self.tmp / "missing.exe", self.tmp / "empty"))

    def test_resolve_openmultiboxing_executable_falls_back_to_running(self):
        # Opened outside the manager: no selection, no sibling, but the
        # running process's own exe path is known.
        empty = self.tmp / "empty"
        empty.mkdir()
        running = self.tmp / "elsewhere" / "OpenMultiBoxing-v11.7.0.exe"
        running.parent.mkdir()
        running.write_bytes(b"x")
        self.assertEqual(
            cm.resolve_openmultiboxing_executable(
                None, empty, running_exe=running), running)
        logs = []
        self.assertEqual(
            cm.resolve_openmultiboxing_executable(
                self.tmp / "missing.exe", empty, log=logs.append,
                running_exe=running), running)
        self.assertTrue(any("not found" in m for m in logs))
        # A missing running path is ignored.
        self.assertIsNone(cm.resolve_openmultiboxing_executable(
            None, empty, running_exe=self.tmp / "gone.exe"))
        # Selection still wins over the running path, sibling over it too.
        custom = self.tmp / "pick" / "MyBoxing.exe"
        custom.parent.mkdir()
        custom.write_bytes(b"x")
        self.assertEqual(
            cm.resolve_openmultiboxing_executable(
                custom, empty, running_exe=running), custom)
        sibling_dir = self.tmp / "manager"
        sibling_dir.mkdir()
        sibling = sibling_dir / "OpenMultiBoxing-v11.7.0.exe"
        sibling.write_bytes(b"x")
        self.assertEqual(
            cm.resolve_openmultiboxing_executable(
                None, sibling_dir, running_exe=running), sibling)

    def test_running_openmultiboxing_executable_uses_image_path(self):
        exe = self.tmp / "OpenMultiBoxing" / "OpenMultiBoxing-v11.7.0.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"x")
        processes = [(42, "OpenMultiBoxing-v11.7.0.exe")]
        with mock.patch.object(cm, "process_image_path",
                               return_value=exe) as lookup:
            self.assertEqual(
                cm.running_openmultiboxing_executable(processes), exe)
        lookup.assert_called_once_with(42)
        with mock.patch.object(cm, "process_image_path", return_value=None):
            self.assertIsNone(
                cm.running_openmultiboxing_executable(processes))
        self.assertIsNone(cm.running_openmultiboxing_executable([]))

    @unittest.skipUnless(os.name == "nt", "Windows process image query")
    def test_process_image_path_includes_self(self):
        path = cm.process_image_path(os.getpid())
        self.assertIsNotNone(path)
        self.assertTrue(path.is_file())
        self.assertTrue(path.name.lower().endswith("python.exe"))
        self.assertIsNone(cm.process_image_path(2 ** 30))

    def test_detect_openmultiboxing_also_names_custom_exe(self):
        procs = [(1, "CustomBox.exe"), (2, "OpenMultiBoxing-v11.7.0.exe"),
                 (3, "OpenMultiBoxingCloneManager.exe"), (4, "Wow.exe"),
                 (5, "OMB-CloneManager.exe")]
        with mock.patch.object(cm, "_enumerate_processes",
                               return_value=procs):
            self.assertEqual(
                cm.detect_openmultiboxing(also_names=("CustomBox.EXE",)),
                [(1, "CustomBox.exe"), (2, "OpenMultiBoxing-v11.7.0.exe")])
            # A name already matched by the pattern is not duplicated.
            self.assertEqual(
                cm.detect_openmultiboxing(
                    also_names=("OpenMultiBoxing-v11.7.0.exe",)),
                [(2, "OpenMultiBoxing-v11.7.0.exe")])

    @unittest.skipUnless(os.name == "nt", "Windows process snapshot")
    def test_enumerate_processes_includes_self(self):
        names = {pid: name for pid, name in cm._enumerate_processes()}
        self.assertIn(os.getpid(), names)
        self.assertEqual(
            cm.detect_openmultiboxing("definitely-not-running-xyz*.exe"), [])

    # -- renamed live folder / legacy clones --------------------------------

    def test_legacy_clone_repaired_after_source_renamed(self):
        live = make_live_wo_wow(self.tmp, name="Wow")
        cm.create_clone(live, 1, self.history)
        legacy = self.tmp / "Wow1"
        self.assertTrue((legacy / "Data").exists())

        renamed = self.tmp / "RenamedWoW"
        os.rename(live, renamed)
        # Old relative links now dangle: ..\Wow\Data no longer exists.
        self.assertFalse((legacy / "Data").exists())

        found = cm.discover_clones(renamed)
        self.assertEqual([c.path.name for c in found], ["Wow1"])
        self.assertTrue(found[0].legacy)

        cm.repair_clone(renamed, legacy, self.history)
        self.assertEqual(
            cm.Path(os.path.realpath(legacy / "Data")),
            cm.Path(os.path.realpath(renamed / "Data")))
        self.assertEqual((legacy / "Data" / "patch.mpq").read_text(), "data")

    # -- undo stack ordering --------------------------------------------------

    def test_undo_unwinds_in_reverse_order(self):
        cm.create_clone(self.live, 1, self.history)
        cm.create_clone(self.live, 2, self.history)
        cm.undo_last(self.history)
        self.assertFalse(self.clone(2).exists())
        self.assertTrue(self.clone(1).is_dir())
        cm.undo_last(self.history)
        self.assertFalse(self.clone(1).exists())
        self.assertIsNone(cm.undo_last(self.history))

    def test_application_dir_frozen_uses_exe_folder(self):
        fake_exe = self.tmp / "Some Folder" / "OMB-CloneManager.exe"
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", str(fake_exe)):
            self.assertEqual(cm._application_dir(),
                             fake_exe.resolve().parent)
        self.assertEqual(cm._application_dir(),
                         Path(cm.__file__).resolve().parent)

    def test_settings_roundtrip_remembers_last_source(self):
        settings_file = self.tmp / "settings.json"
        with mock.patch.object(cm, "SETTINGS_FILE", settings_file):
            self.assertEqual(cm.load_settings(), {})  # missing file -> {}
            cm.save_settings({"last_source": str(self.live),
                              "launch_delay_seconds": 7})
            loaded = cm.load_settings()
        self.assertEqual(loaded["last_source"], str(self.live))
        self.assertEqual(loaded["launch_delay_seconds"], 7)

    def test_history_persists_to_disk(self):
        cm.create_clone(self.live, 1, self.history)
        reloaded = cm.HistoryStore(self.tmp / "hist")
        self.assertEqual(len(reloaded.entries), 1)
        self.assertEqual(reloaded.peek().clone_name, "MyWoW1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
