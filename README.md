# antigravity-ssd-guard

Deterministic, zero-dependency workaround for Google Antigravity's `LogProgress` $O(N^2)$ SSD write-amplification bug (confirmed live on Antigravity `2.36`–`2.40.0`).

## The Bug

When Antigravity runs a background task, `language_server`'s `LogProgress` buffers accumulated stdout/stderr in memory and **rewrites the entire** `~/.gemini/antigravity/brain/<conv>/.system_generated/tasks/task-<N>.log` file in place (`O_TRUNC`) once per second whenever even a single byte of new output arrives.

Measured on macOS (`Antigravity 2.40.0`, `proc_pid_rusage`):

| Background task output | New output rate | `language_server` logical writes | `language_server` physical SSD writes | Write amplification |
| :--- | :--- | :--- | :--- | :--- |
| `200 KB` initial + ticks | `9 B/s` | `400 KB/s` | `204 KB/s` | ~22,600× physical |
| `1 MB` initial + ticks | `9 B/s` | `1,248 KB/s` | `1,028 KB/s` | ~114,000× physical |
| `1 MB` after `task-*.log -> /dev/null` | `9 B/s` | `192 KB/s` | **`0.0 KB/s`** | **Eliminated** |

A runaway multi-hundred-MB or multi-GB background command emitting periodic output can burn **>1 GB/s (~100+ TB/day)** onto an internal NVMe SSD.

## How This Guard Fixes It Deterministically

1. Truncating or deleting `task-<N>.log` does **not** help — `language_server` still holds the full buffer in RAM and rewrites the whole file 1 second later.
2. Instead, `antigravity-ssd-guard` watches active conversations and **atomically replaces** any actively-rewriting oversized `task-<N>.log` with a symlink to `/dev/null` (`os.symlink` + `os.replace`).
3. Because `LogProgress` opens the path in place and follows symlinks, every subsequent 1-second full-file rewrite goes straight to `/dev/null` (**0 B/s physical SSD writes**).
4. **Zero task interruption & full final output preserved:** `language_server` does not error or abort the task, and when the task finishes it still writes the complete output to `steps/<N>/output.txt` and delivers the result cleanly.

### Trigger Rules (Safe by Default)

- **Only targets** regular files matching `brain/<conv>/.system_generated/tasks/task-<N>.log`. Never touches `steps/*/output.txt`, `transcript*.jsonl`, artifacts, scratch files, or conversation DBs.
- **Never touches completed logs** (skips any task whose `steps/<N>/output.txt` already exists, and ignores static historical logs).
- **Active loop trigger:** size `>= 1 MiB` AND `mtime_ns` advances across ticks (proving an active rewrite loop).
- **Sudden burst trigger:** size `>= 10 MiB` AND modified within the last `30s` (catches giant single-line dumps on the very first check).
- **Zero-write idle:** writes 0 bytes to disk unless an active burner is actually neutralized.

## Quick Start (macOS)

```bash
git clone https://github.com/lotar/antigravity-ssd-guard.git
cd antigravity-ssd-guard
./install.sh
```

Check live status & `language_server` cumulative I/O:

```bash
python3 ag_ssd_guard.py --status
```

Dry-run one sweep without touching anything:

```bash
python3 ag_ssd_guard.py --once --dry-run
```

Uninstall cleanly once Google ships a patched Antigravity build:

```bash
./uninstall.sh          # unloads & removes LaunchAgent
./uninstall.sh --purge  # also removes guard logs
```

### Configuration (Optional Env Vars for `install.sh`)

```bash
AG_GUARD_ACTIVE_MB=2.0 AG_GUARD_BURST_MB=15.0 AG_GUARD_INTERVAL_S=3.0 ./install.sh
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## Honest Scope & Caveats

- **What it eliminates:** 100% of the catastrophic `LogProgress` $O(N^2)$ SSD burner.
- **Minor trade-off:** While a neutralized (`>= 1 MiB`) task is *still running*, reading its raw `tasks/task-<N>.log` file directly returns empty. `manage_task` and the final `steps/<N>/output.txt` remain intact.
- **RAM usage:** `language_server` still buffers a runaway command's stdout in memory until the process exits; the guard sends a macOS notification when it neutralizes a log so you know a noisy background command is running.
- **Baseline SQLite/protobuf writes:** This guard does not change Antigravity's 32 KB SQLite WAL pages or `agyhub_summaries_proto.pb` (~10 GB/day physical on macOS ≈ ~3.7 TB/year). To move *all* Antigravity writes off an internal SSD, symlink `~/.gemini/antigravity` onto a replaceable external NVMe volume while Antigravity is quit.

## License

[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE) ([the-shop/mitnc](https://github.com/the-shop/mitnc)).
