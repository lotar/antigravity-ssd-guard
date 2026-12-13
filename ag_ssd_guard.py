#!/usr/bin/env python3
"""Antigravity SSD Guard — deterministic mitigation for Antigravity's LogProgress
O(N^2) write-amplification bug.

In Google Antigravity (confirmed on 2.36–2.40.0), language_server's LogProgress
rewrites the entire background-task log file (task-<N>.log) from scratch in place
every second whenever new output arrives. A multi-megabyte or multi-gigabyte
background command emitting occasional output can burn hundreds of MB/s to >1 GB/s
of continuous NVMe writes.

This guard watches active conversation task logs and atomically replaces any
actively-rewriting oversized task-*.log with a symlink to /dev/null. Because
LogProgress opens the path in place and follows symlinks, subsequent full-file
rewrites go straight to /dev/null (0 B/s physical SSD writes) while the task
continues running normally and still writes its complete final output to
steps/<N>/output.txt upon completion.
"""

from __future__ import annotations

import argparse
import ctypes
import datetime as _dt
import json
import os
import platform
import re
import secrets
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

TASK_LOG_RE = re.compile(r"^task-(\d+)\.log$")
DEFAULT_INTERVAL_S = 3.0
DEFAULT_DISCOVERY_INTERVAL_S = 30.0
DEFAULT_FULL_SWEEP_S = 300.0
DEFAULT_ACTIVE_WINDOW_S = 600.0
DEFAULT_ACTIVE_THRESHOLD_MB = 1.0
DEFAULT_BURST_THRESHOLD_MB = 10.0
DEFAULT_BURST_MAX_AGE_S = 30.0
MAX_LOG_BYTES = 1_048_576


def default_antigravity_dir() -> Path:
    env_gemini = os.environ.get("ANTIGRAVITY_GEMINI_DIR")
    if env_gemini:
        p = Path(env_gemini).expanduser()
        if (p / "antigravity").exists():
            return p / "antigravity"
        return p
    return Path.home() / ".gemini" / "antigravity"


def default_log_file() -> Path:
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Logs" / "antigravity-ssd-guard.log"
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    return state_home / "antigravity-ssd-guard" / "guard.log"


def fmt_bytes(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024.0:
            return f"{num:.2f} {unit}"
        num /= 1024.0
    return f"{num:.2f} PB"


def append_rotating_log(log_file: Path, record: dict) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        if log_file.exists() and log_file.stat().st_size >= MAX_LOG_BYTES:
            backup = log_file.with_suffix(log_file.suffix + ".1")
            os.replace(log_file, backup)
    except OSError:
        pass
    line = json.dumps(record, sort_keys=True) + "\n"
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(line)


def send_notification(title: str, message: str) -> None:
    if platform.system() != "Darwin":
        return
    # Escape backslashes and double quotes for AppleScript string literals.
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{safe_msg}" with title "{safe_title}"'
    try:
        subprocess.run(
            ["osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
    except Exception:
        pass


def step_output_exists(task_log: Path, task_num: str) -> bool:
    """Return True if the corresponding completed step output file already exists."""
    # task_log = <brain>/<conv>/.system_generated/tasks/task-<N>.log
    sys_gen = task_log.parent.parent
    step_out = sys_gen / "steps" / task_num / "output.txt"
    return step_out.exists()


def neutralize_task_log(task_log: Path) -> Tuple[bool, str]:
    """Atomically replace a regular task-*.log file with a symlink to /dev/null.

    Returns (changed, reason).
    """
    m = TASK_LOG_RE.match(task_log.name)
    if not m or task_log.parent.name != "tasks" or task_log.parent.parent.name != ".system_generated":
        return False, "refused_non_task_log_path"

    try:
        st = os.lstat(task_log)
    except FileNotFoundError:
        return False, "missing"
    except OSError as exc:
        return False, f"lstat_error:{exc}"

    if stat.S_ISLNK(st.st_mode):
        return False, "already_symlink"
    if not stat.S_ISREG(st.st_mode):
        return False, "not_regular_file"

    tmp_name = f".ag-ssd-guard-{os.getpid()}-{secrets.token_hex(4)}.tmp"
    tmp_path = task_log.parent / tmp_name
    try:
        os.symlink(os.devnull, tmp_path)
        os.replace(tmp_path, task_log)
        return True, "symlinked_to_devnull"
    except OSError as exc:
        try:
            if os.path.lexists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        return False, f"replace_error:{exc}"


class GuardConfig:
    def __init__(
        self,
        antigravity_dir: Path,
        active_threshold_bytes: int,
        burst_threshold_bytes: int,
        burst_max_age_s: float = DEFAULT_BURST_MAX_AGE_S,
        active_window_s: float = DEFAULT_ACTIVE_WINDOW_S,
        interval_s: float = DEFAULT_INTERVAL_S,
        discovery_interval_s: float = DEFAULT_DISCOVERY_INTERVAL_S,
        full_sweep_s: float = DEFAULT_FULL_SWEEP_S,
        dry_run: bool = False,
        notify: bool = True,
        log_file: Optional[Path] = None,
    ) -> None:
        self.antigravity_dir = antigravity_dir
        self.brain_dir = antigravity_dir / "brain"
        self.conversations_dir = antigravity_dir / "conversations"
        self.active_threshold_bytes = active_threshold_bytes
        self.burst_threshold_bytes = burst_threshold_bytes
        self.burst_max_age_s = burst_max_age_s
        self.active_window_s = active_window_s
        self.interval_s = interval_s
        self.discovery_interval_s = discovery_interval_s
        self.full_sweep_s = full_sweep_s
        self.dry_run = dry_run
        self.notify = notify
        self.log_file = log_file or default_log_file()


class SSDGuard:
    def __init__(self, cfg: GuardConfig) -> None:
        self.cfg = cfg
        # Map task_log path -> (last_mtime_ns, last_size, last_seen_monotonic)
        self._seen: Dict[Path, Tuple[int, int, float]] = {}
        self._active_convs: Dict[str, float] = {}
        self._last_full_sweep: float = 0.0
        self._last_conv_scan: float = 0.0
        self._last_conv_dir_mtime_ns: int = -1
        self._last_brain_dir_mtime_ns: int = -1
        self.conv_scan_count: int = 0
        self.neutralized_count: int = 0

    def _dir_mtime_ns(self, path: Path) -> int:
        try:
            return os.stat(path).st_mtime_ns
        except OSError:
            return -1

    def _discover_active_conversations(self, now: float, mono: float) -> Set[str]:
        active: Set[str] = set()
        cutoff = now - self.cfg.active_window_s

        conv_dir = self.cfg.conversations_dir
        brain_dir = self.cfg.brain_dir
        conv_mtime = self._dir_mtime_ns(conv_dir)
        brain_mtime = self._dir_mtime_ns(brain_dir)

        dir_changed = (
            conv_mtime != self._last_conv_dir_mtime_ns
            or brain_mtime != self._last_brain_dir_mtime_ns
        )
        interval_due = (
            self._last_conv_scan == 0.0
            or (mono - self._last_conv_scan) >= self.cfg.discovery_interval_s
        )

        # 1. Rescan conversations/*.db-wal only when a new dir entry appears or the discovery interval elapses.
        if dir_changed or interval_due:
            self._last_conv_scan = mono
            self._last_conv_dir_mtime_ns = conv_mtime
            self._last_brain_dir_mtime_ns = brain_mtime
            self.conv_scan_count += 1

            if conv_dir.is_dir():
                try:
                    with os.scandir(conv_dir) as it:
                        for entry in it:
                            name = entry.name
                            if not name.endswith(".db-wal"):
                                continue
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if st.st_mtime >= cutoff:
                                conv_id = name[:-7]
                                active.add(conv_id)
                                self._active_convs[conv_id] = now
                except OSError:
                    pass

            # Also pick up newly-created brain/<conv> directories immediately even before WAL exists.
            if dir_changed and brain_dir.is_dir():
                try:
                    with os.scandir(brain_dir) as it:
                        for entry in it:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                            try:
                                st = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if st.st_mtime >= cutoff:
                                active.add(entry.name)
                                self._active_convs[entry.name] = now
                except OSError:
                    pass

        # 2. Recently active conversations cached from earlier ticks.
        for conv_id, ts in list(self._active_convs.items()):
            if now - ts <= self.cfg.active_window_s:
                active.add(conv_id)
            else:
                del self._active_convs[conv_id]

        return active

    def _iter_candidate_task_dirs(
        self, now: float, mono: float, force_full: bool = False
    ) -> Iterable[Path]:
        brain_dir = self.cfg.brain_dir
        if not brain_dir.is_dir():
            return

        do_full = force_full or (now - self._last_full_sweep >= self.cfg.full_sweep_s)
        if do_full:
            self._last_full_sweep = now
            try:
                with os.scandir(brain_dir) as it:
                    for entry in it:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        tdir = Path(entry.path) / ".system_generated" / "tasks"
                        if tdir.is_dir():
                            yield tdir
            except OSError:
                return
            return

        for conv_id in self._discover_active_conversations(now, mono):
            tdir = brain_dir / conv_id / ".system_generated" / "tasks"
            if tdir.is_dir():
                yield tdir

    def sweep(self, force_full: bool = False) -> List[dict]:
        """Run one inspection sweep. Returns list of neutralization (or dry-run) events."""
        now = time.time()
        mono = time.monotonic()
        events: List[dict] = []

        for tdir in self._iter_candidate_task_dirs(now, mono, force_full=force_full):
            conv_id = tdir.parent.parent.name
            try:
                with os.scandir(tdir) as it:
                    for entry in it:
                        m = TASK_LOG_RE.match(entry.name)
                        if not m:
                            continue
                        task_num = m.group(1)
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue

                        # Skip symlinks (already neutralized) and non-regular files.
                        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                            self._seen.pop(Path(entry.path), None)
                            continue

                        if st.st_size < self.cfg.active_threshold_bytes:
                            continue

                        p = Path(entry.path)

                        # Never touch a log whose task has already finished.
                        if step_output_exists(p, task_num):
                            self._seen.pop(p, None)
                            continue

                        age_s = max(0.0, now - st.st_mtime)
                        if age_s <= self.cfg.active_window_s:
                            self._active_convs[conv_id] = now

                        prev = self._seen.get(p)
                        trigger_reason: Optional[str] = None

                        if prev is not None and st.st_mtime_ns > prev[0]:
                            trigger_reason = "active_rewrite_over_threshold"
                        elif (
                            st.st_size >= self.cfg.burst_threshold_bytes
                            and age_s <= self.cfg.burst_max_age_s
                        ):
                            trigger_reason = "burst_over_threshold"

                        self._seen[p] = (st.st_mtime_ns, st.st_size, mono)

                        if not trigger_reason:
                            continue

                        if self.cfg.dry_run:
                            ev = {
                                "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                                "action": "dry_run_would_neutralize",
                                "reason": trigger_reason,
                                "conversation_id": conv_id,
                                "task_log": str(p),
                                "size_bytes": st.st_size,
                                "age_s": round(age_s, 2),
                            }
                            events.append(ev)
                            continue

                        changed, status = neutralize_task_log(p)
                        ev = {
                            "ts": _dt.datetime.now(_dt.timezone.utc).isoformat(),
                            "action": "neutralized" if changed else "skipped",
                            "status": status,
                            "reason": trigger_reason,
                            "conversation_id": conv_id,
                            "task_log": str(p),
                            "size_bytes": st.st_size,
                            "age_s": round(age_s, 2),
                        }
                        events.append(ev)
                        if changed:
                            self.neutralized_count += 1
                            self._seen.pop(p, None)
                            append_rotating_log(self.cfg.log_file, ev)
                            if self.cfg.notify:
                                send_notification(
                                    "Antigravity SSD Guard",
                                    f"Neutralized {entry.name} ({fmt_bytes(st.st_size)}) in {conv_id[:8]} -> /dev/null",
                                )
            except OSError:
                continue

        # Prune stale entries from _seen to keep memory bounded.
        stale_cutoff = mono - max(self.cfg.active_window_s, 300.0)
        for path_key, (_, _, last_mono) in list(self._seen.items()):
            if last_mono < stale_cutoff:
                del self._seen[path_key]

        return events


# --- Diagnostics / Status helpers ---


class _MacRUsageInfoV4(ctypes.Structure):
    _fields_ = [
        ("ri_uuid", ctypes.c_uint8 * 16),
        ("ri_user_time", ctypes.c_uint64),
        ("ri_system_time", ctypes.c_uint64),
        ("ri_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_interrupt_wkups", ctypes.c_uint64),
        ("ri_pageins", ctypes.c_uint64),
        ("ri_wired_size", ctypes.c_uint64),
        ("ri_resident_size", ctypes.c_uint64),
        ("ri_phys_footprint", ctypes.c_uint64),
        ("ri_proc_start_abstime", ctypes.c_uint64),
        ("ri_proc_exit_abstime", ctypes.c_uint64),
        ("ri_child_user_time", ctypes.c_uint64),
        ("ri_child_system_time", ctypes.c_uint64),
        ("ri_child_pkg_idle_wkups", ctypes.c_uint64),
        ("ri_child_interrupt_wkups", ctypes.c_uint64),
        ("ri_child_pageins", ctypes.c_uint64),
        ("ri_child_elapsed_abstime", ctypes.c_uint64),
        ("ri_diskio_bytesread", ctypes.c_uint64),
        ("ri_diskio_byteswritten", ctypes.c_uint64),
        ("ri_cpu_time_qos_default", ctypes.c_uint64),
        ("ri_cpu_time_qos_maintenance", ctypes.c_uint64),
        ("ri_cpu_time_qos_background", ctypes.c_uint64),
        ("ri_cpu_time_qos_utility", ctypes.c_uint64),
        ("ri_cpu_time_qos_legacy", ctypes.c_uint64),
        ("ri_cpu_time_qos_user_initiated", ctypes.c_uint64),
        ("ri_cpu_time_qos_user_interactive", ctypes.c_uint64),
        ("ri_billed_system_time", ctypes.c_uint64),
        ("ri_serviced_system_time", ctypes.c_uint64),
        ("ri_logical_writes", ctypes.c_uint64),
        ("ri_lifetime_max_phys_footprint", ctypes.c_uint64),
        ("ri_instructions", ctypes.c_uint64),
        ("ri_cycles", ctypes.c_uint64),
        ("ri_billed_energy", ctypes.c_uint64),
        ("ri_serviced_energy", ctypes.c_uint64),
        ("ri_interval_max_phys_footprint", ctypes.c_uint64),
        ("ri_runnable_time", ctypes.c_uint64),
    ]


def get_language_server_io() -> List[dict]:
    results: List[dict] = []
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,etime,args"], text=True)
    except Exception:
        return results

    libproc = None
    if platform.system() == "Darwin":
        try:
            libproc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        except OSError:
            libproc = None

    for line in out.splitlines()[1:]:
        if "language_server" not in line or "antigravity" not in line.lower():
            continue
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid = int(parts[0])
        etime = parts[1]
        info: dict = {"pid": pid, "uptime": etime}
        if libproc is not None:
            ru = _MacRUsageInfoV4()
            if libproc.proc_pid_rusage(pid, 4, ctypes.byref(ru)) == 0:
                info["physical_written"] = fmt_bytes(ru.ri_diskio_byteswritten)
                info["logical_written"] = fmt_bytes(ru.ri_logical_writes)
                info["physical_read"] = fmt_bytes(ru.ri_diskio_bytesread)
        elif platform.system() == "Linux":
            io_path = Path(f"/proc/{pid}/io")
            if io_path.exists():
                for row in io_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if row.startswith("write_bytes:"):
                        info["physical_written"] = fmt_bytes(int(row.split(":")[1].strip()))
                    elif row.startswith("wchar:"):
                        info["logical_written"] = fmt_bytes(int(row.split(":")[1].strip()))
        results.append(info)
    return results


def print_status(cfg: GuardConfig) -> int:
    brain_dir = cfg.brain_dir
    total_logs = 0
    total_bytes = 0
    neutralized_symlinks = 0
    largest: List[Tuple[int, str]] = []

    if brain_dir.is_dir():
        for conv in brain_dir.iterdir():
            tdir = conv / ".system_generated" / "tasks"
            if not tdir.is_dir():
                continue
            try:
                for entry in tdir.iterdir():
                    if not TASK_LOG_RE.match(entry.name):
                        continue
                    try:
                        st = os.lstat(entry)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        try:
                            if os.readlink(entry) == os.devnull:
                                neutralized_symlinks += 1
                        except OSError:
                            pass
                    elif stat.S_ISREG(st.st_mode):
                        total_logs += 1
                        total_bytes += st.st_size
                        largest.append((st.st_size, str(entry)))
            except OSError:
                continue

    largest.sort(reverse=True)
    ls_procs = get_language_server_io()

    print(f"Antigravity dir       : {cfg.antigravity_dir}")
    print(f"Active threshold      : {fmt_bytes(cfg.active_threshold_bytes)}")
    print(f"Burst threshold       : {fmt_bytes(cfg.burst_threshold_bytes)} (age <= {cfg.burst_max_age_s:.0f}s)")
    print(f"Task logs (regular)   : {total_logs} ({fmt_bytes(total_bytes)})")
    print(f"Neutralized symlinks  : {neutralized_symlinks}")
    if ls_procs:
        print("language_server I/O   :")
        for proc in ls_procs:
            print(f"  PID {proc['pid']} (up {proc['uptime']}): "
                  f"physical_w={proc.get('physical_written', 'n/a')}, "
                  f"logical_w={proc.get('logical_written', 'n/a')}, "
                  f"physical_r={proc.get('physical_read', 'n/a')}")
    else:
        print("language_server I/O   : not running")

    if largest:
        print("Top 5 task logs       :")
        for sz, path in largest[:5]:
            print(f"  {fmt_bytes(sz):>10s}  {path}")

    if cfg.log_file.exists():
        lines = cfg.log_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        print(f"Guard log ({cfg.log_file}): {len(lines)} event(s)")
        for ln in lines[-5:]:
            print(f"  {ln}")
    else:
        print(f"Guard log ({cfg.log_file}): 0 events")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="antigravity-ssd-guard",
        description="Deterministic mitigation for Antigravity LogProgress O(N^2) SSD write amplification.",
    )
    p.add_argument(
        "--antigravity-dir",
        type=Path,
        default=default_antigravity_dir(),
        help="Path to Antigravity data dir (default: ~/.gemini/antigravity)",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_S,
        help=f"Active poll interval in seconds (default: {DEFAULT_INTERVAL_S})",
    )
    p.add_argument(
        "--discovery-interval",
        type=float,
        default=DEFAULT_DISCOVERY_INTERVAL_S,
        help=f"Conversation WAL discovery interval in seconds (default: {DEFAULT_DISCOVERY_INTERVAL_S})",
    )
    p.add_argument(
        "--full-sweep-interval",
        type=float,
        default=DEFAULT_FULL_SWEEP_S,
        help=f"Full brain scan interval in seconds (default: {DEFAULT_FULL_SWEEP_S})",
    )
    p.add_argument(
        "--active-mb",
        type=float,
        default=DEFAULT_ACTIVE_THRESHOLD_MB,
        help=f"Size threshold in MiB for actively-rewriting task logs (default: {DEFAULT_ACTIVE_THRESHOLD_MB})",
    )
    p.add_argument(
        "--burst-mb",
        type=float,
        default=DEFAULT_BURST_THRESHOLD_MB,
        help=f"Immediate size threshold in MiB for freshly-modified task logs (default: {DEFAULT_BURST_THRESHOLD_MB})",
    )
    p.add_argument(
        "--log-file",
        type=Path,
        default=default_log_file(),
        help="Path to JSONL event log (only written when an event occurs)",
    )
    p.add_argument("--dry-run", action="store_true", help="Report matches without modifying files")
    p.add_argument("--no-notify", action="store_true", help="Disable macOS desktop notifications")
    p.add_argument("--once", action="store_true", help="Run one full sweep and exit")
    p.add_argument("--status", action="store_true", help="Print status & language_server I/O and exit")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    cfg = GuardConfig(
        antigravity_dir=args.antigravity_dir.expanduser(),
        active_threshold_bytes=int(args.active_mb * 1024 * 1024),
        burst_threshold_bytes=int(args.burst_mb * 1024 * 1024),
        interval_s=max(0.5, args.interval),
        discovery_interval_s=max(1.0, args.discovery_interval),
        full_sweep_s=max(5.0, args.full_sweep_interval),
        dry_run=args.dry_run,
        notify=not args.no_notify,
        log_file=args.log_file.expanduser(),
    )

    if args.status:
        return print_status(cfg)

    guard = SSDGuard(cfg)

    if args.once:
        events = guard.sweep(force_full=True)
        for ev in events:
            print(json.dumps(ev, sort_keys=True))
        return 0

    stop = False

    def _handle_stop(_signum: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    # Initial full sweep on startup, then lightweight active sweeps.
    guard.sweep(force_full=True)
    while not stop:
        # Sleep in small increments so SIGTERM exits promptly.
        deadline = time.monotonic() + cfg.interval_s
        while not stop and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
        if stop:
            break
        guard.sweep(force_full=False)

    return 0


if __name__ == "__main__":
    sys.exit(main())
