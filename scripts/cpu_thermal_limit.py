#!/usr/bin/env python3
"""Optional generic Linux CPU thermal frequency limiter (dry-run by default).

Hardware-dependent: requires Linux /sys/class/hwmon temperature inputs and
cpufreq scaling_governor / scaling_max_freq control files mapped into CONTROL_DIR.
Defaults to dry-run unless THERMAL_APPLY=true or --apply is explicitly passed.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
from threading import Event
from time import sleep

STOP = Event()


def compute_limits(
    temp_mc: int,
    cap_khz: int,
    cool_ticks: int,
    *,
    min_khz: int,
    max_khz: int,
    high_mc: int,
    soft_mc: int,
    cool_mc: int,
    step_khz: int = 200_000,
    recovery_ticks: int = 9,
) -> tuple[int, int]:
    """Compute next (max_freq_khz, cool_ticks) with fast backoff and slow recovery."""
    if temp_mc >= high_mc:
        return min_khz, 0
    if temp_mc >= soft_mc:
        return max(min_khz, cap_khz - step_khz), 0
    if temp_mc > cool_mc:
        return cap_khz, 0
    if cool_ticks >= recovery_ticks:
        return min(max_khz, cap_khz + step_khz), 0
    return cap_khz, cool_ticks + 1


def discover_hwmon_inputs(hwmon_root: Path, allowed_names: tuple[str, ...]) -> list[Path]:
    """Locate temp*_input files for the first matching hwmon driver name."""
    for entry in sorted(hwmon_root.glob("hwmon*")):
        name_file = entry / "name"
        if not name_file.is_file():
            continue
        name = name_file.read_text(encoding="utf-8", errors="ignore").strip()
        if name in allowed_names:
            inputs = sorted(entry.glob("temp*_input"))
            if inputs:
                return inputs
    raise RuntimeError(f"No matching hwmon sensor found for {allowed_names}")


def discover_control_pairs(control_dir: Path) -> list[tuple[Path, Path]]:
    """Pair govN and maxN files dynamically (supports any CPU policy count)."""
    govs = sorted(control_dir.glob("gov*"))
    pairs: list[tuple[Path, Path]] = []
    for gov in govs:
        suffix = gov.name[3:]
        max_file = control_dir / f"max{suffix}"
        if max_file.exists():
            pairs.append((gov, max_file))
    if not pairs:
        raise RuntimeError(f"No govN/maxN control pairs found in {control_dir}")
    return pairs


def apply_value(path: Path, target: str, *, is_max_freq: bool = False, apply_writes: bool = False) -> None:
    current = path.read_text(encoding="utf-8").strip()
    if current == target:
        return
    if not apply_writes:
        return
    path.write_text(f"{target}\n", encoding="utf-8")
    for _ in range(10):
        value = path.read_text(encoding="utf-8").strip()
        if value == target:
            return
        if is_max_freq:
            try:
                if int(value) < int(target):
                    return
            except ValueError:
                pass
        sleep(0.05)
    raise RuntimeError(f"Unable to set {path} to {target}, got {value}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Optional Linux CPU thermal limiter (dry-run by default).")
    parser.add_argument("--apply", action="store_true", help="Write governor/frequency limits to control files.")
    parser.add_argument("--once", action="store_true", help="Run a single sample iteration and exit.")
    args = parser.parse_args(argv)

    apply_writes = args.apply or os.getenv("THERMAL_APPLY", "false").strip().lower() in ("1", "true", "yes", "on")
    hwmon_root = Path(os.getenv("HWMON_ROOT", "/sys/class/hwmon"))
    control_dir = Path(os.getenv("CONTROL_DIR", "/control"))
    no_turbo_path = Path(os.getenv("NO_TURBO_PATH", "/sys/devices/system/cpu/intel_pstate/no_turbo"))
    allowed_names = tuple(
        n.strip() for n in os.getenv("CPU_HWMON_NAMES", "coretemp,k10temp,zenpower").split(",") if n.strip()
    )
    min_khz = int(os.getenv("CPU_MIN_KHZ", "800000"))
    max_khz = int(os.getenv("CPU_MAX_KHZ", "2000000"))
    high_mc = int(os.getenv("CPU_TEMP_HIGH_MC", "68000"))
    soft_mc = int(os.getenv("CPU_TEMP_SOFT_MC", "66000"))
    cool_mc = int(os.getenv("CPU_TEMP_COOL_MC", "64000"))
    governor = os.getenv("CPU_GOVERNOR", "schedutil").strip()
    restore_gov = os.getenv("CPU_RESTORE_GOVERNOR", "powersave").strip()
    require_no_turbo = os.getenv("CPU_REQUIRE_NO_TURBO", "false").strip().lower() in ("1", "true", "yes", "on")
    interval_sec = float(os.getenv("CPU_POLL_INTERVAL_SEC", "1.0"))

    if min_khz <= 0 or max_khz < min_khz:
        raise SystemExit("Invalid CPU_MIN_KHZ / CPU_MAX_KHZ configuration")

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: STOP.set())

    inputs = discover_hwmon_inputs(hwmon_root, allowed_names)
    pairs = discover_control_pairs(control_dir)
    cap, cool, peak, ticks = min_khz, 0, 0, 0

    try:
        while not STOP.is_set():
            temps = [int(p.read_text(encoding="utf-8").strip()) for p in inputs]
            if min(temps) <= 0:
                raise RuntimeError("Invalid sensor temperature reading")
            if require_no_turbo:
                if not no_turbo_path.is_file() or no_turbo_path.read_text(encoding="utf-8").strip() != "1":
                    raise RuntimeError("no_turbo check failed (turbo enabled or sysfs missing)")
            temp = max(temps)
            peak = max(temp, peak)
            prev_cap = cap
            cap, cool = compute_limits(
                temp, cap, cool,
                min_khz=min_khz, max_khz=max_khz,
                high_mc=high_mc, soft_mc=soft_mc, cool_mc=cool_mc,
            )
            if ticks == 0 or cap != prev_cap or apply_writes:
                for gov_p, max_p in pairs:
                    apply_value(max_p, str(cap), is_max_freq=True, apply_writes=apply_writes)
                    apply_value(gov_p, governor, apply_writes=apply_writes)
            if ticks % 60 == 0 or cap != prev_cap or args.once:
                mode = "apply" if apply_writes else "dry-run"
                print(f"[{mode}] CPU {temp / 1000:.1f} C, peak {peak / 1000:.1f} C, target {cap // 1000} MHz")
                if ticks % 60 == 0:
                    peak = 0
            if args.once:
                return 0
            ticks += 1
            STOP.wait(interval_sec)
    finally:
        if apply_writes:
            for gov_p, max_p in pairs:
                try:
                    apply_value(gov_p, restore_gov, apply_writes=True)
                    apply_value(max_p, str(max_khz), is_max_freq=True, apply_writes=True)
                except Exception:
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
