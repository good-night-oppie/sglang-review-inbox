import gc
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import watchdog  # noqa: E402


def _kill_pid(pid):
    if not pid or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        for killer in (lambda p: os.killpg(p, signal.SIGKILL), lambda p: os.kill(p, signal.SIGKILL)):
            try:
                killer(pid)
            except OSError:
                pass


def _pid_alive(pid):
    if not pid or pid <= 0:
        return False
    if os.name == "nt":
        res = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return f'"{pid}"' in (res.stdout or "")
    try:
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        if waited_pid == pid:
            return False
    except OSError:
        pass
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.exists():
        try:
            raw = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen != -1:
                state = raw[rparen + 2 : rparen + 3]
                return state not in ("Z", "X", "x")
        except OSError:
            return False
    try:
        res = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        if res.returncode != 0:
            return False
        stat_str = (res.stdout or "").strip()
        return bool(stat_str) and stat_str[:1] not in ("Z", "X", "x")
    except OSError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _wait_pid_dead(pid, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


def _make_wrapper(directory: Path, py_script: Path) -> Path:
    if os.name == "nt":
        wrapper = directory / "fake_pm2.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = directory / "fake_pm2"
        wrapper.write_text(f'#!/bin/sh\n"{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper


def _run_in_thread(fn, join_timeout):
    outcome = {}

    def target():
        try:
            outcome["result"] = fn()
        except BaseException as exc:  # noqa: BLE001
            outcome["error"] = exc

    worker = threading.Thread(target=target, daemon=True)
    t0 = time.monotonic()
    worker.start()
    worker.join(timeout=join_timeout)
    outcome["elapsed"] = time.monotonic() - t0
    outcome["alive"] = worker.is_alive()
    return worker, outcome


class WatchdogProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.pids_file = self.dir / "spawned.pids"

    def _cleanup_recorded_pids(self):
        if self.pids_file.exists():
            pids = [int(x.strip()) for x in self.pids_file.read_text(encoding="utf-8").splitlines() if x.strip().isdigit()]
            for pid in reversed(pids):
                if _pid_alive(pid):
                    _kill_pid(pid)

    def tearDown(self):
        self._cleanup_recorded_pids()

    def test_1_cmd_wrapper_grandchild_holding_pipes_times_out_and_kills_tree(self):
        grandchild_file = self.dir / "grandchild.pids"
        child_py = self.dir / "hold_pipe_child.py"
        child_py.write_text(
            "import os, subprocess, sys, time\n"
            f"all_pids = {str(self.pids_file)!r}\n"
            f"gc_pids = {str(grandchild_file)!r}\n"
            "with open(all_pids, 'a', encoding='utf-8') as f:\n"
            "    f.write(f'{os.getpid()}\\n')\n"
            "    f.flush()\n"
            "if len(sys.argv) > 1 and sys.argv[1] == '--grandchild':\n"
            "    with open(gc_pids, 'a', encoding='utf-8') as f:\n"
            "        f.write(f'{os.getpid()}\\n')\n"
            "        f.flush()\n"
            "    time.sleep(60)\n"
            "else:\n"
            "    p = subprocess.Popen([sys.executable, __file__, '--grandchild'], close_fds=False)\n"
            "    p.wait()\n",
            encoding="utf-8",
        )
        wrapper = _make_wrapper(self.dir, child_py)
        with mock.patch.object(watchdog, "PM2", wrapper):
            worker, out = _run_in_thread(lambda: watchdog.pm2("jlist", timeout=1.2), join_timeout=15.0)
            try:
                self.assertFalse(
                    out["alive"],
                    f"watchdog.pm2('jlist') hung waiting on grandchild pipe holder (elapsed={out['elapsed']:.2f}s)",
                )
                self.assertIsInstance(out.get("error"), subprocess.TimeoutExpired)
                self.assertTrue(grandchild_file.exists(), "grandchild should have started and recorded its PID")
                grandchild_pids = [int(x) for x in grandchild_file.read_text(encoding="utf-8").splitlines() if x.strip().isdigit()]
                self.assertTrue(grandchild_pids)
                for pid in grandchild_pids:
                    self.assertTrue(_wait_pid_dead(pid, timeout=3.0), f"grandchild PID {pid} should be killed by tree termination")
            finally:
                self._cleanup_recorded_pids()
                worker.join(timeout=2.0)

    def test_2_detached_pipe_holder_exits_within_bounded_communicate(self):
        daemon_file = self.dir / "daemon.pid"
        det_py = self.dir / "detached_holder.py"
        det_py.write_text(
            "import os, subprocess, sys, time\n"
            f"all_pids = {str(self.pids_file)!r}\n"
            f"daemon_pid = {str(daemon_file)!r}\n"
            "with open(all_pids, 'a', encoding='utf-8') as f:\n"
            "    f.write(f'{os.getpid()}\\n')\n"
            "    f.flush()\n"
            "mode = sys.argv[1] if len(sys.argv) > 1 else 'top'\n"
            "if mode == '--daemon':\n"
            "    with open(daemon_pid, 'w', encoding='utf-8') as f:\n"
            "        f.write(str(os.getpid()))\n"
            "        f.flush()\n"
            "    time.sleep(60)\n"
            "elif mode == '--mid':\n"
            "    kw = {'close_fds': False}\n"
            "    if os.name == 'nt':\n"
            "        kw['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP\n"
            "    else:\n"
            "        kw['start_new_session'] = True\n"
            "    subprocess.Popen([sys.executable, __file__, '--daemon'], **kw)\n"
            "    sys.exit(0)\n"
            "else:\n"
            "    subprocess.run([sys.executable, __file__, '--mid'], close_fds=False)\n"
            "    time.sleep(60)\n",
            encoding="utf-8",
        )
        wrapper = _make_wrapper(self.dir, det_py)
        thread_errors = []
        orig_excepthook = threading.excepthook

        def capture_excepthook(args):
            thread_errors.append(args)

        threading.excepthook = capture_excepthook
        try:
            with warnings.catch_warnings(record=True) as caught_warnings:
                warnings.simplefilter("always", ResourceWarning)
                with mock.patch.object(watchdog, "PM2", wrapper):
                    det_pid = None
                    worker, out = _run_in_thread(lambda: watchdog.pm2("jlist", timeout=1.2), join_timeout=15.0)
                    try:
                        self.assertFalse(
                            out["alive"],
                            f"watchdog.pm2('jlist') hung in communicate() when detached daemon kept pipe open (elapsed={out['elapsed']:.2f}s)",
                        )
                        self.assertIsInstance(out.get("error"), subprocess.TimeoutExpired)
                        self.assertTrue(daemon_file.exists(), "detached daemon must have launched before timeout")
                        det_pid = int(daemon_file.read_text(encoding="utf-8").strip())
                        self.assertTrue(_pid_alive(det_pid), "detached daemon must still be alive holding pipe when communicate() returns")
                    finally:
                        self._cleanup_recorded_pids()
                        if det_pid:
                            _wait_pid_dead(det_pid, timeout=3.0)
                        worker.join(timeout=2.0)
                        time.sleep(0.05)
                        gc.collect()
                res_warnings = [w for w in caught_warnings if issubclass(w.category, ResourceWarning)]
                self.assertEqual(res_warnings, [], f"unexpected ResourceWarnings: {res_warnings!r}")
            self.assertEqual(thread_errors, [], f"unexpected reader-thread tracebacks: {thread_errors!r}")
        finally:
            threading.excepthook = orig_excepthook

    def test_3_main_recovery_timeout_and_devnull_pipe_isolation_log_cleanly(self):
        calls_file = self.dir / "calls.log"
        data_dir = self.dir / "data"
        log_file = data_dir / "watchdog.log"
        strikes_file = data_dir / "watchdog-strikes"
        recover_py = self.dir / "fake_recover_pm2.py"
        recover_py.write_text(
            "import os, subprocess, sys, time\n"
            f"all_pids = {str(self.pids_file)!r}\n"
            f"calls = {str(calls_file)!r}\n"
            "with open(all_pids, 'a', encoding='utf-8') as f:\n"
            "    f.write(f'{os.getpid()}\\n')\n"
            "    f.flush()\n"
            "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
            "if cmd == '--daemon':\n"
            "    time.sleep(60)\n"
            "    sys.exit(0)\n"
            "with open(calls, 'a', encoding='utf-8') as f:\n"
            "    f.write(cmd + '\\n')\n"
            "    f.flush()\n"
            "kw = {'close_fds': False}\n"
            "if os.name == 'nt':\n"
            "    kw['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP\n"
            "else:\n"
            "    kw['start_new_session'] = True\n"
            "subprocess.Popen([sys.executable, __file__, '--daemon'], **kw)\n"
            "if cmd == 'resurrect-fast':\n"
            "    sys.exit(0)\n"
            "time.sleep(60)\n",
            encoding="utf-8",
        )
        wrapper = _make_wrapper(self.dir, recover_py)
        orig_pm2 = watchdog.pm2

        def fast_pm2(*args, **kwargs):
            kwargs["timeout"] = 1.2
            return orig_pm2(*args, **kwargs)

        with (
            mock.patch.object(watchdog, "DATA", data_dir),
            mock.patch.object(watchdog, "LOG", log_file),
            mock.patch.object(watchdog, "STRIKES", strikes_file),
            mock.patch.object(watchdog, "PM2", wrapper),
            mock.patch.object(watchdog, "pm2", side_effect=fast_pm2),
        ):
            worker, out = _run_in_thread(watchdog.main, join_timeout=25.0)
            try:
                self.assertFalse(
                    out["alive"],
                    f"watchdog.main() hung during jlist/resurrect timeout (elapsed={out['elapsed']:.2f}s)",
                )
                self.assertIsNone(out.get("error"), f"watchdog.main() raised unhandled exception: {out.get('error')!r}")
                self.assertEqual(out.get("result"), 1)
                self.assertTrue(calls_file.exists(), "both jlist and resurrect must have been invoked")
                self.assertEqual(calls_file.read_text(encoding="utf-8").splitlines(), ["jlist", "resurrect"])
                self.assertTrue(log_file.exists(), "watchdog.log should be created")
                log_text = log_file.read_text(encoding="utf-8")
                self.assertIn("pm2 not answering (TimeoutExpired); pm2 resurrect", log_text)
                self.assertIn("pm2 resurrect failed (TimeoutExpired", log_text)
            finally:
                self._cleanup_recorded_pids()
                worker.join(timeout=2.0)

        # Also verify real subprocess DEVNULL isolation when recovery command spawns a live background daemon and exits 0 immediately
        with mock.patch.object(watchdog, "PM2", wrapper):
            worker2, out2 = _run_in_thread(lambda: watchdog.pm2("resurrect-fast", timeout=5.0), join_timeout=4.0)
            try:
                self.assertFalse(out2["alive"], "recovery command with DEVNULL must not wait on background daemon holding stdio")
                self.assertIsNone(out2.get("error"))
                self.assertEqual(out2["result"].returncode, 0)
            finally:
                self._cleanup_recorded_pids()
                worker2.join(timeout=1.0)

    def test_4_jlist_banners_log_lock_resilience_and_all_main_branches(self):
        data_dir = self.dir / "data4"
        log_file = data_dir / "watchdog.log"
        strikes_file = data_dir / "watchdog-strikes"

        # 1. Verify pm2() uses PIPE for jlist and DEVNULL for recovery commands
        seen_kwargs = []

        class FakeProc:
            def __init__(self, cmd, **kw):
                self.args = cmd
                self.pid = 999999
                self.returncode = 0
                seen_kwargs.append((cmd[1], kw))

            def wait(self, timeout=None):
                return 0

            def communicate(self, timeout=None):
                return ('[{"name": "jj-review-inbox", "pm2_env": {"status": "online"}}]', "")

        with mock.patch.object(subprocess, "Popen", side_effect=FakeProc):
            jres = watchdog.pm2("jlist", timeout=5)
            self.assertEqual(jres.returncode, 0)
            rres = watchdog.pm2("resurrect")
            self.assertEqual(rres.returncode, 0)
            self.assertIsNone(rres.stdout)
        self.assertEqual(seen_kwargs[0][0], "jlist")
        self.assertEqual(seen_kwargs[0][1]["stdout"], subprocess.PIPE)
        self.assertEqual(seen_kwargs[0][1]["stderr"], subprocess.PIPE)
        self.assertEqual(seen_kwargs[1][0], "resurrect")
        self.assertEqual(seen_kwargs[1][1]["stdin"], subprocess.DEVNULL)
        self.assertEqual(seen_kwargs[1][1]["stdout"], subprocess.DEVNULL)
        self.assertEqual(seen_kwargs[1][1]["stderr"], subprocess.DEVNULL)

        # 2. Verify app_status parses [PM2] cold-start banners, ANSI warnings, and nested [] with trailing notices
        cold_banner = "[PM2] Spawning PM2 daemon with pm2_home=C:\\pm2\n[PM2] PM2 Successfully daemonized\n[]\n"
        ansi_banner = '\x1b[31m\x1b[1m>>>> In-memory PM2 is out-of-date\x1b[0m\n[{"name": "jj-review-inbox", "pm2_env": {"status": "online"}}]\n'
        trailing_nested = '[{"name": "jj-review-inbox", "pm2_env": {"status": "online", "args": []}}]\n[PM2] trailing notice\n'
        inline_nested = '[PM2] prefix[{"name": "jj-review-inbox", "pm2_env": {"status": "online", "args": []}}][PM2] suffix []'
        with mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, cold_banner, "")):
            self.assertIsNone(watchdog.app_status())
        with mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, ansi_banner, "")):
            self.assertEqual(watchdog.app_status(), "online")
        with mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, trailing_nested, "")):
            self.assertEqual(watchdog.app_status(), "online")
        with mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, inline_nested, "")):
            self.assertEqual(watchdog.app_status(), "online")

        # 3. Verify non-zero jlist returncode triggers resurrect; resurrect failure returns 1; resurrect success resets strikes and returns 0
        with (
            mock.patch.object(watchdog, "DATA", data_dir),
            mock.patch.object(watchdog, "LOG", log_file),
            mock.patch.object(watchdog, "STRIKES", strikes_file),
        ):
            watchdog.strikes(2)
            with mock.patch.object(
                watchdog,
                "pm2",
                side_effect=[
                    subprocess.CompletedProcess(["pm2", "jlist"], 1, "[]", "err"),
                    subprocess.CompletedProcess(["pm2", "resurrect"], 2, None, None),
                ],
            ):
                self.assertEqual(watchdog.main(), 1)
                self.assertEqual(watchdog.strikes(), 2)
                text = log_file.read_text(encoding="utf-8")
                self.assertIn("pm2 not answering (RuntimeError); pm2 resurrect", text)
                self.assertIn("pm2 resurrect exited with code 2", text)
            with mock.patch.object(
                watchdog,
                "pm2",
                side_effect=[
                    subprocess.CompletedProcess(["pm2", "jlist"], 1, "[]", "err"),
                    subprocess.CompletedProcess(["pm2", "resurrect"], 0, None, None),
                ],
            ):
                self.assertEqual(watchdog.main(), 0)
                self.assertEqual(watchdog.strikes(), 0, "successful resurrect must reset stale strikes")

            # 4. Verify status is None -> pm2 start (failure returns 1, success resets strikes and returns 0)
            watchdog.strikes(1)
            with (
                mock.patch.object(watchdog, "app_status", return_value=None),
                mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "start"], 1, None, None)),
            ):
                self.assertEqual(watchdog.main(), 1)
                self.assertIn("pm2 start exited with code 1", log_file.read_text(encoding="utf-8"))
            with (
                mock.patch.object(watchdog, "app_status", return_value=None),
                mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "start"], 0, None, None)) as m_start,
            ):
                self.assertEqual(watchdog.main(), 0)
                self.assertEqual(watchdog.strikes(), 0, "successful start must reset stale strikes")
                self.assertEqual(m_start.call_args.args[0], "start")
                self.assertEqual(m_start.call_args.args[2:], ("--only", watchdog.APP))

            # 5. Verify status != "online" -> pm2 restart (exception returns 1, success resets strikes and returns 0)
            watchdog.strikes(1)
            with (
                mock.patch.object(watchdog, "app_status", return_value="errored"),
                mock.patch.object(watchdog, "pm2", side_effect=OSError("missing pm2")),
            ):
                self.assertEqual(watchdog.main(), 1)
                self.assertIn("pm2 restart failed (OSError: missing pm2)", log_file.read_text(encoding="utf-8"))
            with (
                mock.patch.object(watchdog, "app_status", return_value="errored"),
                mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "restart"], 0, None, None)),
            ):
                self.assertEqual(watchdog.main(), 0)
                self.assertEqual(watchdog.strikes(), 0)

            # 6. Verify healthy online + answers() == True resets prior strikes without writing new log lines
            log_file.unlink(missing_ok=True)
            watchdog.strikes(1)
            with (
                mock.patch.object(watchdog, "app_status", return_value="online"),
                mock.patch.object(watchdog, "answers", return_value=True),
            ):
                self.assertEqual(watchdog.main(), 0)
                self.assertEqual(watchdog.strikes(), 0)
                self.assertFalse(log_file.exists(), "healthy run must not write watchdog.log")

            # 7. Verify hung strikes: failed restart preserves strike count; succeeded restart resets strikes to 0
            with (
                mock.patch.object(watchdog, "app_status", return_value="online"),
                mock.patch.object(watchdog, "answers", return_value=False),
            ):
                self.assertEqual(watchdog.main(), 0)
                self.assertEqual(watchdog.strikes(), 1)
                with mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "restart"], 1, None, None)):
                    self.assertEqual(watchdog.main(), 1)
                    self.assertEqual(watchdog.strikes(), 2, "failed restart must not reset hung strikes")
                with mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "restart"], 0, None, None)):
                    self.assertEqual(watchdog.main(), 0)
                    self.assertEqual(watchdog.strikes(), 0, "successful restart resets hung strikes")

            # 8. Verify negative/corrupt strikes clamp to 0 and PermissionError during log rotation never aborts recovery
            strikes_file.write_text("-5", encoding="utf-8")
            self.assertEqual(watchdog.strikes(), 0)
            log_file.write_bytes(b"x" * 1_000_010)
            with (
                mock.patch.object(Path, "replace", side_effect=PermissionError("WinError 32: file in use")),
                mock.patch.object(watchdog, "app_status", return_value="stopped"),
                mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "restart"], 0, None, None)) as m_rec,
            ):
                self.assertEqual(watchdog.main(), 0)
                m_rec.assert_called_once_with("restart", watchdog.APP, timeout=120)


if __name__ == "__main__":
    unittest.main()
