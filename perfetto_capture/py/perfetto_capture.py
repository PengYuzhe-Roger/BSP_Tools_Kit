#!/usr/bin/env python3
"""
perfetto_capture.py

Capture a Perfetto trace on an Android 13+ device via adb.

Usage examples:
    python3 py/perfetto_capture.py -d 10 -v                  # 10s trace, default base preset
    python3 py/perfetto_capture.py -d 30 -p sched -n mytrace  # 30s, custom preset & name
    python3 py/perfetto_capture.py -d 5 --dry-run            # print resolved config only

Output is a .perfetto-trace protobuf file, open with https://ui.perfetto.dev .
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

# THIS_DIR = repo_root/py ; PARENT = repo_root (where configs/ lives)
PARENT_DIR = Path(__file__).resolve().parent.parent

# On-device locations (Android 13+ convention)
DEVICE_CFG_DIR = "/data/misc/perfetto-configs"            # staged textproto config dir (persistent)
DEVICE_CFG = f"{DEVICE_CFG_DIR}/perfetto_cfg.pbtx"         # staged textproto config
DEVICE_OUT = "/data/misc/perfetto-traces/trace.pb"         # perfetto output file


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def die(msg, code=1):
    """Print an error message to stderr and exit with `code`."""
    print(f"[ERROR] {msg}", file=sys.stderr)
    sys.exit(code)


def patch_duration(text, seconds):
    """Replace any `duration_ms: <N>` in a textproto config with the new value.

    This lets users override the template default without editing the .pbtx file.
    Perfetto ignores duration_ms in the textproto when the CLI -o is used, so we
    patch the config instead of relying on a separate field.
    """
    ms = int(float(seconds) * 1000)
    # Match `duration_ms:` followed by any number — replace the number.
    return re.sub(r"duration_ms\s*:\s*\d+", f"duration_ms: {ms}", text)


# ---------------------------------------------------------------------------
# adb wrapper
# ---------------------------------------------------------------------------

class AdbWrapper:
    """Thin wrapper around the adb CLI.

    - Preprends `adb -s <serial>` when a serial is given (multi-device setup).
    - Prints the full command when verbose=True.
    - Raises RuntimeError on non-zero exit by default (overridable with check=False).
    """

    def __init__(self, serial=None, verbose=False):
        self.base = ["adb"]
        if serial:
            self.base += ["-s", serial]
        self.verbose = verbose

    # --- low-level runner -------------------------------------------------
    def run(self, *parts, check=True, capture=True, timeout=None):
        cmd = self.base + list(parts)
        if self.verbose:
            print("$", " ".join(cmd))
        r = subprocess.run(
            cmd,
            capture_output=capture,
            text=True,
            timeout=timeout,
        )
        if check and r.returncode != 0:
            # Show the tail of stderr/stdout to help debugging invalid configs
            die(
                f"adb failed (rc={r.returncode}):\n"
                f"{(r.stderr or r.stdout or '').strip()[:800]}"
            )
        return r

    # --- convenience shortcuts -------------------------------------------
    def shell(self, cmd, **kw):
        return self.run("shell", cmd, **kw)

    def push(self, src, dst, **kw):
        return self.run("push", src, dst, **kw)

    def pull(self, src, dst, **kw):
        return self.run("pull", src, dst, **kw)


# ---------------------------------------------------------------------------
# Pre-flight checks
# ---------------------------------------------------------------------------

def require_env(adb):
    """Verify adb, device, and device-side perfetto are all usable."""
    # 1) adb must be installed locally
    if shutil.which("adb") is None:
        die("adb not found in PATH. Install Android platform-tools first.")

    # 2) adb executable works
    adb.run("version", capture=True, check=False)

    # 3) Device must be online
    r = adb.run("get-state", check=False)
    if r.returncode != 0 or "device" not in r.stdout:
        r2 = adb.run("devices", check=False)
        die(f"device offline or not connected. adb devices:\n{r2.stdout}")

    # 4) perfetto binary must exist on the device (Android 13+ ships it)
    r = adb.shell("which perfetto", check=False)
    if r.returncode != 0 or "perfetto" not in r.stdout:
        die("perfetto not found on device. Requires Android 13+ /system/bin/perfetto.")


# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------

def resolve_config(args):
    """Return the absolute Path to the textproto config file.

    Priority:
        1) -c <absolute-path>    (user-provided custom config)
        2) -p <preset>           (looks up configs/<preset>.pbtx under repo root)
        3) default -p base
    """
    if args.config:
        p = Path(args.config)
        if not p.is_file():
            die(f"custom config not found: {p}")
        return p

    cand = PARENT_DIR / "configs" / f"{args.preset}.pbtx"
    if not cand.is_file():
        avail = sorted(p.stem for p in (PARENT_DIR / "configs").glob("*.pbtx"))
        die(
            f"preset '{args.preset}' not found under configs/. "
            f"Available presets: {avail}"
        )
    return cand


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser():
    p = argparse.ArgumentParser(
        prog="perfetto_capture.py",
        description=(
            "Capture a Perfetto trace on an Android 13+ device via adb. "
            "Output is a .perfetto-trace protobuf file — open with "
            "https://ui.perfetto.dev"
        ),
    )
    p.add_argument(
        "-s", "--serial",
        help="adb device serial (required when multiple devices are online)",
    )
    p.add_argument(
        "-o", "--outdir",
        help="local output directory (default ./traces/<timestamp>)",
    )
    p.add_argument(
        "-n", "--name",
        help='trace file stem (default "perfetto_<preset>")',
    )
    p.add_argument(
        "-d", "--duration", type=float, default=10,
        help="trace duration in seconds, float allowed (default 10)",
    )
    p.add_argument(
        "-p", "--preset", default="base",
        help='config preset name → configs/<preset>.pbtx (default "base")',
    )
    p.add_argument(
        "-c", "--config",
        help="absolute path to a custom .pbtx config (highest priority)",
    )
    p.add_argument(
        "--no-pull", action="store_true",
        help="run perfetto on device but do not pull trace to host",
    )
    p.add_argument(
        "--no-cleanup", action="store_true",
        help="do not remove the staged config and trace.pb from the device",
    )
    p.add_argument(
        "-v", "--verbose", action="store_true",
        help="print every adb command that is executed",
    )
    p.add_argument(
        "--dry-run", action="store_true",
        help="print the resolved config and planned adb commands; do NOT execute",
    )
    return p


# ---------------------------------------------------------------------------
# Main capture flow
# ---------------------------------------------------------------------------

def main():
    args = build_parser().parse_args()
    adb = AdbWrapper(serial=args.serial, verbose=args.verbose)
    require_env(adb)

    # --- Resolve and patch the config -----------------------------------
    cfg_path = resolve_config(args)
    cfg_text_raw = cfg_path.read_text()
    cfg_text = patch_duration(cfg_text_raw, args.duration)

    # Default output filename: perfetto_<preset>.perfetto-trace
    name = args.name or f"perfetto_{args.preset}"

    # --- dry-run: show what WOULD happen --------------------------------
    if args.dry_run:
        print("===== RESOLVED CONFIG =====")
        print(f"  source : {cfg_path}")
        print(f"  preset : {args.preset}")
        print(f"  dur(s) : {args.duration}")
        print(f"  name   : {name}")
        print("===== FINAL PBTX =====")
        print(cfg_text)
        print("===== ADB COMMANDS (planned) =====")
        print(f"  adb push <tmp.pbtx> {DEVICE_CFG}")
        print(f"  adb shell rm -f {DEVICE_OUT}")
        print(f"  adb shell \"perfetto -c {DEVICE_CFG} --txt -o {DEVICE_OUT}\"  # blocking")
        if not args.no_pull:
            print(f"  adb pull {DEVICE_OUT} <outdir>/{name}.perfetto-trace")
        if not args.no_cleanup:
            print(f"  adb shell rm -f {DEVICE_CFG} {DEVICE_OUT}")
        return 0

    # --- 1) Write patched config to a local temp file -------------------
    # We cannot pipe textproto directly into perfetto reliably over adb shell,
    # so we stage the config on the device and point perfetto at the file.
    with tempfile.NamedTemporaryFile(
        "w", suffix=".pbtx", delete=False, encoding="utf-8"
    ) as f:
        f.write(cfg_text)
        local_tmp_cfg = f.name

    try:
        # --- 2) Ensure the staging dir exists, then push the config ---------
        adb.shell(f"mkdir -p {DEVICE_CFG_DIR}")
        adb.push(local_tmp_cfg, DEVICE_CFG)
    finally:
        # Always remove the local temp file
        try:
            os.unlink(local_tmp_cfg)
        except OSError:
            pass

    # --- 3) Remove any stale output from a previous run ------------------
    adb.shell(f"rm -f {DEVICE_OUT}")

    # --- 4) Run perfetto (blocking) --------------------------------------
    # adb shell -t allocates a PTY so perfetto can gracefully handle SIGINT
    # (Ctrl+C). Without -t, perfetto would be SIGKILL'd and the trace would be
    # half-written / missing its footer and therefore unparseable by ui.perfetto.dev.
    start = time.time()
    perfetto_timeout = args.duration + 20   # generous ceiling
    interrupted = False
    try:
        adb.run(
            "shell", "-t",
            f"perfetto -c {DEVICE_CFG} --txt -o {DEVICE_OUT}",
            timeout=perfetto_timeout,
        )
    except subprocess.TimeoutExpired:
        die(
            f"perfetto did not finish within {perfetto_timeout}s. "
            f"Check your config or pass a larger --duration.",
            code=2,
        )
    except KeyboardInterrupt:
        # User pressed Ctrl+C. Thanks to `adb shell -t`, perfetto on the device
        # received SIGINT too and flushed its buffers to trace.pb. Pull the
        # partial trace anyway — it is still parseable by ui.perfetto.dev.
        print("", flush=True)
        print("[WARN] Ctrl+C caught. Pulling whatever perfetto already flushed…",
              file=sys.stderr)
        interrupted = True
    elapsed = time.time() - start

    # --- 5) Verify the device produced a non-empty trace ----------------
    r = adb.shell(f"stat -c %s {DEVICE_OUT}", check=False)
    device_sz = 0
    if r.returncode == 0:
        try:
            device_sz = int(r.stdout.strip().splitlines()[0])
        except ValueError:
            device_sz = 0

    if device_sz <= 0:
        # Best-effort cleanup of the staged config
        if not args.no_cleanup:
            adb.shell(f"rm -f {DEVICE_CFG}")
        die(
            "trace output is empty. Common causes:\n"
            "  - ftrace event names are not supported by this kernel (--dry-run to preview)\n"
            "  - perfetto data sources are not registered on this build\n"
            "  - tracefs permission issue (shell must be in readtracefs group)",
            code=2,
        )

    # --- 6) Pull trace to the host ---------------------------------------
    # Output directory: ./traces/<YYYYMMDD_HHMMSS>/ unless -o was given
    if args.outdir:
        local_outdir = Path(args.outdir)
    else:
        local_outdir = PARENT_DIR / "traces" / datetime.now().strftime("%Y%m%d_%H%M%S")
    local_outdir = local_outdir.resolve()
    local_outdir.mkdir(parents=True, exist_ok=True)
    local_out = local_outdir / f"{name}.perfetto-trace"

    host_sz = "N/A"
    if not args.no_pull:
        adb.pull(DEVICE_OUT, str(local_out))
        host_sz = local_out.stat().st_size if local_out.exists() else 0

    # --- 7) Cleanup ------------------------------------------------------
    if not args.no_cleanup:
        adb.shell(f"rm -f {DEVICE_CFG} {DEVICE_OUT}")

    # --- Done ------------------------------------------------------------
    print(
        f"OK: {local_out}  "
        f"(device={device_sz}B, host={host_sz}B, {elapsed:.1f}s)"
    )
    print("Open in Perfetto UI: https://ui.perfetto.dev")
    return 0


if __name__ == "__main__":
    sys.exit(main())
