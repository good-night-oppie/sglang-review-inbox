import ctypes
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
import uuid
import warnings
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import watchdog  # noqa: E402

if os.name == "nt":
    import ctypes.wintypes as wt

    _K32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _JOB_OBJECT_ASSIGN_PROCESS = 0x0001
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JOB_INFO_BASIC_PROCESS_ID_LIST = 3
    _JOB_INFO_EXTENDED_LIMIT = 9
    _PROCESS_TERMINATE = 0x0001
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _SYNCHRONIZE = 0x00100000
    _WAIT_TIMEOUT = 0x00000102
    _ERROR_MORE_DATA = 234

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wt.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wt.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wt.DWORD),
            ("SchedulingClass", wt.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _K32.GetCurrentProcess.argtypes = []
    _K32.GetCurrentProcess.restype = wt.HANDLE
    _K32.GetProcessHandleCount.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
    _K32.GetProcessHandleCount.restype = wt.BOOL
    _K32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
    _K32.CreateJobObjectW.restype = wt.HANDLE
    _K32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    _K32.SetInformationJobObject.restype = wt.BOOL
    _K32.QueryInformationJobObject.argtypes = [
        wt.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(wt.DWORD),
    ]
    _K32.QueryInformationJobObject.restype = wt.BOOL
    _K32.IsProcessInJob.argtypes = [wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.BOOL)]
    _K32.IsProcessInJob.restype = wt.BOOL
    _K32.TerminateJobObject.argtypes = [wt.HANDLE, wt.UINT]
    _K32.TerminateJobObject.restype = wt.BOOL
    _K32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _K32.OpenProcess.restype = wt.HANDLE
    _K32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    _K32.TerminateProcess.restype = wt.BOOL
    _K32.GetProcessTimes.argtypes = [
        wt.HANDLE,
        ctypes.POINTER(wt.FILETIME),
        ctypes.POINTER(wt.FILETIME),
        ctypes.POINTER(wt.FILETIME),
        ctypes.POINTER(wt.FILETIME),
    ]
    _K32.GetProcessTimes.restype = wt.BOOL
    _K32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    _K32.WaitForSingleObject.restype = wt.DWORD
    _K32.CloseHandle.argtypes = [wt.HANDLE]
    _K32.CloseHandle.restype = wt.BOOL

    def _win_creation_time(handle) -> int:
        c_ft, e_ft, k_ft, u_ft = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()
        if not _K32.GetProcessTimes(handle, ctypes.byref(c_ft), ctypes.byref(e_ft), ctypes.byref(k_ft), ctypes.byref(u_ft)):
            raise ctypes.WinError(ctypes.get_last_error())
        return (int(c_ft.dwHighDateTime) << 32) | int(c_ft.dwLowDateTime)

    class _WinTestJob:
        def __init__(self):
            self.name = f"Local\\watchdog-test-{os.getpid()}-{uuid.uuid4().hex}"
            self.handle = _K32.CreateJobObjectW(None, self.name)
            if not self.handle:
                raise ctypes.WinError(ctypes.get_last_error())
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not _K32.SetInformationJobObject(
                self.handle,
                _JOB_INFO_EXTENDED_LIMIT,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                err = ctypes.get_last_error()
                _K32.CloseHandle(self.handle)
                self.handle = None
                raise ctypes.WinError(err)

        def contains_handle(self, proc_handle) -> bool:
            if not self.handle or not proc_handle:
                return False
            in_job = wt.BOOL(False)
            if not _K32.IsProcessInJob(proc_handle, self.handle, ctypes.byref(in_job)):
                return False
            return bool(in_job.value)

        def active_pids(self) -> list[int]:
            if not self.handle:
                raise RuntimeError("Job object handle is closed")
            cap = 64
            while True:
                class _PID_LIST(ctypes.Structure):
                    _fields_ = [
                        ("NumberOfAssignedProcesses", wt.DWORD),
                        ("NumberOfProcessIdsInList", wt.DWORD),
                        ("ProcessIdList", ctypes.c_size_t * cap),
                    ]

                buf = _PID_LIST()
                ret_len = wt.DWORD(0)
                ok = _K32.QueryInformationJobObject(
                    self.handle,
                    _JOB_INFO_BASIC_PROCESS_ID_LIST,
                    ctypes.byref(buf),
                    ctypes.sizeof(buf),
                    ctypes.byref(ret_len),
                )
                if ok:
                    count = int(buf.NumberOfProcessIdsInList)
                    return [int(buf.ProcessIdList[i]) for i in range(count)]
                err = ctypes.get_last_error()
                if err == _ERROR_MORE_DATA and cap < 65536:
                    cap *= 2
                    continue
                raise ctypes.WinError(err)

        def terminate(self):
            if self.handle:
                _K32.TerminateJobObject(self.handle, 1)

        def close(self):
            if self.handle:
                _K32.TerminateJobObject(self.handle, 1)
                _K32.CloseHandle(self.handle)
                self.handle = None


def _current_handle_count() -> int:
    if os.name == "nt":
        cnt = wt.DWORD(0)
        if not _K32.GetProcessHandleCount(_K32.GetCurrentProcess(), ctypes.byref(cnt)):
            raise ctypes.WinError(ctypes.get_last_error())
        return int(cnt.value)
    fd_dir = Path("/proc/self/fd")
    if fd_dir.exists():
        try:
            return len(os.listdir(fd_dir))
        except OSError:
            pass
    return 0


def _posix_proc_token(pid: int) -> str | None:
    if not pid or pid <= 0:
        return None
    try:
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        if waited_pid == pid:
            return None
    except OSError:
        pass
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.exists():
        try:
            raw = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen == -1:
                return None
            fields = raw[rparen + 2 :].split()
            if len(fields) < 20 or fields[0] in ("Z", "X", "x"):
                return None
            return fields[19]
        except OSError:
            return None
    try:
        res = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True)
        if res.returncode != 0:
            return None
        line = (res.stdout or "").strip()
        if not line:
            return None
        parts = line.split(None, 1)
        if len(parts) < 2 or parts[0][:1] in ("Z", "X", "x"):
            return None
        return parts[1].strip()
    except OSError:
        return None


def _write_child_hook(directory: Path, job_name: str | None) -> Path:
    hook = directory / "_test_child_hook.py"
    hook.write_text(
        "import ctypes, os, subprocess, sys\n"
        "from pathlib import Path\n"
        f"JOB_NAME = {job_name!r}\n"
        "def _join_job():\n"
        "    if os.name != 'nt' or not JOB_NAME:\n"
        "        return\n"
        "    import ctypes.wintypes as wt\n"
        "    k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "    k32.OpenJobObjectW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]\n"
        "    k32.OpenJobObjectW.restype = wt.HANDLE\n"
        "    k32.IsProcessInJob.argtypes = [wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.BOOL)]\n"
        "    k32.IsProcessInJob.restype = wt.BOOL\n"
        "    k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]\n"
        "    k32.AssignProcessToJobObject.restype = wt.BOOL\n"
        "    k32.GetCurrentProcess.argtypes = []\n"
        "    k32.GetCurrentProcess.restype = wt.HANDLE\n"
        "    k32.CloseHandle.argtypes = [wt.HANDLE]\n"
        "    hj = k32.OpenJobObjectW(0x0005, False, JOB_NAME)\n"
        "    if hj:\n"
        "        try:\n"
        "            cur = k32.GetCurrentProcess()\n"
        "            in_job = wt.BOOL(False)\n"
        "            if k32.IsProcessInJob(cur, hj, ctypes.byref(in_job)) and not in_job.value:\n"
        "                k32.AssignProcessToJobObject(hj, cur)\n"
        "        finally:\n"
        "            k32.CloseHandle(hj)\n"
        "def _self_token():\n"
        "    if os.name == 'nt':\n"
        "        import ctypes.wintypes as wt\n"
        "        k32 = ctypes.WinDLL('kernel32', use_last_error=True)\n"
        "        k32.GetCurrentProcess.argtypes = []\n"
        "        k32.GetCurrentProcess.restype = wt.HANDLE\n"
        "        k32.GetProcessTimes.argtypes = [wt.HANDLE, ctypes.POINTER(wt.FILETIME), ctypes.POINTER(wt.FILETIME), ctypes.POINTER(wt.FILETIME), ctypes.POINTER(wt.FILETIME)]\n"
        "        k32.GetProcessTimes.restype = wt.BOOL\n"
        "        c, e, k, u = wt.FILETIME(), wt.FILETIME(), wt.FILETIME(), wt.FILETIME()\n"
        "        k32.GetProcessTimes(k32.GetCurrentProcess(), ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u))\n"
        "        return str((int(c.dwHighDateTime) << 32) | int(c.dwLowDateTime))\n"
        "    stat_p = Path('/proc/self/stat')\n"
        "    if stat_p.exists():\n"
        "        raw = stat_p.read_text(encoding='utf-8', errors='replace')\n"
        "        return raw[raw.rfind(')') + 2:].split()[19]\n"
        "    res = subprocess.run(['ps', '-o', 'lstart=', '-p', str(os.getpid())], capture_output=True, text=True)\n"
        "    return (res.stdout or '').strip()\n"
        "def register(*paths):\n"
        "    _join_job()\n"
        "    rec = f'{os.getpid()}|{_self_token()}\\n'\n"
        "    for p in paths:\n"
        "        if p:\n"
        "            with open(p, 'a', encoding='utf-8') as f:\n"
        "                f.write(rec)\n"
        "                f.flush()\n",
        encoding="utf-8",
    )
    return hook


def _make_wrapper(directory: Path, py_script: Path) -> Path:
    if os.name == "nt":
        wrapper = directory / f"{py_script.stem}.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
    else:
        wrapper = directory / f"{py_script.stem}.sh"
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

    worker = threading.Thread(target=target, daemon=True, name="watchdog-test-call")
    t0 = time.monotonic()
    worker.start()
    worker.join(timeout=join_timeout)
    outcome["elapsed"] = time.monotonic() - t0
    outcome["alive"] = worker.is_alive()
    return worker, outcome


def _parse_records(path: Path) -> list[tuple[int, str]]:
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or "|" not in s:
            continue
        pid_s, token = s.split("|", 1)
        if pid_s.isdigit() and token:
            records.append((int(pid_s), token))
    return records


class WatchdogProcessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.pids_file = self.dir / "spawned.pids"
        self._verified_handles: dict[tuple[int, str], int] = {}
        self.job = _WinTestJob() if os.name == "nt" else None
        _write_child_hook(self.dir, self.job.name if self.job else None)
        # These tests are about pm2 handling. Never poll the live dashboard after a
        # mocked recovery, and keep state/log/strikes out of the real data dir.
        isolated = self.dir / "isolated-data"
        for patch in (
            mock.patch.object(watchdog, "ready", return_value=True),
            mock.patch.object(watchdog, "DATA", isolated),
            mock.patch.object(watchdog, "LOG", isolated / "watchdog.log"),
            mock.patch.object(watchdog, "STRIKES", isolated / "watchdog-strikes"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _close_verified_handles(self):
        if os.name == "nt":
            for h in self._verified_handles.values():
                _K32.CloseHandle(h)
        self._verified_handles.clear()

    def _resolve_win_handle(self, pid: int, token: str, require_job: bool = True):
        key = (pid, token)
        cached = self._verified_handles.get(key)
        if cached is not None:
            return cached
        if not pid or pid <= 0 or not token.isdigit():
            return None
        access = _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE | _PROCESS_TERMINATE
        h = _K32.OpenProcess(access, False, pid)
        if not h:
            return None
        try:
            if require_job and self.job is not None and not self.job.contains_handle(h):
                _K32.CloseHandle(h)
                return None
            if _win_creation_time(h) != int(token):
                _K32.CloseHandle(h)
                return None
        except OSError:
            _K32.CloseHandle(h)
            return None
        self._verified_handles[key] = h
        return h

    def _record_alive(self, pid: int, token: str) -> bool:
        if os.name == "nt":
            h = self._resolve_win_handle(pid, token, require_job=True)
            if h is None:
                return False
            return _K32.WaitForSingleObject(h, 0) == _WAIT_TIMEOUT
        return _posix_proc_token(pid) == token

    def _wait_record_dead(self, pid: int, token: str, timeout: float = 3.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._record_alive(pid, token):
                return True
            time.sleep(0.05)
        return not self._record_alive(pid, token)

    def _cleanup_recorded_pids(self):
        records = _parse_records(self.pids_file)
        if os.name == "nt":
            for pid, token in reversed(records):
                h = self._resolve_win_handle(pid, token, require_job=True)
                if h is not None and _K32.WaitForSingleObject(h, 0) == _WAIT_TIMEOUT:
                    _K32.TerminateProcess(h, 1)
            if self.job is not None:
                self.job.terminate()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and self.job.active_pids():
                    time.sleep(0.02)
        else:
            for pid, token in reversed(records):
                if _posix_proc_token(pid) == token:
                    for killer in (lambda p: os.killpg(p, signal.SIGKILL), lambda p: os.kill(p, signal.SIGKILL)):
                        try:
                            killer(pid)
                        except OSError:
                            pass

    def tearDown(self):
        try:
            self._cleanup_recorded_pids()
            if self.job is not None:
                self.assertEqual(self.job.active_pids(), [], "all test subprocesses in Windows Job Object must exit")
        finally:
            self._close_verified_handles()
            if self.job is not None:
                self.job.close()

    def test_1_cmd_wrapper_grandchild_holding_pipes_times_out_and_kills_tree(self):
        grandchild_file = self.dir / "grandchild.pids"
        child_py = self.dir / "hold_pipe_child.py"
        child_py.write_text(
            "import subprocess, sys, time\n"
            "import _test_child_hook\n"
            f"all_pids = {str(self.pids_file)!r}\n"
            f"gc_pids = {str(grandchild_file)!r}\n"
            "if len(sys.argv) > 1 and sys.argv[1] == '--grandchild':\n"
            "    _test_child_hook.register(all_pids, gc_pids)\n"
            "    time.sleep(60)\n"
            "else:\n"
            "    _test_child_hook.register(all_pids)\n"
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
                grandchild_records = _parse_records(grandchild_file)
                self.assertTrue(grandchild_records, "grandchild should have started and recorded its PID+token")
                for pid, token in grandchild_records:
                    self.assertTrue(
                        self._wait_record_dead(pid, token, timeout=3.0),
                        f"grandchild PID {pid} should be killed by tree termination",
                    )
            finally:
                self._cleanup_recorded_pids()
                worker.join(timeout=2.0)

    def test_2_detached_pipe_holder_exits_and_releases_reader_threads_and_handles(self):
        daemon_file = self.dir / "daemon.pid"
        det_py = self.dir / "detached_holder.py"
        det_py.write_text(
            "import os, pathlib, subprocess, sys, time\n"
            "import _test_child_hook\n"
            f"all_pids = {str(self.pids_file)!r}\n"
            f"daemon_pid = {str(daemon_file)!r}\n"
            "mode = sys.argv[-1] if len(sys.argv) > 1 else 'top'\n"
            "if mode == '--daemon':\n"
            "    _test_child_hook.register(all_pids, daemon_pid)\n"
            "    time.sleep(60)\n"
            "elif mode == '--mid':\n"
            "    _test_child_hook.register(all_pids)\n"
            "    kw = {'close_fds': False}\n"
            "    if os.name == 'nt':\n"
            "        kw['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP\n"
            "    else:\n"
            "        kw['start_new_session'] = True\n"
            "    subprocess.Popen([sys.executable, __file__, '--daemon'], **kw)\n"
            "    dp = pathlib.Path(daemon_pid)\n"
            "    dl = time.monotonic() + 2.0\n"
            "    while time.monotonic() < dl and (not dp.exists() or dp.stat().st_size == 0):\n"
            "        time.sleep(0.01)\n"
            "    sys.exit(0)\n"
            "elif mode == '--cold-start':\n"
            "    _test_child_hook.register(all_pids)\n"
            "    subprocess.run([sys.executable, __file__, '--mid'], close_fds=False)\n"
            "    sys.stdout.write('[PM2] Spawning PM2 daemon\\n[]\\n')\n"
            "    sys.stdout.flush()\n"
            "    sys.exit(0)\n"
            "else:\n"
            "    _test_child_hook.register(all_pids)\n"
            "    subprocess.run([sys.executable, __file__, '--mid'], close_fds=False)\n"
            "    time.sleep(60)\n",
            encoding="utf-8",
        )
        wrapper = _make_wrapper(self.dir, det_py)

        # Warm up Python subprocess + threading internals once so baseline handle count reflects steady state
        warm = subprocess.Popen(
            [sys.executable, "-c", "pass"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        warm.communicate(timeout=5)
        warm.wait(timeout=5)
        del warm
        warm_th, _ = _run_in_thread(lambda: None, 2.0)
        warm_th.join(timeout=2.0)
        del warm_th
        gc.collect()

        thread_errors = []
        orig_excepthook = threading.excepthook

        def capture_excepthook(args):
            thread_errors.append(args)

        threading.excepthook = capture_excepthook
        try:
            with warnings.catch_warnings(record=True) as caught_warnings:
                warnings.simplefilter("always", ResourceWarning)
                with mock.patch.object(watchdog, "PM2", wrapper):
                    base_threads = {t.ident for t in threading.enumerate()}
                    base_handles = _current_handle_count()
                    worker, out = _run_in_thread(lambda: watchdog.pm2("jlist", timeout=1.2), join_timeout=15.0)
                    try:
                        self.assertFalse(
                            out["alive"],
                            f"watchdog.pm2('jlist') hung in communicate() when detached daemon kept pipe open (elapsed={out['elapsed']:.2f}s)",
                        )
                        worker.join(timeout=2.0)
                        self.assertIsInstance(out.get("error"), subprocess.TimeoutExpired)
                        daemon_records = _parse_records(daemon_file)
                        self.assertEqual(len(daemon_records), 1, "detached daemon must have launched before timeout")
                        det_pid, det_token = daemon_records[0]

                        # Clear exception traceback & Thread handle references, then inspect WHILE daemon is still alive!
                        out.clear()
                        del worker
                        gc.collect()
                        time.sleep(0.05)

                        handles_while_daemon_alive = _current_handle_count()
                        leaked_threads = [t for t in threading.enumerate() if t.ident not in base_threads]
                        # Check daemon alive AFTER measuring handles so _verified_handles cache does not add +1 handle!
                        self.assertTrue(
                            self._record_alive(det_pid, det_token),
                            "detached daemon must still be alive holding pipe write end during resource check",
                        )
                        self.assertEqual(
                            leaked_threads,
                            [],
                            f"reader threads still alive while detached daemon holds pipe: {leaked_threads!r}",
                        )
                        if base_handles > 0:
                            self.assertLessEqual(
                                handles_while_daemon_alive,
                                base_handles,
                                f"OS handles leaked while detached daemon holds pipe: before={base_handles}, after={handles_while_daemon_alive}",
                            )
                    finally:
                        self._cleanup_recorded_pids()
                        if "worker" in locals():
                            worker.join(timeout=2.0)  # noqa: F821 - only reached when locals() still holds it (deleted above)
                        time.sleep(0.05)
                        gc.collect()

                    # Also verify cold-start jlist exiting 0 after printing JSON while detached daemon keeps pipes open
                    self._close_verified_handles()
                    daemon_file.unlink(missing_ok=True)
                    gc.collect()
                    base_threads2 = {t.ident for t in threading.enumerate()}
                    base_handles2 = _current_handle_count()
                    worker_cs, out_cs = _run_in_thread(
                        lambda: watchdog.pm2("jlist", "--cold-start", timeout=5.0),
                        join_timeout=3.5,
                    )
                    try:
                        self.assertFalse(
                            out_cs["alive"],
                            f"cold-start pm2('jlist') exiting 0 hung on detached daemon pipe (elapsed={out_cs['elapsed']:.2f}s)",
                        )
                        worker_cs.join(timeout=2.0)
                        self.assertIsNone(out_cs.get("error"), f"cold-start jlist raised: {out_cs.get('error')!r}")
                        cs_res = out_cs["result"]
                        self.assertEqual(cs_res.returncode, 0)
                        self.assertIn("[]", cs_res.stdout or "")
                        cs_records = _parse_records(daemon_file)
                        self.assertEqual(len(cs_records), 1)
                        cs_pid, cs_token = cs_records[0]
                        out_cs.clear()
                        del worker_cs, cs_res
                        gc.collect()
                        time.sleep(0.05)
                        cs_handles = _current_handle_count()
                        cs_threads = [t for t in threading.enumerate() if t.ident not in base_threads2]
                        self.assertTrue(self._record_alive(cs_pid, cs_token))
                        self.assertEqual(cs_threads, [])
                        if base_handles2 > 0:
                            self.assertLessEqual(cs_handles, base_handles2)
                    finally:
                        self._cleanup_recorded_pids()
                        if "worker_cs" in locals():
                            worker_cs.join(timeout=2.0)  # noqa: F821 - only reached when locals() still holds it (deleted above)
                        time.sleep(0.05)
                        gc.collect()
                res_warnings = [w for w in caught_warnings if issubclass(w.category, ResourceWarning)]
                self.assertEqual(res_warnings, [], f"unexpected ResourceWarnings: {res_warnings!r}")
            self.assertEqual(thread_errors, [], f"unexpected reader-thread tracebacks: {thread_errors!r}")
        finally:
            threading.excepthook = orig_excepthook

    def test_3_main_recovery_timeout_and_devnull_pipe_isolation_log_cleanly(self):
        calls_file = self.dir / "calls.log"
        daemon_reg = self.dir / "recover_daemon.pid"
        data_dir = self.dir / "data"
        log_file = data_dir / "watchdog.log"
        strikes_file = data_dir / "watchdog-strikes"
        recover_py = self.dir / "fake_recover_pm2.py"
        recover_py.write_text(
            "import os, pathlib, subprocess, sys, time\n"
            "import _test_child_hook\n"
            f"all_pids = {str(self.pids_file)!r}\n"
            f"d_reg = {str(daemon_reg)!r}\n"
            f"calls = {str(calls_file)!r}\n"
            "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
            "if cmd == '--daemon':\n"
            "    _test_child_hook.register(all_pids, d_reg)\n"
            "    time.sleep(60)\n"
            "    sys.exit(0)\n"
            "_test_child_hook.register(all_pids)\n"
            "with open(calls, 'a', encoding='utf-8') as f:\n"
            "    f.write(cmd + '\\n')\n"
            "    f.flush()\n"
            "dp = pathlib.Path(d_reg)\n"
            "before_sz = dp.stat().st_size if dp.exists() else 0\n"
            "kw = {'close_fds': False}\n"
            "if os.name == 'nt':\n"
            "    kw['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP\n"
            "else:\n"
            "    kw['start_new_session'] = True\n"
            "subprocess.Popen([sys.executable, __file__, '--daemon'], **kw)\n"
            "if cmd == 'resurrect-fast':\n"
            "    dl = time.monotonic() + 1.5\n"
            "    while time.monotonic() < dl and (not dp.exists() or dp.stat().st_size <= before_sz):\n"
            "        time.sleep(0.01)\n"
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

        seen_kwargs = []

        class FakeProc:
            def __init__(self, cmd, **kw):
                self.args = cmd
                self.pid = 999999
                self.returncode = 0
                self.stdout = None
                self.stderr = None
                self.stdin = None
                seen_kwargs.append((cmd[1], kw))

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def poll(self):
                return self.returncode

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

            def terminate(self):
                self.returncode = -15

            def communicate(self, input=None, timeout=None):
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

        cold_banner = "[PM2] Spawning PM2 daemon with pm2_home=C:\\pm2\n[PM2] PM2 Successfully daemonized\n[]\n"
        ansi_banner = '\x1b[31m\x1b[1m>>>> In-memory PM2 is out-of-date\x1b[0m\n[{"name": "jj-review-inbox", "pm2_env": {"status": "online"}}]\n'
        update_banner = (
            "\x1b[31m>>>> In-memory PM2 is out-of-date, do:\n"
            ">>>> $ pm2 update\x1b[39m\n"
            "In memory PM2 version: 5.3.0\n"
            "Local PM2 version: 5.4.2\n"
            '[{"name": "jj-review-inbox", "pm2_env": {"status": "online", "args": []}}]\n'
        )
        with mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, cold_banner, "")):
            self.assertIsNone(watchdog.app_status())
        with mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, ansi_banner, "")):
            self.assertEqual(watchdog.app_status(), "online")
        with mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, update_banner, "")):
            self.assertEqual(watchdog.app_status(), "online")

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

            watchdog.strikes(1)
            with (
                mock.patch.object(watchdog, "app_status", return_value="errored"),
                mock.patch.object(watchdog, "pm2", side_effect=OSError("missing pm2")),
            ):
                self.assertEqual(watchdog.main(), 1)
                self.assertIn("pm2 restart failed (OSError)", log_file.read_text(encoding="utf-8"))
                self.assertNotIn("missing pm2", log_file.read_text(encoding="utf-8"), "action and type only")
            with (
                mock.patch.object(watchdog, "app_status", return_value="errored"),
                mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "restart"], 0, None, None)),
            ):
                self.assertEqual(watchdog.main(), 0)
                self.assertEqual(watchdog.strikes(), 0)

            log_file.unlink(missing_ok=True)
            watchdog.strikes(1)
            with (
                mock.patch.object(watchdog, "app_status", return_value="online"),
                mock.patch.object(watchdog, "answers", return_value=True),
            ):
                self.assertEqual(watchdog.main(), 0)
                self.assertEqual(watchdog.strikes(), 0)
                self.assertFalse(log_file.exists(), "healthy run must not write watchdog.log")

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

            strikes_file.write_text("-5", encoding="utf-8")
            self.assertEqual(watchdog.strikes(), 0)
            log_file.write_bytes(b"x" * 1_000_010)
            with (
                mock.patch.object(Path, "replace", side_effect=PermissionError("WinError 32: file in use")),
                mock.patch.object(watchdog, "app_status", return_value="stopped"),
                mock.patch.object(watchdog, "pm2", return_value=subprocess.CompletedProcess(["pm2", "restart"], 0, None, None)) as m_rec,
            ):
                # The same replace() failure blocks the state file: recovered, record not saved.
                self.assertEqual(watchdog.main(), watchdog.EXIT_STATE_NOT_SAVED)
                m_rec.assert_called_once_with("restart", watchdog.APP, timeout=120)
                self.assertIn("recovery pm2 restart: ok", log_file.read_text(encoding="utf-8"))

    def test_5_truncated_jlist_rejected_and_never_triggers_start(self):
        data_dir = self.dir / "data5"
        log_file = data_dir / "watchdog.log"
        strikes_file = data_dir / "watchdog-strikes"

        truncated_samples = [
            '[{"args":[]',
            '[PM2] Spawning PM2 daemon\n[{"args":[]',
            '{\n"args":\n[]',
            '[PM2] [{"args":\n[]',
            '[PM2] Spawning PM2 daemon with pm2_home=C:\\pm2[{"args":\n[]',
            '[PM2] Spawning PM2 daemon',
            '[bogus] leading banner\n[]\n',
            'unexpected prefix\n[]\n',
            '[]\n[bogus] trailing garbage',
            '[]\n[PM2] PM2 Successfully daemonized\n',
            '[]\n>>>> trailing notice\n',
            '[{"pm2_env":{}}]',
            '[{"pm2_env":{"status":"online"}}]',
            '[{"name":"","pm2_env":{"status":"online"}}]',
            '[{"name":"   ","pm2_env":{"status":"online"}}]',
            '[{"name":123,"pm2_env":{"status":"online"}}]',
            '[{"name":"other","pm2_env":{}}]',
            '[{"name": "other", "pm2_env": {"status": "online"}}, {"name": "jj-review-inbox"',
            '[]\n[{"name": "jj-review-inbox"',
            '[{"args": []}]',
            '[{"name": "jj-review-inbox", "pm2_env": {"status": null}}]',
            '[{"name": "jj-review-inbox", "pm2_env": {"status": "   "}}]',
            "[",
        ]
        for sample in truncated_samples:
            with self.subTest(sample=sample):
                with mock.patch.object(
                    watchdog,
                    "pm2",
                    return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, sample, ""),
                ):
                    with self.assertRaises(ValueError, msg=f"truncated/invalid jlist must raise ValueError: {sample!r}"):
                        watchdog.app_status()

                log_file.unlink(missing_ok=True)
                calls = []

                def fake_pm2(*args, **kwargs):
                    calls.append(args)
                    if args and args[0] == "jlist":
                        return subprocess.CompletedProcess(["pm2", "jlist"], 0, sample, "")
                    return subprocess.CompletedProcess(["pm2", *args], 0, None, None)

                with (
                    mock.patch.object(watchdog, "DATA", data_dir),
                    mock.patch.object(watchdog, "LOG", log_file),
                    mock.patch.object(watchdog, "STRIKES", strikes_file),
                    mock.patch.object(watchdog, "pm2", side_effect=fake_pm2),
                ):
                    rc = watchdog.main()
                    self.assertEqual(rc, 0)
                    self.assertEqual(
                        [c[0] for c in calls],
                        ["jlist", "resurrect"],
                        f"truncated jlist {sample!r} must trigger resurrect, NEVER start (got {calls!r})",
                    )
                    log_text = log_file.read_text(encoding="utf-8")
                    self.assertNotIn("pm2 start", log_text)
                    self.assertIn("pm2 not answering", log_text)

        # Pathological many-brackets input must reject in bounded linear time (< 0.5s), not O(N^2) or RecursionError
        many_brackets = "[" * 60_000
        t0 = time.monotonic()
        with mock.patch.object(
            watchdog,
            "pm2",
            return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, many_brackets, ""),
        ):
            try:
                with self.assertRaises(ValueError):
                    watchdog.app_status()
            except RecursionError as exc:
                self.fail(f"unhandled RecursionError on deeply nested brackets: {exc}")
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.5, f"parser took {elapsed:.2f}s on 60k brackets (quadratic scan regression)")

    def test_6_capture_output_size_cap_aborts_flood_and_triggers_resurrect(self):
        limit = getattr(watchdog, "MAX_OUTPUT_BYTES", 4 * 1024 * 1024)
        flood_bytes = limit + 512 * 1024
        flood_py = self.dir / "flood_pm2.py"
        flood_py.write_text(
            "import sys, time\n"
            "import _test_child_hook\n"
            f"_test_child_hook.register({str(self.pids_file)!r})\n"
            "mode = sys.argv[1] if len(sys.argv) > 1 else 'jlist'\n"
            "target = sys.argv[2] if len(sys.argv) > 2 else 'stdout'\n"
            "if mode == 'resurrect':\n"
            "    sys.exit(0)\n"
            "stream = sys.stderr.buffer if target == 'stderr' else sys.stdout.buffer\n"
            "chunk = b'[' + b'x' * 65535\n"
            f"remaining = {flood_bytes}\n"
            "try:\n"
            "    while remaining > 0:\n"
            "        n = min(len(chunk), remaining)\n"
            "        stream.write(chunk[:n])\n"
            "        stream.flush()\n"
            "        remaining -= n\n"
            "    time.sleep(20)\n"
            "except BrokenPipeError:\n"
            "    sys.exit(1)\n",
            encoding="utf-8",
        )
        wrapper = _make_wrapper(self.dir, flood_py)
        data_dir = self.dir / "data6"
        log_file = data_dir / "watchdog.log"
        strikes_file = data_dir / "watchdog-strikes"

        for target_stream in ("stdout", "stderr"):
            with self.subTest(target_stream=target_stream):
                with mock.patch.object(watchdog, "PM2", wrapper):
                    worker, out = _run_in_thread(
                        lambda s=target_stream: watchdog.pm2("jlist", s, timeout=15.0),
                        join_timeout=10.0,
                    )
                    try:
                        self.assertFalse(out["alive"], f"capture flood ({target_stream}) did not abort before join_timeout")
                        self.assertIsInstance(
                            out.get("error"),
                            ValueError,
                            f"oversized {target_stream} output must raise ValueError during capture, got result={out.get('result')!r} error={out.get('error')!r}",
                        )
                        self.assertLess(out["elapsed"], 8.0, "capture flood should abort as soon as MAX_OUTPUT_BYTES is exceeded")
                    finally:
                        self._cleanup_recorded_pids()
                        worker.join(timeout=2.0)

        with (
            mock.patch.object(watchdog, "DATA", data_dir),
            mock.patch.object(watchdog, "LOG", log_file),
            mock.patch.object(watchdog, "STRIKES", strikes_file),
            mock.patch.object(watchdog, "PM2", wrapper),
        ):
            worker, out = _run_in_thread(watchdog.main, join_timeout=12.0)
            try:
                self.assertFalse(out["alive"], "watchdog.main() hung on oversized jlist flood")
                self.assertEqual(out.get("result"), 0)
                log_text = log_file.read_text(encoding="utf-8")
                self.assertIn("pm2 not answering", log_text)
                self.assertIn("pm2 resurrect", log_text)
                self.assertNotIn("pm2 start", log_text)
            finally:
                self._cleanup_recorded_pids()
                worker.join(timeout=2.0)

    def test_7_pid_cleanup_ignores_reused_or_external_pid_and_cleans_job(self):
        # Spawn an innocent bystander process OUTSIDE self.job (simulates OS PID reuse by an unrelated process)
        bystander = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        job_child_file = self.dir / "job_child.pid"
        job_child_py = self.dir / "job_child.py"
        job_child_py.write_text(
            "import os, subprocess, sys, time\n"
            "import _test_child_hook\n"
            f"all_pids = {str(self.pids_file)!r}\n"
            f"jc_file = {str(job_child_file)!r}\n"
            "if len(sys.argv) > 1 and sys.argv[1] == '--detached':\n"
            "    _test_child_hook.register(all_pids, jc_file)\n"
            "    time.sleep(30)\n"
            "else:\n"
            "    _test_child_hook.register(all_pids)\n"
            "    kw = {}\n"
            "    if os.name == 'nt':\n"
            "        kw['creationflags'] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP\n"
            "    else:\n"
            "        kw['start_new_session'] = True\n"
            "    subprocess.Popen([sys.executable, __file__, '--detached'], **kw)\n",
            encoding="utf-8",
        )
        try:
            subprocess.run([sys.executable, str(job_child_py)], timeout=10, check=True)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not _parse_records(job_child_file):
                time.sleep(0.05)
            jc_records = _parse_records(job_child_file)
            self.assertEqual(len(jc_records), 1)
            jc_pid, jc_token = jc_records[0]
            self.assertTrue(self._record_alive(jc_pid, jc_token))

            # Inject bystander.pid into spawned.pids both with a stale token and even with bystander's real creation time
            # (outside self.job on Windows, stale token on POSIX) to verify cleanup NEVER kills unrelated processes!
            stale_token = "123456789"
            with open(self.pids_file, "a", encoding="utf-8") as f:
                f.write(f"{bystander.pid}|{stale_token}\n")
                if os.name == "nt":
                    h_by = _K32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, bystander.pid)
                    if h_by:
                        try:
                            real_by_token = str(_win_creation_time(h_by))
                        finally:
                            _K32.CloseHandle(h_by)
                        f.write(f"{bystander.pid}|{real_by_token}\n")

            self._cleanup_recorded_pids()

            self.assertIsNone(bystander.poll(), "cleanup must NEVER terminate an unrelated/reused PID outside the test job")
            self.assertTrue(self._wait_record_dead(jc_pid, jc_token, timeout=2.0), "real test job child must be terminated")
            if self.job is not None:
                self.assertEqual(self.job.active_pids(), [])
        finally:
            bystander.terminate()
            try:
                bystander.wait(timeout=3)
            except subprocess.TimeoutExpired:
                bystander.kill()
                bystander.wait(timeout=3)

    def test_8_pipe_io_errors_raise_instead_of_truncating_as_eof_and_job_query_errors_surface(self):
        import errno

        data_dir = self.dir / "data8"
        log_file = data_dir / "watchdog.log"
        strikes_file = data_dir / "watchdog-strikes"

        if os.name == "nt":
            io_py = self.dir / "short_jlist.py"
            io_py.write_text(
                "import sys\n"
                "import _test_child_hook\n"
                f"_test_child_hook.register({str(self.pids_file)!r})\n"
                "mode = sys.argv[1] if len(sys.argv) > 1 else 'jlist'\n"
                "if mode == 'jlist':\n"
                "    sys.stdout.write('[]\\n')\n"
                "    sys.stdout.flush()\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            wrapper = _make_wrapper(self.dir, io_py)

            # 1) Windows PeekNamedPipe unexpected OSError (winerror=5 != ERROR_BROKEN_PIPE 109) after partial "[]" read
            real_read = watchdog._winapi.ReadFile
            seen_first_chunk = {"done": False}
            real_peek = watchdog._winapi.PeekNamedPipe

            def faulty_peek(handle, size=0):
                if seen_first_chunk["done"]:
                    raise OSError(errno.EACCES, "Access is denied", None, 5)
                return real_peek(handle, size)

            def tracking_read(handle, to_read):
                data, err = real_read(handle, to_read)
                if data:
                    seen_first_chunk["done"] = True
                return data, err

            with (
                mock.patch.object(watchdog, "PM2", wrapper),
                mock.patch.object(watchdog._winapi, "PeekNamedPipe", side_effect=faulty_peek),
                mock.patch.object(watchdog._winapi, "ReadFile", side_effect=tracking_read),
            ):
                with self.assertRaises(OSError, msg="unexpected PeekNamedPipe OSError must not be swallowed as EOF"):
                    watchdog.pm2("jlist", timeout=5.0)

            # 2) Windows ReadFile unexpected OSError (winerror=6 != ERROR_BROKEN_PIPE 109) -> main() must resurrect, NEVER start
            calls = []
            orig_pm2 = watchdog.pm2

            def tracked_pm2(*args, **kwargs):
                calls.append(args)
                return orig_pm2(*args, **kwargs)

            with (
                mock.patch.object(watchdog, "DATA", data_dir),
                mock.patch.object(watchdog, "LOG", log_file),
                mock.patch.object(watchdog, "STRIKES", strikes_file),
                mock.patch.object(watchdog, "PM2", wrapper),
                mock.patch.object(watchdog, "pm2", side_effect=tracked_pm2),
                mock.patch.object(
                    watchdog._winapi,
                    "ReadFile",
                    side_effect=OSError(errno.EBADF, "The handle is invalid", None, 6),
                ),
            ):
                rc = watchdog.main()
                self.assertEqual(rc, 0)
                self.assertEqual(
                    [c[0] for c in calls],
                    ["jlist", "resurrect"],
                    f"pipe ReadFile OSError must trigger resurrect, NEVER start: {calls!r}",
                )

            # 3) _WinTestJob.active_pids() must fail loudly on query error or closed handle instead of returning []
            aux_job = _WinTestJob()
            try:
                self.assertEqual(aux_job.active_pids(), [])
                def fail_query(*_a):
                    ctypes.set_last_error(5)
                    return 0

                with mock.patch.object(_K32, "QueryInformationJobObject", side_effect=fail_query):
                    with self.assertRaises(OSError, msg="active_pids must raise on QueryInformationJobObject failure"):
                        aux_job.active_pids()
            finally:
                aux_job.close()
            with self.assertRaises(RuntimeError, msg="active_pids on closed job handle must raise RuntimeError"):
                aux_job.active_pids()

        # 4) POSIX _capture_posix unit check: EIO after partial "[]" must raise OSError, while BlockingIOError + b"" succeeds
        class _FakeStream:
            def __init__(self, fd):
                self._fd = fd
                self.closed = False

            def fileno(self):
                return self._fd

            def close(self):
                self.closed = True

        class _FakeKey:
            def __init__(self, fileobj, data):
                self.fileobj = fileobj
                self.data = data

        class _FakeSelector:
            def __init__(self):
                self._map = {}

            def register(self, fileobj, events, data=None):
                self._map[fileobj] = _FakeKey(fileobj, data)

            def unregister(self, fileobj):
                self._map.pop(fileobj, None)

            def get_map(self):
                return self._map

            def select(self, timeout=None):
                return [(k, 1) for k in list(self._map.values())]

            def close(self):
                self._map.clear()

        class _DummyProc:
            def __init__(self):
                self.args = ["pm2", "jlist"]
                self.stdout = _FakeStream(10)
                self.stderr = _FakeStream(11)
                self.returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        fake_sel_mod = type("FakeSelectors", (), {"DefaultSelector": _FakeSelector, "EVENT_READ": 1})
        read_seq_err = {10: [b"[]", OSError(errno.EIO, "Input/output error")], 11: [b""]}

        def fake_os_read_err(fd, n):
            item = read_seq_err[fd].pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        with (
            mock.patch.object(watchdog, "selectors", fake_sel_mod, create=True),
            mock.patch.object(watchdog.os, "set_blocking", lambda fd, flag: None, create=True),
            mock.patch.object(watchdog.os, "read", side_effect=fake_os_read_err),
        ):
            with self.assertRaises(OSError, msg="_capture_posix must raise on unexpected OSError(EIO), not treat as EOF"):
                watchdog._capture_posix(_DummyProc(), timeout=2.0, max_bytes=4096, bufs={"out": bytearray(), "err": bytearray()})

        read_seq_ok = {10: [b"[", InterruptedError(errno.EINTR, "interrupted"), BlockingIOError(errno.EAGAIN, "again"), b"]", b""], 11: [b""]}

        def fake_os_read_ok(fd, n):
            item = read_seq_ok[fd].pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        with (
            mock.patch.object(watchdog, "selectors", fake_sel_mod, create=True),
            mock.patch.object(watchdog.os, "set_blocking", lambda fd, flag: None, create=True),
            mock.patch.object(watchdog.os, "read", side_effect=fake_os_read_ok),
        ):
            out_s, err_s = watchdog._capture_posix(_DummyProc(), timeout=2.0, max_bytes=4096, bufs={"out": bytearray(), "err": bytearray()})
            self.assertEqual(out_s, "[]")
            self.assertEqual(err_s, "")

    def test_9_nonstandard_json_constants_rejected_and_route_main_to_resurrect(self):
        import json

        data_dir = self.dir / "data9"
        log_file = data_dir / "watchdog.log"
        strikes_file = data_dir / "watchdog-strikes"

        invalid_decode_samples = [
            '[{"name":"other","pm2_env":{"status":"online"},"counter":NaN}]',
            '[{"name":"other","pm2_env":{"status":"online"},"counter":Infinity}]',
            '[{"name":"other","pm2_env":{"status":"online"},"counter":-Infinity}]',
            '[{"name":"jj-review-inbox","pm2_env":{"status":"online"},"monit":{"cpu":NaN}}]',
            '[{"name":"jj-review-inbox","pm2_env":{"status":"online"},"monit":{"cpu":Infinity}}]',
            '[{"name":"jj-review-inbox","pm2_env":{"status":"online"},"monit":{"memory":-Infinity}}]',
            '[PM2] Spawning PM2 daemon\n[{"name":"other","pm2_env":{"status":"online"},"x":-Infinity}]\n',
            "[NaN]",
            "[Infinity]",
            "[-Infinity]",
            '[{"name":"other","pm2_env":{"status":"online"},"counter":1e500}]',
            '[{"name":"other","pm2_env":{"status":"online"},"counter":-1e500}]',
            '[{"name":"other","pm2_env":{"status":"online"},"note":"bad\tchar"}]',
            '[{"name":"other","pm2_env":{"status":"online"},"note":"bad\x00char"}]',
        ]
        invalid_ws_samples = [
            "[]\x1c",
            "[]\x0c",
            "[]\x0b",
            "[]\x1f",
            "[]\xa0",
            "[]\u2028",
            "\x1c[]",
            "\x0c[]",
            "\xa0[]",
            "\x1f\n[]\n",
            "\xa0\n[]\n",
            "[PM2] Spawning PM2 daemon with pm2_home=C:\\pm2\x00bad\n[]\n",
        ]

        for sample in invalid_decode_samples:
            with self.subTest(phase="unit_decode", sample=sample):
                with self.assertRaisesRegex(ValueError, "invalid or truncated pm2 jlist JSON"):
                    watchdog._parse_jlist(sample)
                with mock.patch.object(
                    watchdog,
                    "pm2",
                    return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, sample, ""),
                ):
                    with self.assertRaisesRegex(ValueError, "invalid or truncated pm2 jlist JSON"):
                        watchdog.app_status()

        for sample in invalid_ws_samples:
            with self.subTest(phase="unit_ws", sample=sample):
                with self.assertRaises(ValueError):
                    watchdog._parse_jlist(sample)
                with mock.patch.object(
                    watchdog,
                    "pm2",
                    return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, sample, ""),
                ):
                    with self.assertRaises(ValueError):
                        watchdog.app_status()

        for sample in [*invalid_decode_samples, *invalid_ws_samples]:
            with self.subTest(phase="main_routing", sample=sample):
                log_file.unlink(missing_ok=True)
                calls = []

                def fake_pm2(*args, **_kwargs):
                    calls.append(args)
                    if args and args[0] == "jlist":
                        return subprocess.CompletedProcess(["pm2", "jlist"], 0, sample, "")
                    return subprocess.CompletedProcess(["pm2", *(str(a) for a in args)], 0, None, None)

                with (
                    mock.patch.object(watchdog, "DATA", data_dir),
                    mock.patch.object(watchdog, "LOG", log_file),
                    mock.patch.object(watchdog, "STRIKES", strikes_file),
                    mock.patch.object(watchdog, "answers", return_value=True),
                    mock.patch.object(watchdog, "pm2", side_effect=fake_pm2),
                ):
                    watchdog.strikes(1)
                    rc = watchdog.main()
                    self.assertEqual(
                        [c[0] for c in calls],
                        ["jlist", "resurrect"],
                        f"non-RFC8259 constant/float/ws must route main() to resurrect, NEVER start: {sample!r} -> {calls!r}",
                    )
                    self.assertEqual(rc, 0)
                    self.assertEqual(watchdog.strikes(), 0)
                    self.assertIn(
                        "pm2 not answering (ValueError); pm2 resurrect",
                        log_file.read_text(encoding="utf-8"),
                    )

        # Real subprocess PM2 wrapper E2E across NaN, Infinity, -Infinity, and overflowed floats
        token_file = self.dir / "const_token.txt"
        invocations_file = self.dir / "const_invocations.jsonl"
        fake_pm2_py = self.dir / "const_pm2.py"
        fake_pm2_py.write_text(
            "import json, pathlib, sys\n"
            "import _test_child_hook\n"
            f"_test_child_hook.register({str(self.pids_file)!r})\n"
            f"inv = pathlib.Path({str(invocations_file)!r})\n"
            f"tok_path = pathlib.Path({str(token_file)!r})\n"
            "args = sys.argv[1:]\n"
            "with inv.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps(args) + '\\n')\n"
            "cmd = args[0] if args else ''\n"
            "if cmd == 'jlist':\n"
            "    tok = tok_path.read_text(encoding='utf-8').strip()\n"
            "    sys.stdout.write('[{\"name\":\"other\",\"pm2_env\":{\"status\":\"online\"},\"counter\":' + tok + '}]\\n')\n"
            "    sys.stdout.flush()\n"
            "    sys.exit(0)\n"
            "if cmd == 'resurrect':\n"
            "    sys.exit(0)\n"
            "sys.exit(99)\n",
            encoding="utf-8",
        )
        wrapper = _make_wrapper(self.dir, fake_pm2_py)

        for tok in ("NaN", "Infinity", "-Infinity", "1e500", "-1e500"):
            with self.subTest(phase="subprocess_e2e", token=tok):
                token_file.write_text(tok, encoding="utf-8")
                invocations_file.unlink(missing_ok=True)
                log_file.unlink(missing_ok=True)
                with (
                    mock.patch.object(watchdog, "DATA", data_dir),
                    mock.patch.object(watchdog, "LOG", log_file),
                    mock.patch.object(watchdog, "STRIKES", strikes_file),
                    mock.patch.object(watchdog, "answers", return_value=True),
                    mock.patch.object(watchdog, "PM2", wrapper),
                ):
                    watchdog.strikes(2)
                    rc = watchdog.main()
                    recorded = [
                        json.loads(line)
                        for line in invocations_file.read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    self.assertEqual(
                        recorded,
                        [["jlist"], ["resurrect"]],
                        f"real subprocess main() must call jlist then resurrect (never start) for {tok}: {recorded!r}",
                    )
                    self.assertEqual(rc, 0)
                    self.assertEqual(watchdog.strikes(), 0)

        # Defense-in-depth: log() with lone UTF-16 surrogate escapes safely without UnicodeEncodeError
        with (
            mock.patch.object(watchdog, "DATA", data_dir),
            mock.patch.object(watchdog, "LOG", log_file),
        ):
            log_file.unlink(missing_ok=True)
            watchdog.log("surrogate-\ud800-safe")
            self.assertIn("surrogate-\\ud800-safe", log_file.read_text(encoding="utf-8"))

        # Valid finite numbers and string literals containing NaN/Infinity must still be accepted
        valid_sample = (
            '[{"name":"other","pm2_env":{"status":"online","note":"NaN Infinity -Infinity"},'
            '"cpu":0.0,"mem":1e6,"delta":-2.5e-4,"restarts":3}]'
        )
        parsed = watchdog._parse_jlist(valid_sample)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["name"], "other")
        with mock.patch.object(
            watchdog,
            "pm2",
            return_value=subprocess.CompletedProcess(["pm2", "jlist"], 0, valid_sample, ""),
        ):
            self.assertIsNone(watchdog.app_status())


class WatchdogRecoveryAccountingTests(unittest.TestCase):
    """#17 acceptance 4: every recovery attempt is counted, verified and summarised."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data = Path(self.tmp.name)
        self.data = data
        self.log = data / "watchdog.log"
        self.sleeps = []
        self.clock = _FakeClock()

        def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.clock.advance(seconds)

        for patch in (
            mock.patch.object(watchdog, "DATA", data),
            mock.patch.object(watchdog, "LOG", self.log),
            mock.patch.object(watchdog, "STRIKES", data / "watchdog-strikes"),
            mock.patch.object(watchdog, "_sleep", side_effect=fake_sleep, create=True),
            mock.patch.object(watchdog, "_clock", self.clock, create=True),
            mock.patch.object(watchdog, "_today", return_value="2026-12-09", create=True),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_main(self, pm2_results, answers, status=RuntimeError("pm2 down")):
        status_kw = {"side_effect": status} if isinstance(status, Exception) else {"return_value": status}
        with (
            mock.patch.object(watchdog, "app_status", **status_kw),
            mock.patch.object(watchdog, "pm2", side_effect=pm2_results) as m_pm2,
            mock.patch.object(watchdog, "answers", side_effect=answers) as m_answers,
        ):
            rc = watchdog.main()
        return rc, m_pm2, m_answers

    def ok(self, *args):
        return subprocess.CompletedProcess(["pm2", *args], 0, None, None)

    def text(self):
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""

    def state(self):
        return watchdog.load_state()

    def test_successful_resurrect_is_verified_logged_and_counted(self):
        rc, m_pm2, m_answers = self.run_main([self.ok("resurrect")], [False, True])
        self.assertEqual(rc, 0)
        self.assertEqual(m_pm2.call_args.args, ("resurrect",))
        self.assertEqual(m_answers.call_count, 2, "must poll the dashboard until it answers")
        self.assertIn("recovery pm2 resurrect: ok", self.text())
        state = self.state()
        self.assertEqual((state["attempts"], state["ok"], state["failed"]), (1, 1, 0))
        self.assertIsNone(state["alert"])

    def test_pm2_ok_but_service_silent_is_a_failed_attempt(self):
        silent = [False] * 100
        rc, _, m_answers = self.run_main([self.ok("resurrect")], silent)
        self.assertEqual(rc, 1)
        self.assertGreaterEqual(m_answers.call_count, 2)
        self.assertLessEqual(sum(self.sleeps), watchdog.READY_TIMEOUT)
        self.assertIn("recovery pm2 resurrect: failed (not answering", self.text())
        state = self.state()
        self.assertEqual((state["attempts"], state["ok"], state["failed"]), (1, 0, 1))

    def test_alert_once_per_failing_streak_and_cleared_on_recovery(self):
        for _ in range(3):
            self.assertEqual(self.run_main([OSError("missing pm2")], [False])[0], 1)
        self.assertEqual(self.text().count("ALERT"), 1)
        alert = self.state()["alert"]
        self.assertEqual(alert["action"], "pm2 resurrect")
        self.assertEqual(alert["failures"], 3)
        self.assertNotIn("missing pm2", alert["reason"], "the status file keeps the error type, not its text")
        self.assertEqual(self.run_main([self.ok("resurrect")], [True])[0], 0)
        self.assertIsNone(self.state()["alert"])
        self.assertIn("alert cleared", self.text())
        self.assertEqual(self.run_main([OSError("missing pm2")], [False])[0], 1)
        self.assertEqual(self.text().count("ALERT"), 2, "a new failing streak alerts again")

    def test_healthy_check_clears_an_open_alert(self):
        self.run_main([OSError("x")], [False])
        self.assertIsNotNone(self.state()["alert"])
        rc, m_pm2, _ = self.run_main([], [True], status="online")
        self.assertEqual(rc, 0)
        m_pm2.assert_not_called()
        self.assertIsNone(self.state()["alert"])

    def test_every_recovery_path_is_counted(self):
        self.run_main([self.ok("start")], [True], status=None)
        self.run_main([self.ok("restart")], [True], status="errored")
        watchdog.strikes(watchdog.HUNG_STRIKES - 1)
        self.run_main([self.ok("restart")], [False, True], status="online")
        state = self.state()
        self.assertEqual((state["attempts"], state["ok"], state["failed"]), (3, 3, 0))
        for label in ("recovery pm2 start: ok", "recovery pm2 restart: ok"):
            self.assertIn(label, self.text())

    def test_one_summary_line_per_day(self):
        self.run_main([self.ok("resurrect")], [True])
        self.run_main([OSError("x")], [False])
        self.log.unlink()
        watchdog._today.return_value = "2026-12-10"
        self.run_main([], [True], status="online")
        self.run_main([], [True], status="online")
        lines = [line for line in self.text().splitlines() if "daily summary" in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("daily summary 2026-12-09 (UTC): attempts 2 / ok 1 / failed 1", lines[0])
        state = self.state()
        self.assertEqual((state["day"], state["attempts"], state["ok"], state["failed"]), ("2026-12-10", 0, 0, 0))

    def test_quiet_healthy_runs_do_not_write(self):
        self.run_main([], [True], status="online")
        self.assertFalse(self.log.exists())

    def test_readiness_check_only_talks_to_loopback(self):
        from urllib.parse import urlparse
        self.assertEqual(urlparse(watchdog.URL).hostname, "127.0.0.1")

    # QQ review 1: the readiness budget is a monotonic deadline, probes included.
    def test_slow_probes_cannot_stretch_the_ready_deadline(self):
        start = self.clock()
        deadline = start + watchdog.READY_TIMEOUT
        probes = []

        def hung_probe(timeout=20):
            probes.append((timeout, deadline - self.clock()))
            self.clock.advance(timeout)  # the probe uses its whole timeout, then fails
            return False

        wall = time.monotonic()
        with mock.patch.object(watchdog, "answers", side_effect=hung_probe):
            self.assertFalse(watchdog.ready())
        self.assertLess(time.monotonic() - wall, 1.0, "the test must not really wait")
        self.assertLessEqual(self.clock() - start, watchdog.READY_TIMEOUT,
                             "probe time counts against READY_TIMEOUT")
        self.assertTrue(probes)
        for timeout, remaining in probes:
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, remaining, "a probe may not outlive the remaining budget")

    def test_probe_that_answers_before_the_deadline_is_ready(self):
        calls = []

        def slow_then_ok(timeout=20):
            calls.append(timeout)
            self.clock.advance(min(timeout, 25))
            return len(calls) == 2

        with mock.patch.object(watchdog, "answers", side_effect=slow_then_ok):
            self.assertTrue(watchdog.ready())
        self.assertLessEqual(self.clock() - 1000.0, watchdog.READY_TIMEOUT)

    def test_answers_passes_its_timeout_to_the_request(self):
        opener = mock.MagicMock()
        opener.open.return_value.__enter__.return_value.status = 200
        with mock.patch.object(watchdog.urllib.request, "build_opener", return_value=opener):
            self.assertTrue(watchdog.answers(timeout=3.5))
        self.assertEqual(opener.open.call_args.kwargs.get("timeout"), 3.5)

    # QQ review 1: pm2 failure lines keep the action and error type only.
    def test_pm2_error_text_stays_out_of_the_log(self):
        self.run_main([OSError(r"C:\Users\someone\secret\pm2.cmd not found")], [False])
        self.assertIn("pm2 resurrect failed (OSError)", self.text())
        self.assertNotIn("secret", self.text())

    # QQ review 1: a state file that cannot be saved is reported on its own.
    def _break_state_save(self, how):
        if how == "write":
            return mock.patch.object(Path, "write_text", side_effect=OSError(r"disk full at C:\secret"))
        return mock.patch.object(Path, "replace", side_effect=OSError(r"access denied C:\secret"))

    def test_state_save_failure_is_reported_apart_from_a_recovery(self):
        self.run_main([self.ok("resurrect")], [True])  # one saved attempt on disk
        state_file = self.data / watchdog.STATE_NAME
        before = state_file.read_bytes()
        for how in ("write", "replace"):
            with self.subTest(how=how):
                self.log.unlink(missing_ok=True)
                with self._break_state_save(how):
                    rc, _, _ = self.run_main([self.ok("resurrect")], [True])
                self.assertEqual(rc, watchdog.EXIT_STATE_NOT_SAVED)
                self.assertNotEqual(rc, 0)
                self.assertNotEqual(rc, 1, "a recovered service is not a failed recovery")
                text = self.text()
                self.assertIn("recovery pm2 resurrect: ok", text)
                self.assertIn(f"state not saved ({watchdog.STATE_SAVE_FAILED}: OSError)", text)
                self.assertEqual(watchdog.STATE_SAVE_FAILED, "state_save_failed")
                self.assertNotIn("secret", text)
                self.assertEqual(state_file.read_bytes(), before, "the previous state must stay intact")
                self.assertFalse(state_file.with_suffix(".tmp").exists(), "no temp file left behind")

    def test_recover_result_separates_service_and_record(self):
        state = watchdog.load_state()
        with (
            mock.patch.object(watchdog, "pm2", return_value=self.ok("resurrect")),
            mock.patch.object(watchdog, "answers", return_value=True),
        ):
            result = watchdog.recover(state, "pm2 resurrect", "resurrect")
            self.assertTrue(result.ok)
            self.assertIsNone(result.state_error)
            with self._break_state_save("replace"):
                result = watchdog.recover(state, "pm2 resurrect", "resurrect")
        self.assertTrue(result.ok, "the service did recover")
        self.assertEqual(result.state_error, watchdog.STATE_SAVE_FAILED, "but the record was not saved")

    def test_failed_recovery_with_unsaved_state_still_reports_failure(self):
        with self._break_state_save("write"):
            rc, _, _ = self.run_main([OSError("x")], [False])
        self.assertEqual(rc, 1)
        self.assertIn("recovery pm2 resurrect: failed", self.text())
        self.assertIn(f"state not saved ({watchdog.STATE_SAVE_FAILED}: OSError)", self.text())

    def test_unsaved_alert_clear_on_a_healthy_check_is_reported(self):
        self.run_main([OSError("x")], [False])
        with self._break_state_save("replace"):
            rc, _, _ = self.run_main([], [True], status="online")
        self.assertEqual(rc, watchdog.EXIT_STATE_NOT_SAVED)
        self.assertIn(f"state not saved ({watchdog.STATE_SAVE_FAILED}: OSError)", self.text())


class _FakeClock:
    """A monotonic clock that only moves when the test moves it."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _utc(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class WatchdogLockTests(unittest.TestCase):
    """#17: one watchdog run at a time, guaranteed by an OS lock, not the scheduler."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data = Path(self.tmp.name)
        self.log = data / "watchdog.log"
        self.lock = data / "watchdog.lock"
        for patch in (
            mock.patch.object(watchdog, "DATA", data),
            mock.patch.object(watchdog, "LOG", self.log),
            mock.patch.object(watchdog, "STRIKES", data / "watchdog-strikes"),
            mock.patch.object(watchdog, "_sleep", lambda s: None),
            mock.patch.object(watchdog, "_today", return_value="2026-12-09"),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def run_failing_recovery(self):
        with (
            mock.patch.object(watchdog, "app_status", side_effect=RuntimeError("pm2 down")),
            mock.patch.object(watchdog, "pm2", side_effect=OSError("missing pm2")) as m_pm2,
            mock.patch.object(watchdog, "answers", return_value=False),
        ):
            rc = watchdog.main()
        return rc, m_pm2

    def text(self):
        return self.log.read_text(encoding="utf-8") if self.log.exists() else ""

    def hold(self, since=None):
        """Take the lock through a second handle in this process, as another run would."""
        if since is None:
            held = watchdog.acquire_lock()
        else:
            with mock.patch.object(watchdog.time, "time", return_value=since):
                held = watchdog.acquire_lock()
        self.assertIsNotNone(held)
        self.addCleanup(watchdog.release_lock, held)
        return held

    def test_second_run_is_skipped_without_counting(self):
        self.run_failing_recovery()
        before = watchdog.load_state()
        since = time.time()
        self.hold(since)
        rc, m_pm2 = self.run_failing_recovery()
        self.assertEqual(rc, 0)
        m_pm2.assert_not_called()
        after = watchdog.load_state()
        self.assertEqual((after["attempts"], after["failed"]), (before["attempts"], before["failed"]))
        self.assertEqual(after["alert"], before["alert"])
        self.assertIn(f"previous run still active (pid {os.getpid()} since {_utc(since)}); skipped", self.text())
        self.assertTrue(self.lock.exists(), "a skipped run must not remove the other run's lock")

    def test_lock_is_exclusive_and_released(self):
        held = watchdog.acquire_lock()
        self.assertIsNotNone(held)
        self.assertIsNone(watchdog.acquire_lock(), "the lock must be exclusive")
        pid, _ = self.lock.read_text(encoding="utf-8").split()
        self.assertEqual(int(pid), os.getpid())
        watchdog.release_lock(held)
        self.assertTrue(self.lock.exists(), "the lock file is never deleted (no unlink races)")
        self.assertEqual(self.lock.read_text(encoding="utf-8"), "", "a clean release clears the run record")
        self.run_failing_recovery()
        self.assertEqual(self.lock.read_text(encoding="utf-8"), "", "a finished run releases its lock")
        self.assertNotIn("without finishing", self.text())
        again = watchdog.acquire_lock()
        self.assertIsNotNone(again, "a released lock can be taken again")
        watchdog.release_lock(again)

    def test_old_live_holder_is_never_taken_over(self):
        since = time.time() - 3600  # far beyond the old 600 s takeover age
        self.hold(since)
        rc, m_pm2 = self.run_failing_recovery()
        self.assertEqual(rc, 0)
        m_pm2.assert_not_called()
        self.assertIn(f"previous run still active (pid {os.getpid()} since {_utc(since)}); skipped", self.text())
        self.assertNotIn("taken over", self.text())

    def test_takeover_line_names_previous_pid_start_and_reason(self):
        """Deja: the lock lines are the only record of why a run was stuck: lock all their fields."""
        # 改锁时同步改本用例预期。
        # NOTE: this test depends on the lock's takeover semantics. Whenever the
        # lock logic changes, update the expected outcomes below in the same change.
        # Since QQ review 6257266668 the lock is an OS lock: a live holder is never
        # taken over, however old; only a holder that exited abnormally is.
        cases = [
            ("live holder older than 600s", time.time() - 600 - 60),
            ("holder exited abnormally", int(time.time()) - 5),
        ]
        for name, since in cases:
            with self.subTest(case=name):
                self.log.unlink(missing_ok=True)
                if name == "live holder older than 600s":
                    with mock.patch.object(watchdog.time, "time", return_value=since):
                        held = watchdog.acquire_lock()  # live holder: this process
                    self.assertIsNotNone(held)
                    try:
                        rc, m_pm2 = self.run_failing_recovery()
                    finally:
                        watchdog.release_lock(held)
                    self.assertEqual(rc, 0)
                    m_pm2.assert_not_called()
                    self.assertIn(
                        f"previous run still active (pid {os.getpid()} since {_utc(since)}); skipped",
                        self.text(),
                    )
                    self.assertNotIn("without finishing", self.text())
                else:
                    pid = self.crash_holding_lock(since)
                    rc, m_pm2 = self.run_failing_recovery()
                    self.assertEqual(rc, 1)
                    m_pm2.assert_called()
                    self.assertIn(
                        f"previous run ended without finishing (pid {pid} since {_utc(since)}); "
                        "lock released by the system",
                        self.text(),
                    )

    def crash_holding_lock(self, since):
        """A real process takes the lock, writes its record and dies without releasing."""
        script = Path(self.tmp.name) / "lock_child.py"
        script.write_text(_LOCK_CHILD, encoding="utf-8")
        repo = str(Path(__file__).resolve().parent.parent)
        proc = subprocess.Popen(
            [sys.executable, str(script), repo, str(watchdog.DATA), "crash", str(since)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        out, err = proc.communicate(timeout=60)
        self.assertEqual((proc.returncode, out.strip()), (3, "held"), err)
        return proc.pid

    # QQ review 6257900429: our own lock failing is not "another run holds it".
    def run_main_watching_pm2(self):
        with (
            mock.patch.object(watchdog, "app_status", side_effect=RuntimeError("pm2 down")) as m_status,
            mock.patch.object(watchdog, "pm2", side_effect=AssertionError("no recovery")) as m_pm2,
            mock.patch.object(watchdog, "answers", return_value=False),
        ):
            rc = watchdog.main()
        return rc, m_status, m_pm2

    def assert_lock_init_failed(self, rc, m_status, m_pm2, exc_name):
        self.assertEqual(rc, watchdog.EXIT_LOCK_INIT_FAILED)
        self.assertNotIn(rc, (0, 1, watchdog.EXIT_STATE_NOT_SAVED), "its own exit code")
        self.assertEqual(watchdog.LOCK_INIT_FAILED, "lock_init_failed")
        m_status.assert_not_called()
        m_pm2.assert_not_called()
        text = self.text()
        self.assertIn(f"run lock not initialised ({watchdog.LOCK_INIT_FAILED}: {exc_name}); check skipped", text)
        self.assertNotIn("secret", text)
        self.assertNotIn(str(watchdog.DATA), text, "no paths in the log")
        self.assertNotIn("previous run still active", text)

    def test_lock_file_that_cannot_be_opened_fails_the_run(self):
        missing = Path(self.tmp.name) / "no-such-dir" / "watchdog.lock"
        with mock.patch.object(watchdog, "_lock_path", return_value=missing):
            rc, m_status, m_pm2 = self.run_main_watching_pm2()
        self.assert_lock_init_failed(rc, m_status, m_pm2, "FileNotFoundError")

    def test_lock_record_that_cannot_be_written_fails_the_run(self):
        with mock.patch.object(watchdog.os, "write", side_effect=OSError(r"write failed C:\secret")):
            rc, m_status, m_pm2 = self.run_main_watching_pm2()
        self.assert_lock_init_failed(rc, m_status, m_pm2, "OSError")
        again = watchdog.acquire_lock()
        self.assertIsNotNone(again, "a failed initialisation must not keep the lock")
        watchdog.release_lock(again)

    def test_contended_lock_still_exits_zero(self):
        self.hold()
        rc, m_status, m_pm2 = self.run_main_watching_pm2()
        self.assertEqual(rc, 0)
        m_status.assert_not_called()
        m_pm2.assert_not_called()
        self.assertIn("previous run still active", self.text())
        self.assertNotIn(watchdog.LOCK_INIT_FAILED, self.text())

    def test_unreadable_leftover_record_does_not_block(self):
        self.lock.write_text("garbage", encoding="utf-8")
        _, m_pm2 = self.run_failing_recovery()
        m_pm2.assert_called()
        self.assertIn("previous run ended without finishing (pid ? since ?)", self.text())

    def test_lock_is_released_after_an_exception(self):
        with mock.patch.object(watchdog, "load_state", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                watchdog.main()
        self.assertEqual(self.lock.read_text(encoding="utf-8"), "")
        again = watchdog.acquire_lock()
        self.assertIsNotNone(again)
        watchdog.release_lock(again)


_LOCK_CHILD = r'''
import os, subprocess, sys, time
from pathlib import Path
from unittest import mock

repo, data, mode = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, repo)
import watchdog

watchdog.DATA = data
watchdog.LOG = data / "watchdog.log"
watchdog.STRIKES = data / "watchdog-strikes"


def no_real_pm2(*args, **kwargs):
    raise AssertionError("the lock tests never run the real pm2")


watchdog.pm2 = no_real_pm2

if mode in ("hold", "crash"):
    since = float(sys.argv[4])
    with mock.patch.object(watchdog.time, "time", return_value=since):
        lock = watchdog.acquire_lock()
    print("held" if lock is not None else "busy", flush=True)
    if lock is None:
        sys.exit(2)
    if mode == "crash":
        os._exit(3)  # dies holding the lock, no release
    sys.stdin.read()  # hold until the test closes stdin (or kills us)
    watchdog.release_lock(lock)
    sys.exit(0)

# mode "main": one full watchdog run whose recovery is fake and slow.
go = Path(sys.argv[4])
while not go.exists():
    time.sleep(0.005)


def fake_pm2(*args, **kwargs):
    with open(data / "recoveries", "a", encoding="utf-8") as f:
        f.write(f"{os.getpid()}\n")
    time.sleep(float(sys.argv[5]))
    return subprocess.CompletedProcess(["pm2", *args], 0, None, None)


def pm2_down():
    raise RuntimeError("pm2 down")


_file_log = watchdog.log


def echo_log(msg):
    print(msg, flush=True)
    _file_log(msg)


watchdog.log = echo_log
watchdog.pm2 = fake_pm2
watchdog.app_status = pm2_down
watchdog.answers = lambda timeout=None: True
sys.exit(watchdog.main())
'''


class WatchdogLockProcessTests(unittest.TestCase):
    """QQ review 2: the run lock, checked across real processes (no real pm2)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.data = root / "data"
        self.data.mkdir()
        self.script = root / "lock_child.py"
        self.script.write_text(_LOCK_CHILD, encoding="utf-8")
        self.go = root / "go"
        self.repo = str(Path(__file__).resolve().parent.parent)

    def spawn(self, mode, *extra, stdin=None):
        proc = subprocess.Popen(
            [sys.executable, str(self.script), self.repo, str(self.data), mode, *map(str, extra)],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(self.reap, proc)
        return proc

    @staticmethod
    def close_stdin(proc):
        """The one place a child's stdin is closed (closing it lets a holder release)."""
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()

    def reap(self, proc):
        """The one place a child is cleaned up, whether the test passed or failed.

        No communicate(): it flushes stdin, which raises once stdin is closed (POSIX)."""
        self.close_stdin(proc)
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=10)
        finally:
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None and not pipe.closed:
                    pipe.close()

    def hold(self, since):
        holder = self.spawn("hold", since, stdin=subprocess.PIPE)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        return holder

    def run_main(self, delay=0.0):
        self.go.touch()
        proc = self.spawn("main", self.go, delay)
        out, err = proc.communicate(timeout=60)
        return proc.returncode, err

    def text(self):
        log = self.data / "watchdog.log"
        return log.read_text(encoding="utf-8") if log.exists() else ""

    def recoveries(self):
        path = self.data / "recoveries"
        return path.read_text(encoding="utf-8").split() if path.exists() else []

    def test_live_holder_is_not_taken_over(self):
        since = time.time() - 3600  # older than the old 600 s takeover age
        holder = self.hold(since)
        rc, err = self.run_main()
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.recoveries(), [], "no recovery while another run holds the lock")
        self.assertIn(f"previous run still active (pid {holder.pid} since {_utc(since)}); skipped", self.text())
        self.assertIsNone(holder.poll(), "the holder keeps running")
        self.close_stdin(holder)  # let the holder release and exit; reap() still collects it
        self.assertEqual(holder.wait(timeout=30), 0)
        self.assertEqual((self.data / "watchdog.lock").read_text(encoding="utf-8"), "")

    def test_lock_of_a_dead_holder_can_be_taken(self):
        for how in ("crash", "kill"):
            with self.subTest(how=how):
                (self.data / "watchdog.log").unlink(missing_ok=True)
                (self.data / "recoveries").unlink(missing_ok=True)
                since = int(time.time()) - 30
                if how == "crash":
                    holder = self.spawn("crash", since)
                    self.assertEqual(holder.stdout.readline().strip(), "held")
                    self.assertEqual(holder.wait(timeout=30), 3)
                else:
                    holder = self.hold(since)
                    holder.kill()
                    holder.wait(timeout=30)
                rc, err = self.run_main()
                self.assertEqual(rc, 0, err)
                self.assertEqual(len(self.recoveries()), 1, "the next run recovers")
                self.assertIn(
                    f"previous run ended without finishing (pid {holder.pid} since {_utc(since)}); "
                    "lock released by the system",
                    self.text(),
                )

    def test_simultaneous_runs_recover_once(self):
        runs = [self.spawn("main", self.go, 3.0) for _ in range(4)]
        time.sleep(0.5)  # let every child start and wait on the go file
        self.go.touch()
        outputs = {}
        for proc in runs:
            out, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
            outputs[proc.pid] = out
        recovered = self.recoveries()
        self.assertEqual(len(recovered), 1, "exactly one run may recover")
        winner = int(recovered[0])
        # Each child echoes its own log lines: the shared log file can drop lines
        # when several processes append at the same instant on Windows.
        self.assertIn("recovery pm2 resurrect: ok", outputs[winner])
        for pid, out in outputs.items():
            if pid != winner:
                self.assertIn(f"previous run still active (pid {winner} since ", out)
                self.assertNotIn("recovery", out)


if __name__ == "__main__":
    unittest.main()
