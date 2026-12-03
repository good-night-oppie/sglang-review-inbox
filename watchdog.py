"""Keeps the Review Inbox up. Run every 2 minutes by the Windows scheduled task
jj-review-inbox-watchdog (independent of pm2, so it also covers pm2 itself).

- pm2 not answering                                 -> pm2 resurrect (dump has the app)
- app missing from pm2                              -> pm2 start ecosystem.config.js --only app
- app present but not online (stopped / errored after too many crashes) -> pm2 restart
- app online but the dashboard does not answer twice in a row (hung) -> pm2 restart
Writes one line to watchdog.log only when it acts or something is wrong.
"""
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

DATA = Path.home() / ".cache" / "jj-review-inbox"
LOG = DATA / "watchdog.log"
STRIKES = DATA / "watchdog-strikes"
PM2 = Path.home() / "AppData" / "Roaming" / "npm" / "pm2.cmd"
APP = "jj-review-inbox"
URL = "http://127.0.0.1:8775/api/state"
HUNG_STRIKES = 2
DRAIN_TIMEOUT = 2
TASKKILL_TIMEOUT = 15
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def log(msg):
    try:
        DATA.mkdir(parents=True, exist_ok=True)
        if LOG.exists() and LOG.stat().st_size > 1_000_000:
            try:
                LOG.replace(DATA / "watchdog.log.1")
            except OSError:
                pass
        clean = " ".join(str(msg).splitlines())
        with open(LOG, "a", encoding="utf-8") as f:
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


def _detach_pipes(proc):
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass
    for th_name, pipe_name in (("stdout_thread", "stdout"), ("stderr_thread", "stderr")):
        th = getattr(proc, th_name, None)
        pipe = getattr(proc, pipe_name, None)
        if pipe is not None and (th is None or not th.is_alive()):
            try:
                pipe.close()
            except OSError:
                pass
        setattr(proc, pipe_name, None)


def pm2(*args, timeout=120, capture=None):
    if capture is None:
        capture = bool(args and args[0] == "jlist")
    cmd = [str(PM2), *args]
    kw = {"stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kw["creationflags"] = NO_WINDOW | NEW_GROUP
    else:
        kw["start_new_session"] = True
    if capture:
        kw.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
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
            _detach_pipes(proc)
            raise
        return subprocess.CompletedProcess(proc.args, code, None, None)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=DRAIN_TIMEOUT)
        except subprocess.TimeoutExpired:
            _detach_pipes(proc)
            out, err = None, None
        raise subprocess.TimeoutExpired(proc.args, timeout, output=out, stderr=err)
    except BaseException:
        _kill_tree(proc)
        _detach_pipes(proc)
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def _recover(label, *args, timeout=120):
    try:
        res = pm2(*args, timeout=timeout)
    except Exception as exc:
        log(f"{label} failed ({exc.__class__.__name__}: {exc})")
        return False
    if res.returncode != 0:
        log(f"{label} exited with code {res.returncode}")
        return False
    return True


def _decode_jlist_pass(out, offsets, decoder):
    parsed = []
    covered_end = -1
    for idx in offsets:
        if idx < covered_end:
            continue
        try:
            procs, end = decoder.raw_decode(out, idx)
        except json.JSONDecodeError:
            continue
        if isinstance(procs, list) and all(
            isinstance(x, dict) and ("pm2_env" in x or "name" in x) for x in procs
        ):
            covered_end = end
            parsed.append(procs)
    if parsed:
        non_empty = [p for p in parsed if p]
        return non_empty[-1] if non_empty else parsed[-1]
    return None


def _parse_jlist(out):
    decoder = json.JSONDecoder()
    line_offsets = [m.end() - 1 for m in re.finditer(r"(?m)^\s*\[", out)]
    res = _decode_jlist_pass(out, line_offsets, decoder)
    if res:
        return res
    all_offsets = [m.start() for m in re.finditer(r"\[", out)]
    res2 = _decode_jlist_pass(out, all_offsets, decoder)
    if res2:
        return res2
    if res is not None or res2 is not None:
        return []
    raise ValueError("no JSON array in pm2 jlist output")


def app_status():
    """'online' / 'stopped' / 'errored' / ...; None if the app is not in pm2; raises if pm2 is down."""
    res = pm2("jlist", timeout=60)
    if res.returncode != 0:
        raise RuntimeError(f"pm2 jlist exited with code {res.returncode}")
    procs = _parse_jlist(res.stdout or "")
    for p in procs:
        if isinstance(p, dict) and p.get("name") == APP:
            env = p.get("pm2_env")
            if not isinstance(env, dict) or "status" not in env:
                raise ValueError(f"missing pm2_env.status for {APP}")
            return env["status"]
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


def main():
    try:
        status = app_status()
    except Exception as exc:
        log(f"pm2 not answering ({exc.__class__.__name__}); pm2 resurrect")
        if not _recover("pm2 resurrect", "resurrect"):
            return 1
        strikes(0)
        return 0
    if status is None:
        log(f"{APP} missing from pm2; pm2 start")
        cfg = str(Path(__file__).resolve().parent / "ecosystem.config.js")
        if not _recover("pm2 start", "start", cfg, "--only", APP):
            return 1
        strikes(0)
        return 0
    if status != "online":
        log(f"{APP} is {status}; pm2 restart")
        if not _recover("pm2 restart", "restart", APP):
            return 1
        strikes(0)
        return 0
    if answers():
        if strikes():
            strikes(0)
        return 0
    n = strikes() + 1
    if n >= HUNG_STRIKES:
        log(f"dashboard not answering {n} checks in a row; pm2 restart")
        if not _recover("pm2 restart", "restart", APP):
            strikes(n)
            return 1
        strikes(0)
        return 0
    log(f"dashboard not answering (check {n}/{HUNG_STRIKES})")
    strikes(n)
    return 0


if __name__ == "__main__":
    sys.exit(main())
