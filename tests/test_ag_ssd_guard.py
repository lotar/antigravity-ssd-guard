import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import ag_ssd_guard as guard_mod


class TestAntigravitySSDGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conv_id = "11111111-2222-3333-4444-555555555555"
        self.tasks_dir = self.root / "brain" / self.conv_id / ".system_generated" / "tasks"
        self.steps_dir = self.root / "brain" / self.conv_id / ".system_generated" / "steps"
        self.convs_dir = self.root / "conversations"
        self.tasks_dir.mkdir(parents=True)
        self.steps_dir.mkdir(parents=True)
        self.convs_dir.mkdir(parents=True)
        (self.convs_dir / f"{self.conv_id}.db-wal").write_bytes(b"wal")
        self.log_file = self.root / "guard.log"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_guard(self, active_bytes=1024 * 1024, burst_bytes=10 * 1024 * 1024, dry_run=False):
        cfg = guard_mod.GuardConfig(
            antigravity_dir=self.root,
            active_threshold_bytes=active_bytes,
            burst_threshold_bytes=burst_bytes,
            dry_run=dry_run,
            notify=False,
            log_file=self.log_file,
        )
        return guard_mod.SSDGuard(cfg)

    def test_small_active_log_is_never_touched(self) -> None:
        log = self.tasks_dir / "task-1.log"
        log.write_bytes(b"x" * 100_000)
        g = self._make_guard()
        self.assertEqual(g.sweep(force_full=True), [])
        # Advance mtime repeatedly while still < 1 MiB.
        time.sleep(0.02)
        log.write_bytes(b"x" * 200_000)
        self.assertEqual(g.sweep(force_full=False), [])
        self.assertFalse(log.is_symlink())
        self.assertFalse(self.log_file.exists())

    def test_static_historical_large_log_is_never_touched(self) -> None:
        log = self.tasks_dir / "task-2.log"
        log.write_bytes(b"y" * (2 * 1024 * 1024))
        old_ts = time.time() - 3600
        os.utime(log, (old_ts, old_ts))
        g = self._make_guard()
        self.assertEqual(g.sweep(force_full=True), [])
        self.assertEqual(g.sweep(force_full=False), [])
        self.assertFalse(log.is_symlink())

    def test_active_rewriting_log_over_1mb_is_neutralized(self) -> None:
        log = self.tasks_dir / "task-3.log"
        log.write_bytes(b"a" * (1_100_000))
        g = self._make_guard()

        # First tick observes initial mtime; should not neutralize yet (< burst threshold).
        self.assertEqual(g.sweep(force_full=True), [])
        self.assertFalse(log.is_symlink())

        # Second rewrite advances mtime_ns -> triggers deterministic neutralization.
        time.sleep(0.02)
        log.write_bytes(b"a" * (1_100_010))
        events = g.sweep(force_full=False)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "neutralized")
        self.assertEqual(events[0]["reason"], "active_rewrite_over_threshold")
        self.assertTrue(log.is_symlink())
        self.assertEqual(os.readlink(log), os.devnull)
        self.assertTrue(self.log_file.exists())

        # Subsequent sweep is a clean no-op.
        self.assertEqual(g.sweep(force_full=False), [])

    def test_burst_over_10mb_is_neutralized_on_first_sweep(self) -> None:
        log = self.tasks_dir / "task-4.log"
        log.write_bytes(b"b" * (10 * 1024 * 1024 + 128))
        g = self._make_guard()
        events = g.sweep(force_full=True)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "neutralized")
        self.assertEqual(events[0]["reason"], "burst_over_threshold")
        self.assertTrue(log.is_symlink())
        self.assertEqual(os.readlink(log), os.devnull)

    def test_completed_task_with_step_output_is_skipped(self) -> None:
        log = self.tasks_dir / "task-5.log"
        log.write_bytes(b"c" * (12 * 1024 * 1024))
        step_dir = self.steps_dir / "5"
        step_dir.mkdir(parents=True)
        (step_dir / "output.txt").write_text("done")

        g = self._make_guard()
        self.assertEqual(g.sweep(force_full=True), [])
        self.assertFalse(log.is_symlink())

    def test_dry_run_never_mutates_files(self) -> None:
        log = self.tasks_dir / "task-6.log"
        log.write_bytes(b"d" * (11 * 1024 * 1024))
        g = self._make_guard(dry_run=True)
        events = g.sweep(force_full=True)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["action"], "dry_run_would_neutralize")
        self.assertFalse(log.is_symlink())
        self.assertFalse(self.log_file.exists())

    def test_non_task_files_refused(self) -> None:
        scratch = self.root / "brain" / self.conv_id / "scratch"
        scratch.mkdir(parents=True)
        other = scratch / "task-99.log"
        other.write_bytes(b"z" * (15 * 1024 * 1024))
        changed, reason = guard_mod.neutralize_task_log(other)
        self.assertFalse(changed)
        self.assertEqual(reason, "refused_non_task_log_path")
        self.assertFalse(other.is_symlink())

        # Also check random filename inside tasks dir.
        weird = self.tasks_dir / "notes.log"
        weird.write_bytes(b"z" * (15 * 1024 * 1024))
        g = self._make_guard()
        self.assertEqual(g.sweep(force_full=True), [])
        self.assertFalse(weird.is_symlink())

    def test_writing_through_symlink_goes_to_devnull(self) -> None:
        log = self.tasks_dir / "task-7.log"
        log.write_bytes(b"e" * (11 * 1024 * 1024))
        g = self._make_guard()
        g.sweep(force_full=True)
        self.assertTrue(log.is_symlink())

        # Simulate LogProgress O_TRUNC full rewrite through the symlink.
        with open(log, "wb") as fh:
            fh.write(b"f" * 500_000)
        st = os.lstat(log)
        self.assertTrue(stat.S_ISLNK(st.st_mode))
        self.assertEqual(os.path.getsize(log), 0)

    def test_discovery_skips_rescan_between_intervals_and_wakes_on_new_conv(self) -> None:
        cfg = guard_mod.GuardConfig(
            antigravity_dir=self.root,
            active_threshold_bytes=1024 * 1024,
            burst_threshold_bytes=10 * 1024 * 1024,
            discovery_interval_s=60.0,
            full_sweep_s=300.0,
            notify=False,
            log_file=self.log_file,
        )
        g = guard_mod.SSDGuard(cfg)
        # Initial full sweep sets _last_full_sweep without running WAL discovery yet.
        g.sweep(force_full=True)
        self.assertEqual(g.conv_scan_count, 0)

        # First fast sweep runs WAL discovery once.
        g.sweep(force_full=False)
        self.assertEqual(g.conv_scan_count, 1)

        # Immediate second fast sweep with unchanged dir mtimes skips WAL rescan.
        g.sweep(force_full=False)
        self.assertEqual(g.conv_scan_count, 1)

        # Creating a brand-new conversation changes conversations/ dir mtime -> immediate rescan!
        time.sleep(0.02)
        new_conv = "99999999-8888-7777-6666-555555555555"
        (self.convs_dir / f"{new_conv}.db-wal").write_bytes(b"new-wal")
        new_tasks = self.root / "brain" / new_conv / ".system_generated" / "tasks"
        new_tasks.mkdir(parents=True)
        burst_log = new_tasks / "task-1.log"
        burst_log.write_bytes(b"z" * (11 * 1024 * 1024))

        events = g.sweep(force_full=False)
        self.assertEqual(g.conv_scan_count, 2)
        self.assertEqual(len(events), 1)
        self.assertTrue(burst_log.is_symlink())


if __name__ == "__main__":
    unittest.main()
