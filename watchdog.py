"""Keeps the Review Inbox up. Run every 2 minutes by the Windows scheduled task
jj-review-inbox-watchdog (independent of pm2, so it also covers pm2 itself).

- pm2 not answering                                 -> pm2 resurrect (dump has the app)
- app missing from pm2                              -> pm2 start ecosystem.config.js --only app
- app present but not online (stopped / errored after too many crashes) -> pm2 restart
- app online but the dashboard does not answer twice in a row (hung) -> pm2 restart
Writes one line to watchdog.log only when it acts or something is wrong.

Every recovery attempt is counted (#17): after pm2 returns, the dashboard on
127.0.0.1 must answer within READY_TIMEOUT or the attempt counts as failed.
Each attempt logs its result, success included. The first failure of a streak
logs one ALERT line; recovery (or a healthy check) clears it. Counters and the
open alert live in watchdog-state.json, and the first run of a new UTC day logs
one "daily summary" line for the day before. Alerts stay local: log and state
file only.

Only one run at a time: main() takes watchdog.lock (created with O_CREAT|O_EXCL,
holding "pid timestamp"); a second run logs "previous run still active" and
exits without counting anything. A lock whose pid is gone, or older than
LOCK_STALE_SECONDS, is taken over with a log line. The lock is released on
every exit path, exceptions included.
"""
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

if os.name == "nt":
    import _winapi
    import msvcrt
else:
    import selectors

DATA = Path.home() / ".cache" / "jj-review-inbox"
LOG = DATA / "watchdog.log"
STRIKES = DATA / "watchdog-strikes"
PM2 = Path.home() / "AppData" / "Roaming" / "npm" / "pm2.cmd"
APP = "jj-review-inbox"
URL = "http://127.0.0.1:8775/api/state"
HUNG_STRIKES = 2
STATE_NAME = "watchdog-state.json"
READY_TIMEOUT = 60  # seconds to wait for the dashboard after a recovery
READY_INTERVAL = 5
LOCK_NAME = "watchdog.lock"
# A run takes at most about 200 s (pm2 120 s + readiness 60 s + one 20 s check).
LOCK_STALE_SECONDS = 600
DRAIN_TIMEOUT = 2
POST_EXIT_GRACE = 0.1
TASKKILL_TIMEOUT = 15
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
READ_CHUNK_BYTES = 65536
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
_REAL_POPEN = subprocess.Popen
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_JSON_WS = " \t\r\n"
_SUPPORTED_BANNER_RE = re.compile(
    r"^(?:"
    r"\[PM2\] Spawning PM2 daemon(?: with pm2_home=[^\x00-\x1f\x7f\[\]\{\}]+)?"
    r"|\[PM2\] PM2 Successfully daemonized"
    r"|>>>> In-memory PM2 is out-of-date(?:, do:)?"
    r"|>>>> \$ pm2 update"
    r"|In memory PM2 version: [0-9A-Za-z._+-]+"
    r"|Local PM2 version: [0-9A-Za-z._+-]+"
    r")$"
)
_WIN_PIPE_EOF_ERRORS = frozenset({109, 38})  # ERROR_BROKEN_PIPE (109), ERROR_HANDLE_EOF (38)


class Pm2OutputTooLargeError(ValueError):
    """Raised when captured pm2 stdout/stderr exceeds MAX_OUTPUT_BYTES."""


def log(msg):
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 1_000_000:
            try:
                LOG.replace(DATA / "watchdog.log.1")
            except OSError:
                pass
        clean = " ".join(str(msg).splitlines())
        with open(LOG, "a", encoding="utf-8", errors="backslashreplace") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {clean}\n")
    except OSError:
        pass


def _kill_tree(proc):
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=TASKKILL_TIMEOUT,
                creationflags=NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def _close_proc_handles(proc):
    for pipe_name in ("stdin", "stdout", "stderr"):
        pipe = getattr(proc, pipe_name, None)
        if pipe is not None:
            try:
                pipe.close()
            except OSError:
                pass
            setattr(proc, pipe_name, None)
    try:
        proc.poll()
    except Exception:
        pass
    if os.name == "nt" and getattr(proc, "returncode", None) is not None:
        handle = getattr(proc, "_handle", None)
        if handle is not None and hasattr(handle, "Close"):
            try:
                handle.Close()
            except OSError:
                pass


def _close_stream(proc, attr_name, stream):
    try:
        stream.close()
    except OSError:
        pass
    setattr(proc, attr_name, None)


def _is_win_pipe_eof(exc):
    return getattr(exc, "winerror", None) in _WIN_PIPE_EOF_ERRORS


def _capture_nt(proc, timeout, max_bytes, bufs):
    deadline = time.monotonic() + max(0.0, float(timeout))
    idle_exit_deadline = None
    total = len(bufs["out"]) + len(bufs["err"])
    streams = {}
    if getattr(proc, "stdout", None) is not None:
        streams["out"] = ("stdout", proc.stdout)
    if getattr(proc, "stderr", None) is not None:
        streams["err"] = ("stderr", proc.stderr)

    while streams:
        progressed = False
        for key in list(streams.keys()):
            attr_name, stream = streams[key]
            while True:
                try:
                    handle = msvcrt.get_osfhandle(stream.fileno())
                    avail, _ = _winapi.PeekNamedPipe(handle, 0)
                except OSError as exc:
                    if not _is_win_pipe_eof(exc):
                        raise
                    _close_stream(proc, attr_name, stream)
                    streams.pop(key, None)
                    break
                if avail <= 0:
                    break
                to_read = min(avail, READ_CHUNK_BYTES, max_bytes - total + 1)
                try:
                    chunk, _ = _winapi.ReadFile(handle, to_read)
                except OSError as exc:
                    if not _is_win_pipe_eof(exc):
                        raise
                    _close_stream(proc, attr_name, stream)
                    streams.pop(key, None)
                    break
                if not chunk:
                    _close_stream(proc, attr_name, stream)
                    streams.pop(key, None)
                    break
                bufs[key].extend(chunk)
                total += len(chunk)
                progressed = True
                if total > max_bytes:
                    raise Pm2OutputTooLargeError(f"pm2 output exceeded {max_bytes} bytes")
                if time.monotonic() >= deadline:
                    break
        if not streams:
            break
        now = time.monotonic()
        if progressed:
            idle_exit_deadline = None
        elif proc.poll() is not None:
            if idle_exit_deadline is None:
                idle_exit_deadline = now + POST_EXIT_GRACE
            elif now >= idle_exit_deadline:
                for _, (attr_name, stream) in list(streams.items()):
                    _close_stream(proc, attr_name, stream)
                streams.clear()
                break
        remaining = deadline - now
        if remaining <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        if not progressed:
            if proc.poll() is None and getattr(proc, "_handle", None) is not None:
                wait_ms = max(1, min(10, int(remaining * 1000)))
                _winapi.WaitForSingleObject(int(proc._handle), wait_ms)
            else:
                sleep_cap = remaining if idle_exit_deadline is None else min(remaining, max(0.0, idle_exit_deadline - now))
                time.sleep(min(0.01, sleep_cap))

    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    return (
        bufs["out"].decode("utf-8", errors="replace"),
        bufs["err"].decode("utf-8", errors="replace"),
    )


def _capture_posix(proc, timeout, max_bytes, bufs):
    deadline = time.monotonic() + max(0.0, float(timeout))
    idle_exit_deadline = None
    total = len(bufs["out"]) + len(bufs["err"])
    sel = selectors.DefaultSelector()
    try:
        for key, attr_name in (("out", "stdout"), ("err", "stderr")):
            stream = getattr(proc, attr_name, None)
            if stream is not None:
                os.set_blocking(stream.fileno(), False)
                sel.register(stream, selectors.EVENT_READ, (key, attr_name))
        while sel.get_map():
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                raise subprocess.TimeoutExpired(proc.args, timeout)
            wait_s = min(0.05, remaining)
            if idle_exit_deadline is not None:
                wait_s = min(wait_s, max(0.0, idle_exit_deadline - now))
            progressed = False
            for sel_key, _ in sel.select(timeout=wait_s):
                key, attr_name = sel_key.data
                stream = sel_key.fileobj
                while True:
                    to_read = min(READ_CHUNK_BYTES, max_bytes - total + 1)
                    try:
                        chunk = os.read(stream.fileno(), to_read)
                    except InterruptedError:
                        continue
                    except BlockingIOError:
                        break
                    if not chunk:
                        sel.unregister(stream)
                        _close_stream(proc, attr_name, stream)
                        break
                    bufs[key].extend(chunk)
                    total += len(chunk)
                    progressed = True
                    if total > max_bytes:
                        raise Pm2OutputTooLargeError(f"pm2 output exceeded {max_bytes} bytes")
                    if time.monotonic() >= deadline:
                        break
            if not sel.get_map():
                break
            now = time.monotonic()
            if progressed:
                idle_exit_deadline = None
            elif proc.poll() is not None:
                if idle_exit_deadline is None:
                    idle_exit_deadline = now + POST_EXIT_GRACE
                elif now >= idle_exit_deadline:
                    for sel_key in list(sel.get_map().values()):
                        _, attr_name = sel_key.data
                        stream = sel_key.fileobj
                        sel.unregister(stream)
                        _close_stream(proc, attr_name, stream)
                    break
    finally:
        sel.close()

    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    return (
        bufs["out"].decode("utf-8", errors="replace"),
        bufs["err"].decode("utf-8", errors="replace"),
    )


def _capture_pipes(proc, timeout, max_bytes, bufs):
    if (
        not isinstance(proc, _REAL_POPEN)
        and getattr(proc, "stdout", None) is None
        and getattr(proc, "stderr", None) is None
    ):
        out, err = proc.communicate(timeout=timeout)
        out_s = out if isinstance(out, str) else (out or b"").decode("utf-8", errors="replace")
        err_s = err if isinstance(err, str) else (err or b"").decode("utf-8", errors="replace")
        if len(out_s.encode("utf-8", errors="replace")) + len(err_s.encode("utf-8", errors="replace")) > max_bytes:
            raise Pm2OutputTooLargeError(f"pm2 output exceeded {max_bytes} bytes")
        return out_s, err_s
    if os.name == "nt":
        return _capture_nt(proc, timeout, max_bytes, bufs)
    return _capture_posix(proc, timeout, max_bytes, bufs)


def pm2(*args, timeout=120, capture=None, max_output_bytes=None):
    if capture is None:
        capture = bool(args and args[0] == "jlist")
    limit = MAX_OUTPUT_BYTES if max_output_bytes is None else int(max_output_bytes)
    cmd = [str(PM2), *args]
    kw = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = NO_WINDOW | NEW_GROUP
    else:
        kw["start_new_session"] = True
    if capture:
        kw.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    else:
        kw.update(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proc = subprocess.Popen(cmd, **kw)
    if not capture:
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                proc.wait(timeout=DRAIN_TIMEOUT)
            except subprocess.TimeoutExpired:
                pass
            raise
        except BaseException:
            _kill_tree(proc)
            try:
                proc.wait(timeout=DRAIN_TIMEOUT)
            except subprocess.TimeoutExpired:
                pass
            raise
        finally:
            _close_proc_handles(proc)
        return subprocess.CompletedProcess(proc.args, code, None, None)

    bufs = {"out": bytearray(), "err": bytearray()}
    try:
        out, err = _capture_pipes(proc, timeout=timeout, max_bytes=limit, bufs=bufs)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, err = _capture_pipes(proc, timeout=DRAIN_TIMEOUT, max_bytes=limit, bufs=bufs)
        except (subprocess.TimeoutExpired, Pm2OutputTooLargeError, OSError):
            try:
                proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            out = bufs["out"].decode("utf-8", errors="replace") if bufs["out"] else None
            err = bufs["err"].decode("utf-8", errors="replace") if bufs["err"] else None
        raise subprocess.TimeoutExpired(proc.args, timeout, output=out, stderr=err)
    except BaseException:
        _kill_tree(proc)
        try:
            proc.wait(timeout=DRAIN_TIMEOUT)
        except subprocess.TimeoutExpired:
            pass
        raise
    finally:
        _close_proc_handles(proc)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _recover(label, *args, timeout=120):
    """Run one pm2 recovery command. Returns None on success, else a short reason
    (error type or exit code only, for the state file)."""
    try:
        res = pm2(*args, timeout=timeout)
    except Exception as exc:
        log(f"{label} failed ({exc.__class__.__name__}: {exc})")
        return f"pm2 {exc.__class__.__name__}"
    if res.returncode != 0:
        log(f"{label} exited with code {res.returncode}")
        return f"pm2 exit code {res.returncode}"
    return None


_sleep = time.sleep


def _today():
    return time.strftime("%Y-%m-%d", time.gmtime())


def _state_path():
    return DATA / STATE_NAME


def _fresh_state(day):
    return {"day": day, "attempts": 0, "ok": 0, "failed": 0, "alert": None}


def load_state():
    try:
        state = json.loads(_state_path().read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError()
    except (OSError, ValueError):
        return _fresh_state(None)
    fresh = _fresh_state(state.get("day") if isinstance(state.get("day"), str) else None)
    for key in ("attempts", "ok", "failed"):
        value = state.get(key)
        fresh[key] = value if type(value) is int and value >= 0 else 0
    fresh["alert"] = state.get("alert") if isinstance(state.get("alert"), dict) else None
    return fresh


def save_state(state):
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        tmp = _state_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        tmp.replace(_state_path())
    except OSError:
        pass


def roll_day(state):
    """Start a new UTC day: one summary line for the previous one. Returns True if changed."""
    today = _today()
    if state["day"] == today:
        return False
    if state["day"]:
        log(f"daily summary {state['day']} (UTC): attempts {state['attempts']} / ok {state['ok']} / failed {state['failed']}")
    state.update(day=today, attempts=0, ok=0, failed=0)
    return True


def ready():
    """Poll the loopback dashboard until it answers or READY_TIMEOUT passes."""
    waited = 0
    while True:
        if answers():
            return True
        if waited + READY_INTERVAL > READY_TIMEOUT:
            return False
        _sleep(READY_INTERVAL)
        waited += READY_INTERVAL


def recover(state, label, *args, timeout=120):
    """One counted recovery attempt: pm2 command, then the dashboard must answer."""
    reason = _recover(label, *args, timeout=timeout)
    if reason is None and not ready():
        reason = f"not answering on 127.0.0.1 within {READY_TIMEOUT}s"
    state["attempts"] += 1
    if reason is None:
        state["ok"] += 1
        log(f"recovery {label}: ok (dashboard answering)")
        clear_alert(state)
    else:
        state["failed"] += 1
        log(f"recovery {label}: failed ({reason})")
        alert = state["alert"]
        if alert is None:
            state["alert"] = {"since": time.time(), "action": label, "reason": reason, "failures": 1}
            log(f"ALERT: Review Inbox recovery failing ({label}: {reason}); next try on the next watchdog run")
        else:
            alert.update(action=label, reason=reason, failures=int(alert.get("failures", 0)) + 1)
    save_state(state)
    return reason is None


def clear_alert(state):
    alert = state["alert"]
    if alert is None:
        return False
    log(f"alert cleared: Review Inbox answering again after {alert.get('failures', 0)} failed attempt(s)")
    state["alert"] = None
    return True


def _reject_json_constant(token):
    raise ValueError(f"non-standard JSON constant: {token}")


def _parse_finite_float(num_str):
    val = float(num_str)
    if not math.isfinite(val):
        raise ValueError(f"non-finite JSON float: {num_str}")
    return val


def _parse_jlist(out):
    if not isinstance(out, str):
        raise ValueError("pm2 jlist output must be a string")
    if len(out) > MAX_OUTPUT_BYTES or len(out.encode("utf-8", errors="replace")) > MAX_OUTPUT_BYTES:
        raise Pm2OutputTooLargeError(f"pm2 jlist output exceeded {MAX_OUTPUT_BYTES} bytes")
    pos = 0
    while True:
        nl = out.find("\n", pos)
        if nl < 0:
            break
        line = out[pos : nl + 1]
        plain = _ANSI_RE.sub("", line[:-1].rstrip("\r")).strip(" \t")
        if not plain or _SUPPORTED_BANNER_RE.fullmatch(plain):
            pos = nl + 1
            continue
        break
    payload = out[pos:].lstrip(_JSON_WS)
    if not payload.startswith("["):
        raise ValueError("pm2 jlist output must start with a top-level JSON array")
    decoder = json.JSONDecoder(
        parse_constant=_reject_json_constant,
        parse_float=_parse_finite_float,
        strict=True,
    )
    try:
        procs, end = decoder.raw_decode(payload, 0)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid or truncated pm2 jlist JSON") from exc
    if payload[end:].strip(_JSON_WS):
        raise ValueError("unexpected trailing data after pm2 jlist JSON")
    if not isinstance(procs, list):
        raise ValueError("pm2 jlist JSON is not a list")
    for item in procs:
        if not isinstance(item, dict):
            raise ValueError("pm2 jlist entry must be an object")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("pm2 jlist entry missing valid name")
        env = item.get("pm2_env")
        status = env.get("status") if isinstance(env, dict) else None
        if not isinstance(status, str) or not status.strip():
            raise ValueError(f"pm2 jlist entry {name!r} missing valid pm2_env.status")
    return procs


def app_status():
    """'online' / 'stopped' / 'errored' / ...; None if the app is not in pm2; raises if pm2 is down."""
    res = pm2("jlist", timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"pm2 jlist exited with code {res.returncode}")
    procs = _parse_jlist(res.stdout or "")
    for p in procs:
        if isinstance(p, dict) and p.get("name") == APP:
            env = p.get("pm2_env")
            status = env.get("status") if isinstance(env, dict) else None
            if not isinstance(status, str) or not status.strip():
                raise ValueError(f"missing pm2_env.status for {APP}")
            return status
    return None


def answers():
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(URL, timeout=20) as r:
            return r.status == 200
    except Exception:
        return False


def strikes(n=None):
    if n is None:
        try:
            return max(0, int(STRIKES.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return 0
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        STRIKES.write_text(str(n), encoding="utf-8")
    except OSError:
        pass


def pid_alive(pid):
    """True if a process with this pid exists (Windows and POSIX)."""
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED: exists, not ours
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                return True
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _lock_path():
    return DATA / LOCK_NAME


def _utc(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _create_lock():
    """Atomically create the lock; returns its content, or None if it exists."""
    content = f"{os.getpid()} {time.time():.3f}"
    try:
        fd = os.open(_lock_path(), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    return content


def _read_lock():
    """(pid, since) of the current lock; (None, mtime) when unreadable; None when gone."""
    path = _lock_path()
    try:
        text = path.read_text(encoding="utf-8")
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return None
    except OSError:
        return (None, time.time())
    try:
        pid, since = text.split()
        return (int(pid), float(since))
    except ValueError:
        return (None, mtime)


def acquire_lock():
    """The lock content if this run may proceed, else None (another run is active)."""
    try:
        DATA.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    for _ in range(2):
        try:
            content = _create_lock()
        except OSError as exc:
            log(f"cannot create {LOCK_NAME} ({exc.__class__.__name__}); skipped")
            return None
        if content is not None:
            return content
        held = _read_lock()
        if held is None:
            continue  # released between the two calls: try again
        pid, since = held
        age = time.time() - since
        if age <= LOCK_STALE_SECONDS and (pid is None or pid_alive(pid)):
            who = f"pid {pid}" if pid is not None else "unreadable lock"
            log(f"previous run still active ({who} since {_utc(since)}); skipped")
            return None
        why = f"older than {LOCK_STALE_SECONDS}s" if age > LOCK_STALE_SECONDS else "process gone"
        log(f"stale lock taken over (pid {pid if pid is not None else '?'} since {_utc(since)}, {why})")
        try:
            _lock_path().unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            log(f"cannot remove stale {LOCK_NAME} ({exc.__class__.__name__}); skipped")
            return None
    log(f"{LOCK_NAME} contended; skipped")
    return None


def release_lock(content):
    """Remove the lock only if it is still ours (a takeover may have replaced it)."""
    try:
        if _lock_path().read_text(encoding="utf-8") == content:
            _lock_path().unlink()
    except OSError:
        pass


def main():
    lock = acquire_lock()
    if lock is None:
        return 0
    try:
        return _run()
    finally:
        release_lock(lock)


def _run():
    state = load_state()
    if roll_day(state):
        save_state(state)
    try:
        status = app_status()
    except Exception as exc:
        log(f"pm2 not answering ({exc.__class__.__name__}); pm2 resurrect")
        if not recover(state, "pm2 resurrect", "resurrect"):
            return 1
        strikes(0)
        return 0
    if status is None:
        log(f"{APP} missing from pm2; pm2 start")
        cfg = str(Path(__file__).resolve().parent / "ecosystem.config.js")
        if not recover(state, "pm2 start", "start", cfg, "--only", APP):
            return 1
        strikes(0)
        return 0
    if status != "online":
        log(f"{APP} is {status}; pm2 restart")
        if not recover(state, "pm2 restart", "restart", APP):
            return 1
        strikes(0)
        return 0
    if answers():
        if strikes():
            strikes(0)
        if clear_alert(state):
            save_state(state)
        return 0
    n = strikes() + 1
    if n >= HUNG_STRIKES:
        log(f"dashboard not answering {n} checks in a row; pm2 restart")
        if not recover(state, "pm2 restart", "restart", APP):
            strikes(n)
            return 1
        strikes(0)
        return 0
    log(f"dashboard not answering (check {n}/{HUNG_STRIKES})")
    strikes(n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
