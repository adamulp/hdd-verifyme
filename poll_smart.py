#!/usr/bin/env python3
"""Poll SMART self-test progress, log timestamps/percentages, and estimate ETA."""

from __future__ import annotations

import argparse
import csv
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ENTRY_ONE_RE = re.compile(r"^\s*#\s*1\s+")
ROW_RE = re.compile(
    r"^\s*#\s*1\s+"
    r"(?P<test>.+?)\s{2,}"
    r"(?P<status>.+?)\s+"
    r"(?P<rem>\d+)%\s+"
    r"(?P<hours>\d+)\s+"
    r"(?P<lba>\S+)\s*$"
)


def refresh_sudo_auth() -> None:
    """Refresh cached sudo credentials before starting a multi-iteration loop."""
    subprocess.run(["sudo", "-v"], check=False)


def parse_selftest_entry_one(device: str) -> dict[str, str | int | None]:
    """Parse entry # 1 from smartctl -l selftest output."""
    result = subprocess.run(
        ["sudo", "-n", "smartctl", "-l", "selftest", device],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 and not result.stdout:
        err = result.stderr.strip() or f"smartctl exited with {result.returncode}"
        return {
            "pct_remaining": None,
            "lifetime_hours": "",
            "first_error_lba": "",
            "status": f"error: {err}",
        }

    for line in result.stdout.splitlines():
        if ENTRY_ONE_RE.match(line):
            match = ROW_RE.match(line)
            if match:
                return {
                    "pct_remaining": int(match.group("rem")),
                    "lifetime_hours": int(match.group("hours")),
                    "first_error_lba": match.group("lba"),
                    "status": match.group("status").strip(),
                }

            pct_match = re.search(r"(\d+)%", line)
            return {
                "pct_remaining": int(pct_match.group(1)) if pct_match else None,
                "lifetime_hours": "",
                "first_error_lba": "",
                "status": ENTRY_ONE_RE.sub("", line).strip(),
            }

    return {
        "pct_remaining": None,
        "lifetime_hours": "",
        "first_error_lba": "",
        "status": "no selftest entry found",
    }


def load_previous_reading(
    log_path: Path,
    device: str,
    memory_prev: dict[str, tuple[int, int]],
) -> tuple[int, int] | None:
    """Return latest (epoch, pct_remaining) from memory or existing CSV log."""
    if device in memory_prev:
        return memory_prev[device]

    if not log_path.exists():
        return None

    last_numeric: tuple[int, int] | None = None
    with log_path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("device") == device and row.get("pct_remaining", "").isdigit():
                last_numeric = (int(row["epoch"]), int(row["pct_remaining"]))
    return last_numeric


def append_log_row(
    log_path: Path,
    epoch: int,
    iso_ts: str,
    device: str,
    parsed: dict[str, str | int | None],
) -> None:
    """Append one poll record to the CSV log, creating headers if needed."""
    file_exists = log_path.exists() and log_path.stat().st_size > 0
    pct_remaining = parsed["pct_remaining"]
    with log_path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "epoch",
                "timestamp",
                "device",
                "pct_remaining",
                "lifetime_hours",
                "first_error_lba",
                "status",
            ],
        )
        if not file_exists:
            writer.writeheader()
        writer.writerow(
            {
                "epoch": epoch,
                "timestamp": iso_ts,
                "device": device,
                "pct_remaining": "" if pct_remaining is None else pct_remaining,
                "lifetime_hours": parsed["lifetime_hours"],
                "first_error_lba": parsed["first_error_lba"],
                "status": parsed["status"],
            }
        )


def estimate_eta_minutes(
    prev: tuple[int, int] | None,
    now_epoch: int,
    now_pct: int | None,
) -> str:
    """Estimate remaining minutes from percentage delta over elapsed time."""
    if now_pct is None:
        return "finished or not in progress"
    if now_pct == 0:
        return "0.0 min left"
    if prev is None:
        return "baseline logged; waiting on next poll"

    prev_epoch, prev_pct = prev
    dt_sec = now_epoch - prev_epoch
    dpct = prev_pct - now_pct

    if dt_sec <= 0:
        return "elapsed time is 0s"
    if dpct <= 0:
        return f"no drop yet ({now_pct}% left after {dt_sec}s)"

    rate_pct_per_sec = dpct / dt_sec
    eta_min = (now_pct / rate_pct_per_sec) / 60.0
    return f"~{eta_min:.1f} min left (-{dpct}% in {dt_sec}s)"


def run_once(
    devices: list[str],
    log_path: Path,
    memory_prev: dict[str, tuple[int, int]],
) -> None:
    """Run one poll pass across all target devices and print a formatted table."""
    now_dt = datetime.now(timezone.utc).astimezone()
    now_epoch = int(now_dt.timestamp())
    now_iso = now_dt.isoformat(timespec="seconds")

    rows_to_print: list[tuple[str, str, str, str, str, str, str]] = []

    for dev in devices:
        prev = load_previous_reading(log_path, dev, memory_prev)
        parsed = parse_selftest_entry_one(dev)
        append_log_row(log_path, now_epoch, now_iso, dev, parsed)

        pct_val = parsed["pct_remaining"]
        pct_int = pct_val if isinstance(pct_val, int) else None
        rem_str = f"{pct_int}%" if pct_int is not None else "N/A"
        hours_str = str(parsed["lifetime_hours"]) if parsed["lifetime_hours"] != "" else "-"
        lba_str = str(parsed["first_error_lba"]) if parsed["first_error_lba"] != "" else "-"
        status_str = str(parsed["status"])
        eta_str = estimate_eta_minutes(prev, now_epoch, pct_int)

        if pct_int is not None:
            memory_prev[dev] = (now_epoch, pct_int)

        rows_to_print.append(
            (now_iso, dev, rem_str, hours_str, lba_str, status_str, eta_str)
        )

    headers = (
        "Timestamp",
        "Device",
        "Remaining",
        "LifeTime_Hrs",
        "First_Err_LBA",
        "Status",
        "ETA",
    )
    all_rows = [headers, *rows_to_print]
    widths = [max(len(r[i]) for r in all_rows) for i in range(len(headers))]

    def fmt_row(r: tuple[str, ...]) -> str:
        return "  ".join(val.ljust(widths[i]) for i, val in enumerate(r))

    print(fmt_row(headers))
    print("-" * sum(widths) + "-" * (2 * (len(headers) - 1)))
    for r in rows_to_print:
        print(fmt_row(r))
    print(flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Poll SMART long-test progress.")
    parser.add_argument(
        "devices",
        nargs="*",
        default=["/dev/sdb", "/dev/sda"],
        help="Block devices to poll (default: /dev/sdb /dev/sda)",
    )
    parser.add_argument(
        "-l",
        "--log",
        type=Path,
        default=Path("/tmp/smart_poll.csv"),
        help="CSV log file path (default: /tmp/smart_poll.csv)",
    )
    parser.add_argument(
        "-i",
        "--interval",
        type=int,
        default=300,
        help="Seconds between polls in loop mode; 0 runs once (default: 300)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single poll and exit",
    )
    args = parser.parse_args()

    refresh_sudo_auth()
    memory_prev: dict[str, tuple[int, int]] = {}

    try:
        while True:
            refresh_sudo_auth()
            run_once(args.devices, args.log, memory_prev)
            if args.once or args.interval <= 0:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nPolling stopped.")
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())