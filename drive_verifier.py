from __future__ import annotations

import csv
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from PySide6.QtCore import QEvent, QObject, Qt, QThread, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)


@dataclass
class SmartAttrRow:
    attr_id_hex: str
    name: str
    current: int | None
    worst: int | None
    thresh: int | None
    raw_string: str
    raw_value: int | None


@dataclass
class PublishedSmartAttr:
    attr_id_hex: str
    name: str
    current: int | None
    worst: int | None
    thresh: int | None
    raw_hex: str
    raw_dec: int | None
    notes: str = ""


@dataclass
class PublishedSpecs:
    source_path: str = ""
    meta: dict[str, str] = field(default_factory=dict)
    smart_attrs: dict[str, PublishedSmartAttr] = field(default_factory=dict)


@dataclass(frozen=True)
class FieldToleranceRule:
    """Defines acceptable comparison delta for a metadata field or SMART attribute."""
    mode: str  # "exact", "delta", "ignore"
    min_delta: float = 0.0
    max_delta: float = 0.0
    rel_tol: float = 0.0  # optional relative tolerance (e.g., 0.02 = 2% for Host Reads/Writes)
    norm_tol: int = 0     # optional normalized Current/Worst tolerance when raw delta is within tolerance
    reason: str = ""


@dataclass
class FieldEvalResult:
    """Outcome of comparing a single metadata field or SMART attribute."""
    state: str            # "match", "within_tol", "diff", "unpub"
    detail: str = ""
    diff_cols: set[int] = field(default_factory=set)


# Default verification tolerances for inspecting a newly received drive (unmounted / bench test)
# against a seller's published CrystalDiskInfo / smartctl snapshot.
DEFAULT_META_TOLERANCES: dict[str, FieldToleranceRule] = {
    "model": FieldToleranceRule("exact", reason="Exact hardware model string required."),
    "serial_number": FieldToleranceRule("exact", reason="Exact unit serial number required."),
    "firmware": FieldToleranceRule("exact", reason="Exact firmware revision required."),
    "health_status": FieldToleranceRule("exact", reason="Semantic health status must match."),
    "interface": FieldToleranceRule("exact", reason="Bus protocol family (ATA/SATA vs NVMe) must match."),
    "rotation_rate_rpm": FieldToleranceRule("exact", reason="Spindle speed / SSD class must match."),
    "capacity_gb": FieldToleranceRule(
        "delta", min_delta=-1.0, max_delta=1.0,
        reason="Allows ±1.0 GB rounding differences between tools.",
    ),
    "power_on_count": FieldToleranceRule(
        "delta", min_delta=0, max_delta=5,
        reason="Allows +0 to +5 boot/bench power cycles since seller screenshot.",
    ),
    "power_on_hours": FieldToleranceRule(
        "delta", min_delta=0, max_delta=24,
        reason="Allows +0 to +24h for seller final wipe/packing + buyer bench testing.",
    ),
    "temperature_c": FieldToleranceRule(
        "ignore",
        reason="Ambient room & case airflow temperature varies independently of drive authenticity.",
    ),
}

DEFAULT_SMART_TOLERANCES: dict[str, FieldToleranceRule] = {
    # Strict zero-tolerance defect & media-integrity attributes (any increase = DIFF / ALERT)
    "05": FieldToleranceRule("exact", reason="Reallocated Sectors Count must not increase."),
    "0A": FieldToleranceRule("exact", reason="Spin Retry Count must not increase."),
    "B7": FieldToleranceRule("exact", reason="SATA Downshift / Runtime Bad Block must not increase."),
    "B8": FieldToleranceRule("exact", reason="End-to-End I/O EDC Error must not increase."),
    "BB": FieldToleranceRule("exact", reason="Reported Uncorrectable Errors must not increase."),
    "BC": FieldToleranceRule("exact", reason="Command Timeout count must not increase."),
    "BD": FieldToleranceRule("exact", reason="High Fly Writes must not increase."),
    "C5": FieldToleranceRule("exact", reason="Current Pending Sector Count must not increase."),
    "C6": FieldToleranceRule("exact", reason="Offline Uncorrectable Sector Count must not increase."),
    "C7": FieldToleranceRule("exact", reason="UltraDMA CRC Error Count must not increase."),

    # Power & mechanical cycle counters (match metadata tolerances)
    "04": FieldToleranceRule(
        "delta", min_delta=0, max_delta=5, norm_tol=2,
        reason="Start/Stop Count increments by +1 per spin-up during verification.",
    ),
    "09": FieldToleranceRule(
        "delta", min_delta=0, max_delta=24, norm_tol=2,
        reason="Power-On Hours increments while drive is powered on for wipe/verification.",
    ),
    "0C": FieldToleranceRule(
        "delta", min_delta=0, max_delta=5, norm_tol=2,
        reason="Power Cycle Count increments by +1 each time drive is powered on.",
    ),
    "C1": FieldToleranceRule(
        "delta", min_delta=0, max_delta=15, norm_tol=2,
        reason="Load/Unload Cycle Count increments on spin-up, spin-down, and idle head parking.",
    ),
    "F0": FieldToleranceRule(
        "delta", min_delta=0, max_delta=24, norm_tol=2,
        reason="Head Flying Hours (low 24/32 bits on Seagate) increases alongside Power-On Hours.",
    ),

    # Host I/O counters (SMART read queries & short self-test can nudge counters slightly)
    "F1": FieldToleranceRule(
        "delta", min_delta=0, max_delta=500_000, rel_tol=0.01, norm_tol=2,
        reason="Total Host Writes allows tiny variance if seller wiped/verified before shipping.",
    ),
    "F2": FieldToleranceRule(
        "delta", min_delta=0, max_delta=5_000_000, rel_tol=0.01, norm_tol=2,
        reason="Total Host Reads allows small read activity from kernel partition probe / short self-test.",
    ),

    # Vendor-packed / live environmental / continuous mechanical telemetry
    "01": FieldToleranceRule(
        "ignore",
        reason="Raw Read Error Rate is a vendor-specific rolling/packed metric (especially on Seagate).",
    ),
    "03": FieldToleranceRule(
        "delta", min_delta=-1000, max_delta=1000, norm_tol=5,
        reason="Spin-Up Time fluctuates slightly (ms) depending on PSU ramp and ambient temperature.",
    ),
    "07": FieldToleranceRule(
        "ignore",
        reason="Seek Error Rate is a vendor-specific rolling/packed metric (especially on Seagate).",
    ),
    "BE": FieldToleranceRule(
        "ignore",
        reason="Airflow Temperature packs current/min/max Celsius bytes that vary with room temperature.",
    ),
    "C2": FieldToleranceRule(
        "ignore",
        reason="Drive Temperature packs current/min/max Celsius bytes that vary with room temperature.",
    ),
    "C3": FieldToleranceRule(
        "ignore",
        reason="Hardware ECC Recovered is a continuous vendor-encoded counter on Seagate drives.",
    ),
}


def mask_vendor_packed_raw(hex_id: str, raw_dec: int | None) -> int | None:
    """Normalize vendor-specific 48-bit packed SMART raw values where applicable.

    For example, Seagate attribute F0 (Head Flying Hours) stores actual hours in the
    lower 24 bits while the upper 24 bits contain vendor telemetry/sub-counters.
    """
    if raw_dec is None:
        return None
    if hex_id.upper() == "F0" and raw_dec > 0xFFFFFFFF:
        return raw_dec & 0xFFFFFF
    return raw_dec


def extract_csv_path_from_mimedata(mime_data: Any) -> str | None:
    """Robustly extract a local .csv file path from Qt QMimeData across X11, Wayland, and desktop file managers."""
    if mime_data is None:
        return None

    # 1. Standard Qt URLs
    if hasattr(mime_data, "hasUrls") and mime_data.hasUrls():
        for url in mime_data.urls():
            local = url.toLocalFile() if hasattr(url, "toLocalFile") else ""
            if local and local.lower().endswith(".csv"):
                return local
            raw_url = url.toString() if hasattr(url, "toString") else str(url)
            if raw_url.startswith("file://"):
                parsed_path = unquote(urlparse(raw_url).path)
                if parsed_path.lower().endswith(".csv"):
                    return parsed_path

    # 2. Fallback for Linux file managers (Nautilus/Dolphin/Thunar/Nemo) sending text/uri-list or text/plain
    for fmt in ("text/uri-list", "x-special/gnome-copied-files", "text/plain"):
        if hasattr(mime_data, "hasFormat") and mime_data.hasFormat(fmt):
            raw_bytes = bytes(mime_data.data(fmt))
            text = raw_bytes.decode("utf-8", errors="ignore")
            for line in text.splitlines():
                candidate = line.strip()
                if not candidate or candidate.startswith("#") or candidate in ("copy", "cut"):
                    continue
                if candidate.startswith("file://"):
                    candidate = unquote(urlparse(candidate).path)
                if candidate.lower().endswith(".csv"):
                    return candidate

    if hasattr(mime_data, "hasText") and mime_data.hasText():
        for line in mime_data.text().splitlines():
            candidate = line.strip()
            if candidate.startswith("file://"):
                candidate = unquote(urlparse(candidate).path)
            if candidate.lower().endswith(".csv"):
                return candidate

    return None


def parse_optional_int(val: str | None) -> int | None:
    if val is None:
        return None
    cleaned = val.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        try:
            return int(cleaned, 16)
        except ValueError:
            return None


def parse_raw_decimal(raw_str: str, raw_val: int | None) -> int | None:
    if isinstance(raw_val, int):
        return raw_val
    cleaned = raw_str.strip()
    if not cleaned:
        return None
    first_token = cleaned.split()[0]
    try:
        return int(first_token)
    except ValueError:
        try:
            return int(first_token, 16)
        except ValueError:
            return None


def load_published_csv(csv_path: str) -> PublishedSpecs:
    """Parse seller_published_specs.csv into normalized metadata and SMART attribute maps."""
    specs = PublishedSpecs(source_path=csv_path)
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError("CSV file is empty or missing a header row.")
        required = {"record_type", "key_or_id", "name"}
        missing = required - {h.strip() for h in reader.fieldnames if h}
        if missing:
            raise ValueError(
                f"CSV is missing required column(s): {', '.join(sorted(missing))}"
            )

        for row in reader:
            rtype = (row.get("record_type") or "").strip().lower()
            key_or_id = (row.get("key_or_id") or "").strip()
            name = (row.get("name") or "").strip()
            notes = (row.get("notes") or "").strip()

            if rtype == "meta" and key_or_id:
                specs.meta[key_or_id.lower()] = name
            elif rtype == "smart" and key_or_id:
                hex_id = key_or_id.upper().zfill(2)
                raw_hex = (row.get("raw_hex") or "").strip().upper()
                raw_dec = parse_optional_int(row.get("raw_dec"))
                if raw_dec is None and raw_hex:
                    raw_dec = parse_optional_int(raw_hex)
                specs.smart_attrs[hex_id] = PublishedSmartAttr(
                    attr_id_hex=hex_id,
                    name=name,
                    current=parse_optional_int(row.get("current")),
                    worst=parse_optional_int(row.get("worst")),
                    thresh=parse_optional_int(row.get("thresh")),
                    raw_hex=raw_hex,
                    raw_dec=raw_dec,
                    notes=notes,
                )
    return specs


def normalize_numeric_str(value: str) -> float | None:
    cleaned = value.strip()
    # Handle thousands-grouped integers like "1,196" or "16,093 hours"
    if re.search(r"\d{1,3}(?:,\d{3})+(?!\d)", cleaned):
        cleaned = cleaned.replace(",", "")
    else:
        cleaned = cleaned.replace(",", ".")
    match = re.search(r"-?\d+(?:\.\d+)?", cleaned)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _format_signed_delta(delta: int | float) -> str:
    if isinstance(delta, float) and not delta.is_integer():
        return f"{delta:+.1f}"
    return f"{int(round(delta)):+d}"


def evaluate_meta_field(
    key: str,
    actual: str,
    published: str,
    use_tolerances: bool = True,
    rules: dict[str, FieldToleranceRule] | None = None,
) -> FieldEvalResult:
    """Evaluate a metadata field with optional smart tolerance deltas."""
    act = actual.strip()
    pub = published.strip()
    if not act or not pub:
        return FieldEvalResult(state="diff", detail="Missing value")

    rule_map = rules if rules is not None else DEFAULT_META_TOLERANCES
    rule = rule_map.get(key) if use_tolerances else None

    if key in {"model", "serial_number", "firmware"}:
        if act.lower() == pub.lower():
            return FieldEvalResult(state="match")
        return FieldEvalResult(state="diff", detail=f"CSV: {pub}")

    if key == "health_status":
        good_tokens = {"good", "bueno", "passed", "ok", "healthy"}
        bad_tokens = {"bad", "malo", "failed", "failing"}
        caution_tokens = {"caution", "riesgo", "warning"}
        a_low, p_low = act.lower(), pub.lower()
        for group in (good_tokens, bad_tokens, caution_tokens):
            if a_low in group and p_low in group:
                return FieldEvalResult(state="match")
        if a_low == p_low:
            return FieldEvalResult(state="match")
        return FieldEvalResult(state="diff", detail=f"CSV: {pub}")

    if key == "interface":
        a_low, p_low = act.lower(), pub.lower()
        if ("ata" in a_low or "sata" in a_low) and ("ata" in p_low or "sata" in p_low):
            return FieldEvalResult(state="match")
        if "nvme" in a_low and "nvme" in p_low:
            return FieldEvalResult(state="match")
        if a_low == p_low:
            return FieldEvalResult(state="match")
        return FieldEvalResult(state="diff", detail=f"CSV: {pub}")

    a_num = normalize_numeric_str(act)
    p_num = normalize_numeric_str(pub)

    if a_num is not None and p_num is not None:
        if key == "capacity_gb":
            delta = a_num - p_num
            if abs(delta) < 1e-6:
                return FieldEvalResult(state="match")
            max_d = rule.max_delta if (rule and rule.mode == "delta") else 1.0
            min_d = rule.min_delta if (rule and rule.mode == "delta") else -1.0
            if min_d <= delta <= max_d:
                return FieldEvalResult(
                    state="within_tol",
                    detail=f"CSV: {pub}, Δ {_format_signed_delta(delta)} GB",
                )
            return FieldEvalResult(state="diff", detail=f"CSV: {pub}")

        delta_int = int(round(a_num)) - int(round(p_num))
        if delta_int == 0:
            return FieldEvalResult(state="match")

        if rule is not None:
            if rule.mode == "ignore":
                return FieldEvalResult(
                    state="within_tol",
                    detail=f"CSV: {pub}, Δ {_format_signed_delta(delta_int)} (env/ignored)",
                )
            if rule.mode == "delta" and rule.min_delta <= delta_int <= rule.max_delta:
                return FieldEvalResult(
                    state="within_tol",
                    detail=f"CSV: {pub}, Δ {_format_signed_delta(delta_int)}",
                )

        return FieldEvalResult(state="diff", detail=f"CSV: {pub}")

    if act.lower() == pub.lower():
        return FieldEvalResult(state="match")
    return FieldEvalResult(state="diff", detail=f"CSV: {pub}")


def compare_meta_value(
    key: str,
    actual: str,
    published: str,
    use_tolerances: bool = True,
) -> bool:
    """Backward-compatible boolean helper returning True for exact match or accepted tolerance."""
    res = evaluate_meta_field(key, actual, published, use_tolerances=use_tolerances)
    return res.state in {"match", "within_tol"}


def evaluate_smart_attribute(
    item: SmartAttrRow,
    pub_attr: PublishedSmartAttr,
    live_raw_dec: int | None,
    use_tolerances: bool = True,
    rules: dict[str, FieldToleranceRule] | None = None,
) -> FieldEvalResult:
    """Compare a live SMART attribute against its published CSV row using field-specific tolerances."""
    hex_id = item.attr_id_hex.upper()
    rule_map = rules if rules is not None else DEFAULT_SMART_TOLERANCES
    rule = rule_map.get(hex_id) if use_tolerances else None

    if rule is not None and rule.mode == "ignore":
        # Threshold must still match if both exist
        if (
            pub_attr.thresh is not None
            and item.thresh is not None
            and pub_attr.thresh != item.thresh
        ):
            return FieldEvalResult(
                state="diff",
                detail=f"DIFF: Thresh {item.thresh} vs {pub_attr.thresh}",
                diff_cols={5},
            )
        notes_parts: list[str] = []
        if pub_attr.raw_dec is not None and live_raw_dec is not None and pub_attr.raw_dec != live_raw_dec:
            notes_parts.append("vendor/env raw ignored")
        elif pub_attr.current is not None and item.current is not None and pub_attr.current != item.current:
            notes_parts.append("vendor/env cur ignored")
        detail = (
            f"WITHIN TOLERANCE ({', '.join(notes_parts)})"
            if notes_parts
            else "MATCH"
        )
        return FieldEvalResult(
            state="within_tol" if notes_parts else "match",
            detail=detail,
        )

    diffs: list[str] = []
    tol_notes: list[str] = []
    diff_cols: set[int] = set()

    # 1. Threshold check (always strict)
    if pub_attr.thresh is not None and item.thresh is not None and pub_attr.thresh != item.thresh:
        diffs.append(f"Thresh {item.thresh} vs {pub_attr.thresh}")
        diff_cols.add(5)

    # 2. Raw value check (with optional bitmasking & delta tolerance)
    raw_within_tol = False
    if pub_attr.raw_dec is not None and live_raw_dec is not None:
        eff_live = mask_vendor_packed_raw(hex_id, live_raw_dec) if use_tolerances else live_raw_dec
        eff_pub = mask_vendor_packed_raw(hex_id, pub_attr.raw_dec) if use_tolerances else pub_attr.raw_dec
        if eff_live is not None and eff_pub is not None and eff_live != eff_pub:
            raw_delta = eff_live - eff_pub
            accepted = False
            if rule is not None and rule.mode == "delta":
                eff_max = max(rule.max_delta, abs(eff_pub) * rule.rel_tol)
                if rule.min_delta <= raw_delta <= eff_max:
                    accepted = True
                    raw_within_tol = True
                    tol_notes.append(f"Raw Δ {_format_signed_delta(raw_delta)}")
            if not accepted:
                diffs.append(f"Raw {eff_live} vs {eff_pub}")
                diff_cols.update({6, 7})

    # 3. Normalized Current & Worst checks
    norm_tol = rule.norm_tol if (rule is not None and rule.mode == "delta") else 0

    if pub_attr.current is not None and item.current is not None and pub_attr.current != item.current:
        cur_delta = item.current - pub_attr.current
        if norm_tol > 0 and abs(cur_delta) <= norm_tol and (raw_within_tol or not diffs):
            tol_notes.append(f"Cur Δ {_format_signed_delta(cur_delta)}")
        else:
            diffs.append(f"Cur {item.current} vs {pub_attr.current}")
            diff_cols.add(3)

    if pub_attr.worst is not None and item.worst is not None and pub_attr.worst != item.worst:
        worst_delta = item.worst - pub_attr.worst
        if norm_tol > 0 and abs(worst_delta) <= norm_tol and (raw_within_tol or not diffs):
            tol_notes.append(f"Worst Δ {_format_signed_delta(worst_delta)}")
        else:
            diffs.append(f"Worst {item.worst} vs {pub_attr.worst}")
            diff_cols.add(4)

    if diffs:
        return FieldEvalResult(
            state="diff",
            detail="DIFF: " + ", ".join(diffs),
            diff_cols=diff_cols,
        )
    if tol_notes:
        return FieldEvalResult(
            state="within_tol",
            detail="WITHIN TOLERANCE: " + ", ".join(tol_notes),
        )
    return FieldEvalResult(state="match", detail="MATCH")


class PrivilegeManager:
    """Handles privileged execution via pkexec or a Qt password dialog + sudo -S."""

    def __init__(self, parent: QWidget | None = None) -> None:
        self.parent = parent
        self._cached_password: str | None = None

    @staticmethod
    def is_root() -> bool:
        return hasattr(os, "geteuid") and os.geteuid() == 0

    @property
    def cached_password(self) -> str | None:
        return self._cached_password

    def prompt_password(self, reason: str) -> str | None:
        if self._cached_password is not None:
            return self._cached_password
        pwd, ok = QInputDialog.getText(
            self.parent,
            "Authentication Required",
            f"{reason}\n\nEnter your sudo password:",
            QLineEdit.EchoMode.Password,
        )
        if not ok or not pwd:
            return None
        self._cached_password = pwd
        return pwd

    def invalidate_password(self) -> None:
        self._cached_password = None


class SmartWorker(QThread):
    finished_scan = Signal(dict)
    error_occurred = Signal(str)
    auth_needed = Signal(str, str)

    def __init__(
        self,
        device_path: str,
        priv_manager: PrivilegeManager,
        password: str | None = None,
    ) -> None:
        super().__init__()
        self.device_path = device_path
        self.priv_manager = priv_manager
        self.password = password

    @staticmethod
    def _has_drive_data(data: dict[str, Any]) -> bool:
        return bool(
            data.get("model_name")
            or data.get("serial_number")
            or data.get("ata_smart_attributes", {}).get("table")
            or data.get("nvme_smart_health_information_log")
        )

    @staticmethod
    def _extract_smartctl_messages(data: dict[str, Any]) -> str:
        msgs = data.get("smartctl", {}).get("messages", [])
        if isinstance(msgs, list):
            parts = [str(m.get("string", "")).strip() for m in msgs if m.get("string")]
            return " | ".join(parts)
        return ""

    def _run_smartctl(
        self, cmd: list[str], stdin_input: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            input=stdin_input,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )

    def _parse_json_stdout(self, stdout: str) -> dict[str, Any]:
        if not stdout.strip():
            return {}
        try:
            loaded = json.loads(stdout)
            return loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            return {}

    def run(self) -> None:
        base_args = ["smartctl", "--json", "-a", self.device_path]
        stdin_data = f"{self.password}\n" if self.password is not None else None

        try:
            if self.password is not None:
                cmd = ["sudo", "-S", "-p", "", *base_args]
                proc = self._run_smartctl(cmd, stdin_input=stdin_data)
            else:
                proc = self._run_smartctl(base_args)
        except FileNotFoundError:
            self.error_occurred.emit(
                "`smartctl` or `sudo` was not found. Please install `smartmontools`."
            )
            return
        except subprocess.TimeoutExpired:
            self.error_occurred.emit(f"Timed out querying {self.device_path}.")
            return
        except OSError as exc:
            self.error_occurred.emit(f"Failed to run smartctl: {exc}")
            return

        parsed = self._parse_json_stdout(proc.stdout)
        if self._has_drive_data(parsed):
            self.finished_scan.emit(parsed)
            return

        if not self.priv_manager.is_root() and self.password is None:
            if shutil.which("pkexec"):
                try:
                    pk_proc = self._run_smartctl(["pkexec", *base_args])
                    pk_parsed = self._parse_json_stdout(pk_proc.stdout)
                    if self._has_drive_data(pk_parsed):
                        self.finished_scan.emit(pk_parsed)
                        return
                except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                    pass

            smartctl_msg = self._extract_smartctl_messages(parsed)
            reason = (
                smartctl_msg
                or proc.stderr.strip()
                or "Administrator privileges are required to read SMART data."
            )
            self.auth_needed.emit(self.device_path, reason)
            return

        smartctl_msg = self._extract_smartctl_messages(parsed)
        if self.password is not None:
            self.priv_manager.invalidate_password()
            detail = (
                smartctl_msg
                or proc.stderr.strip()
                or "sudo authentication failed or requires a TTY."
            )
            self.error_occurred.emit(f"Could not read SMART data with sudo: {detail}")
            return

        detail = (
            smartctl_msg
            or proc.stderr.strip()
            or f"No drive SMART data returned for {self.device_path}."
        )
        self.error_occurred.emit(detail)


def detect_linux_block_devices() -> list[str]:
    """Return candidate /dev/sd* or /dev/nvme*n* block devices using lsblk if available."""
    try:
        proc = subprocess.run(
            ["lsblk", "-dn", "-o", "PATH,TYPE"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            devices: list[str] = []
            for line in proc.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[1] == "disk":
                    devices.append(parts[0])
            if devices:
                return devices
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    return ["/dev/sda", "/dev/sdb", "/dev/sdc", "/dev/nvme0n1"]


class GlobalCsvDropFilter(QObject):
    """Application-level event filter so dropping a CSV onto any child widget works reliably."""

    csv_dropped = Signal(str)
    drag_state_changed = Signal(bool)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        etype = event.type()
        if etype in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
            if hasattr(event, "mimeData"):
                path = extract_csv_path_from_mimedata(event.mimeData())
                if path:
                    event.acceptProposedAction()
                    self.drag_state_changed.emit(True)
                    return True
        elif etype == QEvent.Type.DragLeave:
            self.drag_state_changed.emit(False)
        elif etype == QEvent.Type.Drop:
            self.drag_state_changed.emit(False)
            if hasattr(event, "mimeData"):
                path = extract_csv_path_from_mimedata(event.mimeData())
                if path:
                    event.acceptProposedAction()
                    self.csv_dropped.emit(path)
                    return True
        return super().eventFilter(watched, event)


class CsvDropBanner(QFrame):
    """Drag-and-drop target banner with clear visual state transitions when a CSV is loaded."""

    file_dropped = Signal(str)

    STYLE_EMPTY = (
        "QFrame#CsvDropBanner { border: 2px dashed #607d8b; border-radius: 6px; "
        "background-color: palette(alternate-base); padding: 6px; }"
    )
    STYLE_DRAG_HOVER = (
        "QFrame#CsvDropBanner { border: 2px solid #0288d1; border-radius: 6px; "
        "background-color: #e1f5fe; padding: 6px; }"
    )
    STYLE_LOADED = (
        "QFrame#CsvDropBanner { border: 1px solid #2e7d32; border-radius: 6px; "
        "background-color: palette(window); padding: 6px; }"
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("CsvDropBanner")
        self.setAcceptDrops(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet(self.STYLE_EMPTY)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(8)

        self.status_pill = QLabel("NO CSV")
        self.status_pill.setStyleSheet(
            "background-color: #546e7a; color: #ffffff; font-weight: bold; "
            "border-radius: 4px; padding: 4px 10px;"
        )
        layout.addWidget(self.status_pill)

        self.file_badge = QLabel("")
        self.file_badge.setVisible(False)
        self.file_badge.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.file_badge.setStyleSheet(
            "background-color: #1b5e20; color: #ffffff; font-weight: bold; "
            "border-radius: 4px; padding: 4px 10px;"
        )
        layout.addWidget(self.file_badge)

        self.label = QLabel(
            "Drag & drop published specs CSV anywhere on this window (e.g. seller_published_specs.csv) or click Browse..."
        )
        self.label.setWordWrap(True)
        layout.addWidget(self.label, stretch=1)

        self.browse_btn = QPushButton("Browse CSV...")
        layout.addWidget(self.browse_btn)

        self.clear_btn = QPushButton("Clear CSV")
        self.clear_btn.setEnabled(False)
        layout.addWidget(self.clear_btn)

        self._is_loaded = False

    def set_drag_hover(self, hovering: bool) -> None:
        if hovering:
            self.setStyleSheet(self.STYLE_DRAG_HOVER)
        else:
            self.setStyleSheet(self.STYLE_LOADED if self._is_loaded else self.STYLE_EMPTY)

    def set_loaded_state(self, filename: str, meta_count: int, attr_count: int) -> None:
        self._is_loaded = True
        self.setStyleSheet(self.STYLE_LOADED)
        self.status_pill.setText("CSV LOADED")
        self.status_pill.setStyleSheet(
            "background-color: #0d47a1; color: #ffffff; font-weight: bold; "
            "border-radius: 4px; padding: 4px 10px;"
        )
        self.file_badge.setText(filename)
        self.file_badge.setVisible(True)
        self.label.setText(
            f"Loaded {meta_count} metadata fields and {attr_count} SMART attributes for comparison."
        )
        self.clear_btn.setEnabled(True)

    def set_empty_state(self) -> None:
        self._is_loaded = False
        self.setStyleSheet(self.STYLE_EMPTY)
        self.status_pill.setText("NO CSV")
        self.status_pill.setStyleSheet(
            "background-color: #546e7a; color: #ffffff; font-weight: bold; "
            "border-radius: 4px; padding: 4px 10px;"
        )
        self.file_badge.setText("")
        self.file_badge.setVisible(False)
        self.label.setText(
            "Drag & drop published specs CSV anywhere on this window (e.g. seller_published_specs.csv) or click Browse..."
        )
        self.clear_btn.setEnabled(False)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        path = extract_csv_path_from_mimedata(event.mimeData())
        if path:
            event.acceptProposedAction()
            self.set_drag_hover(True)
            return
        event.ignore()

    def dragLeaveEvent(self, event: Any) -> None:
        self.set_drag_hover(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self.set_drag_hover(False)
        path = extract_csv_path_from_mimedata(event.mimeData())
        if path:
            event.acceptProposedAction()
            self.file_dropped.emit(path)
            return
        event.ignore()


class CrystalDiskCloneWindow(QMainWindow):
    # Color palette for granular comparison states
    COLOR_MATCH_BG = QColor("#e8f5e9")       # Soft green: exact match with published CSV
    COLOR_MATCH_FG = QColor("#1b5e20")
    COLOR_TOL_BG = QColor("#e0f7fa")         # Soft cyan/teal: within reasonable verification tolerance
    COLOR_TOL_FG = QColor("#006064")
    COLOR_DIFF_BG = QColor("#fff3e0")        # Warm amber/orange: differs beyond tolerance from published CSV
    COLOR_DIFF_FG = QColor("#e65100")
    COLOR_UNPUB_BG = QColor("#ede7f6")       # Soft lavender/indigo: not present in published CSV
    COLOR_UNPUB_FG = QColor("#4527a0")
    COLOR_CRIT_BG = QColor("#ffebee")        # Soft red: SMART threshold breach / critical warning
    COLOR_CRIT_FG = QColor("#b71c1c")

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Linux SMART Drive Checker & Spec Comparator")
        self.resize(1240, 840)
        self.setAcceptDrops(True)
        self.worker: SmartWorker | None = None
        self.latest_data: dict[str, Any] = {}
        self.published_specs: PublishedSpecs | None = None
        self.priv_manager = PrivilegeManager(self)

        self._build_ui()
        self._populate_devices()

    def _build_ui(self) -> None:
        root = QWidget()
        root.setAcceptDrops(True)
        self.setCentralWidget(root)
        main_layout = QVBoxLayout(root)
        main_layout.setSpacing(10)

        # Top device, scan, and export controls
        top_bar = QHBoxLayout()
        top_bar.addWidget(QLabel("Target Device:"))

        self.device_combo = QComboBox()
        self.device_combo.setEditable(True)
        self.device_combo.setMinimumWidth(180)
        top_bar.addWidget(self.device_combo)

        self.refresh_btn = QPushButton("Refresh Devices")
        self.refresh_btn.clicked.connect(self._populate_devices)
        top_bar.addWidget(self.refresh_btn)

        self.scan_btn = QPushButton("Read SMART Data")
        self.scan_btn.clicked.connect(
            lambda: self.start_scan(password=self.priv_manager.cached_password)
        )
        top_bar.addWidget(self.scan_btn)

        self.short_test_btn = QPushButton("Run Short Self-Test")
        self.short_test_btn.clicked.connect(self.start_short_selftest)
        top_bar.addWidget(self.short_test_btn)

        top_bar.addStretch()

        self.tolerance_chk = QCheckBox("Allow Verification Tolerances")
        self.tolerance_chk.setChecked(True)
        self.tolerance_chk.setToolTip(
            "Allow small expected verification deltas: Power-On Count (+0..+5), "
            "Power-On Hours (+0..+24h), Load Cycles (+0..+15), Host I/O (<=1%), "
            "and ignore room temperature & vendor-packed telemetry (01, 07, BE, C2, C3)."
        )
        self.tolerance_chk.toggled.connect(lambda _: self._refresh_rendered_view())
        top_bar.addWidget(self.tolerance_chk)

        self.export_csv_btn = QPushButton("Export Comparison CSV...")
        self.export_csv_btn.clicked.connect(self.export_comparison_csv)
        top_bar.addWidget(self.export_csv_btn)

        main_layout.addLayout(top_bar)

        # Drag-and-drop CSV bar + color legend
        self.drop_banner = CsvDropBanner()
        self.drop_banner.file_dropped.connect(self.load_csv_file)
        self.drop_banner.browse_btn.clicked.connect(self._browse_csv)
        self.drop_banner.clear_btn.clicked.connect(self.clear_csv_specs)
        main_layout.addWidget(self.drop_banner)

        legend_bar = QHBoxLayout()
        legend_bar.addWidget(QLabel("<b>Granular Comparison Legend:</b>"))
        legend_bar.addWidget(
            self._make_legend_chip("Exact Match", self.COLOR_MATCH_BG, self.COLOR_MATCH_FG)
        )
        legend_bar.addWidget(
            self._make_legend_chip("Within Tolerance", self.COLOR_TOL_BG, self.COLOR_TOL_FG)
        )
        legend_bar.addWidget(
            self._make_legend_chip("Differs from Published", self.COLOR_DIFF_BG, self.COLOR_DIFF_FG)
        )
        legend_bar.addWidget(
            self._make_legend_chip("Not Published in CSV", self.COLOR_UNPUB_BG, self.COLOR_UNPUB_FG)
        )
        legend_bar.addWidget(
            self._make_legend_chip("SMART Critical / Alert", self.COLOR_CRIT_BG, self.COLOR_CRIT_FG)
        )
        legend_bar.addStretch()
        main_layout.addLayout(legend_bar)

        # Summary header (Health badge, Temp, Drive Info)
        summary_layout = QHBoxLayout()
        summary_layout.setSpacing(10)

        status_frame = QFrame()
        status_frame.setFrameShape(QFrame.Shape.StyledPanel)
        status_layout = QVBoxLayout(status_frame)

        status_layout.addWidget(QLabel("Health Status"))
        self.health_badge = QLabel("UNKNOWN")
        self.health_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge_font = QFont()
        badge_font.setPointSize(16)
        badge_font.setBold(True)
        self.health_badge.setFont(badge_font)
        self.health_badge.setMinimumSize(140, 44)
        self._set_health_style("UNKNOWN")
        status_layout.addWidget(self.health_badge)

        status_layout.addWidget(QLabel("Temperature"))
        self.temp_label = QLabel("-- °C")
        temp_font = QFont()
        temp_font.setPointSize(15)
        temp_font.setBold(True)
        self.temp_label.setFont(temp_font)
        self.temp_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        status_layout.addWidget(self.temp_label)

        summary_layout.addWidget(status_frame)

        # Drive metadata panel with granular styling per field
        info_group = QGroupBox("Drive Identity & Counters (Live vs. Published CSV)")
        info_grid = QGridLayout(info_group)

        self.info_fields: dict[str, QLabel] = {}
        self.meta_key_to_label: dict[str, str] = {
            "model": "Model",
            "serial_number": "Serial Number",
            "firmware": "Firmware",
            "capacity_gb": "Capacity",
            "interface": "Interface / Protocol",
            "rotation_rate_rpm": "Rotation Rate",
            "power_on_count": "Power-On Count",
            "power_on_hours": "Power-On Hours",
        }
        labels = [
            ("Model", 0, 0),
            ("Serial Number", 1, 0),
            ("Firmware", 2, 0),
            ("Capacity", 3, 0),
            ("Interface / Protocol", 0, 2),
            ("Rotation Rate", 1, 2),
            ("Power-On Count", 2, 2),
            ("Power-On Hours", 3, 2),
        ]
        for text, row, col in labels:
            info_grid.addWidget(QLabel(f"{text}:"), row, col)
            val_lbl = QLabel("--")
            val_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            val_lbl.setStyleSheet("padding: 3px 6px; border-radius: 4px;")
            info_grid.addWidget(val_lbl, row, col + 1)
            self.info_fields[text] = val_lbl

        summary_layout.addWidget(info_group, stretch=1)
        main_layout.addLayout(summary_layout)

        # Comparison summary banner
        self.compare_summary_label = QLabel(
            "Load a published CSV and scan a drive to see granular field-by-field differences."
        )
        self.compare_summary_label.setWordWrap(True)
        self.compare_summary_label.setStyleSheet(
            "background-color: palette(alternate-base); border: 1px solid palette(mid); "
            "border-radius: 4px; padding: 6px;"
        )
        main_layout.addWidget(self.compare_summary_label)

        # SMART Attributes Table (all columns user-resizable)
        attr_group = QGroupBox("SMART Attributes (Granular Cross-Tool Comparison by Hex ID)")
        attr_layout = QVBoxLayout(attr_group)

        self.attr_table = QTableWidget(0, 9)
        self.attr_table.setAcceptDrops(True)
        self.attr_table.viewport().setAcceptDrops(True)
        self.attr_table.setHorizontalHeaderLabels(
            [
                "ID",
                "Attribute Name (smartctl)",
                "Published Name (CSV)",
                "Current",
                "Worst",
                "Thresh",
                "Raw Value (Live)",
                "Published Raw (CSV)",
                "Comparison Status",
            ]
        )
        self.attr_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.attr_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.attr_table.setAlternatingRowColors(False)

        header = self.attr_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        initial_widths = [52, 210, 210, 72, 72, 72, 145, 165, 250]
        for col, width in enumerate(initial_widths):
            self.attr_table.setColumnWidth(col, width)

        attr_layout.addWidget(self.attr_table)
        main_layout.addWidget(attr_group, stretch=1)

        self.statusBar().showMessage("Ready — drag & drop a CSV file anywhere onto the window")

    @staticmethod
    def _make_legend_chip(text: str, bg: QColor, fg: QColor) -> QLabel:
        chip = QLabel(text)
        chip.setStyleSheet(
            f"background-color: {bg.name()}; color: {fg.name()}; "
            f"border: 1px solid {fg.name()}; border-radius: 4px; padding: 2px 8px; font-weight: bold;"
        )
        return chip

    @property
    def tolerances_enabled(self) -> bool:
        return self.tolerance_chk.isChecked()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        path = extract_csv_path_from_mimedata(event.mimeData())
        if path:
            event.acceptProposedAction()
            self.drop_banner.set_drag_hover(True)
            return
        event.ignore()

    def dragLeaveEvent(self, event: Any) -> None:
        self.drop_banner.set_drag_hover(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self.drop_banner.set_drag_hover(False)
        path = extract_csv_path_from_mimedata(event.mimeData())
        if path:
            event.acceptProposedAction()
            self.load_csv_file(path)
            return
        event.ignore()

    def _browse_csv(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Select Published Drive Specs CSV",
            "",
            "CSV Files (*.csv);;All Files (*)",
        )
        if path:
            self.load_csv_file(path)

    def load_csv_file(self, csv_path: str) -> None:
        try:
            specs = load_published_csv(csv_path)
        except (OSError, ValueError, csv.Error) as exc:
            QMessageBox.critical(self, "CSV Load Error", f"Failed to parse CSV:\n{exc}")
            return

        self.published_specs = specs
        filename = Path(csv_path).name
        self.drop_banner.set_loaded_state(
            filename=filename,
            meta_count=len(specs.meta),
            attr_count=len(specs.smart_attrs),
        )
        self.setWindowTitle(f"Linux SMART Drive Checker & Spec Comparator — [{filename}]")
        self.statusBar().showMessage(f"Loaded published specs: {filename}")
        self._refresh_rendered_view()

    def clear_csv_specs(self) -> None:
        self.published_specs = None
        self.drop_banner.set_empty_state()
        self.setWindowTitle("Linux SMART Drive Checker & Spec Comparator")
        self.compare_summary_label.setText(
            "Published CSV cleared. Drag & drop a CSV file to compare."
        )
        self.statusBar().showMessage("Published CSV cleared")
        self._refresh_rendered_view()

    def _populate_devices(self) -> None:
        current = self.device_combo.currentText().strip()
        devices = detect_linux_block_devices()
        self.device_combo.clear()
        self.device_combo.addItems(devices)
        if current and current not in devices:
            self.device_combo.setEditText(current)

    def _set_health_style(self, state: str) -> None:
        styles = {
            "GOOD": ("#1565c0", "#ffffff"),
            "CAUTION": ("#f9a825", "#111111"),
            "BAD": ("#c62828", "#ffffff"),
            "UNKNOWN": ("#546e7a", "#ffffff"),
        }
        bg, fg = styles.get(state, styles["UNKNOWN"])
        self.health_badge.setText(state)
        self.health_badge.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 6px; padding: 6px;"
        )

    def start_scan(self, password: str | None = None) -> None:
        dev = self.device_combo.currentText().strip()
        if not dev:
            QMessageBox.warning(self, "Missing Device", "Please enter or select a device path.")
            return
        if self.worker is not None and self.worker.isRunning():
            return

        self.scan_btn.setEnabled(False)
        self.statusBar().showMessage(f"Scanning {dev}...")
        self.worker = SmartWorker(dev, self.priv_manager, password=password)
        self.worker.finished_scan.connect(self._on_scan_finished)
        self.worker.error_occurred.connect(self._on_scan_error)
        self.worker.auth_needed.connect(self._on_auth_needed)
        self.worker.finished.connect(lambda: self.scan_btn.setEnabled(True))
        self.worker.start()

    def _on_auth_needed(self, dev: str, reason: str) -> None:
        self.scan_btn.setEnabled(True)
        pwd = self.priv_manager.prompt_password(f"Device: {dev}\n{reason}")
        if pwd is None:
            self.statusBar().showMessage("Authentication cancelled")
            return
        self.start_scan(password=pwd)

    def start_short_selftest(self) -> None:
        dev = self.device_combo.currentText().strip()
        if not dev:
            return
        base_args = ["smartctl", "-t", "short", dev]
        try:
            proc = subprocess.run(base_args, capture_output=True, text=True, timeout=10, check=False)
            combined = (proc.stderr + "\n" + proc.stdout).lower()
            if proc.returncode != 0 and (
                "permission denied" in combined
                or "operation not permitted" in combined
                or "requires root" in combined
            ):
                elevated_done = False
                if shutil.which("pkexec"):
                    pk_proc = subprocess.run(
                        ["pkexec", *base_args],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    if pk_proc.returncode not in (126, 127):
                        proc = pk_proc
                        elevated_done = True

                if not elevated_done:
                    pwd = self.priv_manager.prompt_password(
                        f"Starting a self-test on {dev} requires administrator privileges."
                    )
                    if pwd is None:
                        return
                    proc = subprocess.run(
                        ["sudo", "-S", "-p", "", *base_args],
                        input=f"{pwd}\n",
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                    if proc.returncode != 0 and "incorrect password" in (proc.stderr or "").lower():
                        self.priv_manager.invalidate_password()

            output = (proc.stdout or proc.stderr).strip()
            QMessageBox.information(
                self,
                "Short Self-Test",
                output or f"Sent short self-test command to {dev}.",
            )
            self.statusBar().showMessage(
                f"Short self-test started on {dev}. Re-scan in ~1-2 minutes."
            )
        except OSError as exc:
            QMessageBox.critical(self, "Error", f"Could not start self-test: {exc}")

    def _on_scan_error(self, message: str) -> None:
        self.statusBar().showMessage("Scan failed")
        self._set_health_style("UNKNOWN")
        QMessageBox.critical(self, "SMART Scan Error", message)

    def _on_scan_finished(self, data: dict[str, Any]) -> None:
        self.latest_data = data
        self._refresh_rendered_view()
        model = str(data.get("model_name", "--"))
        serial = str(data.get("serial_number", "--"))
        self.statusBar().showMessage(f"Loaded SMART data for {model} ({serial})")

    def _extract_live_meta(self, data: dict[str, Any]) -> dict[str, str]:
        if not data:
            return {}
        model = str(data.get("model_name", "--"))
        serial = str(data.get("serial_number", "--"))
        firmware = str(data.get("firmware_version", "--"))

        user_cap = data.get("user_capacity", {})
        cap_bytes = user_cap.get("bytes")
        if isinstance(cap_bytes, (int, float)) and cap_bytes > 0:
            cap_gb = cap_bytes / 1_000_000_000
            cap_str = f"{cap_gb:.1f} GB ({int(cap_bytes):,} B)"
        else:
            cap_str = "--"

        iface = str(data.get("device", {}).get("protocol", "--"))
        rpm = data.get("rotation_rate")
        rpm_str = f"{rpm} RPM" if isinstance(rpm, int) and rpm > 0 else "Solid State / N/A"

        power_on_time = data.get("power_on_time", {})
        poh = power_on_time.get("hours")
        poh_str = f"{poh:,} hours" if isinstance(poh, int) else "--"

        power_cycle = data.get("power_cycle_count")
        poc_str = f"{power_cycle:,}" if isinstance(power_cycle, int) else "--"

        temp_info = data.get("temperature", {})
        temp_c = temp_info.get("current")
        temp_str = f"{temp_c} °C" if isinstance(temp_c, int) else "-- °C"

        return {
            "model": model,
            "serial_number": serial,
            "firmware": firmware,
            "capacity_gb": cap_str,
            "interface": iface,
            "rotation_rate_rpm": rpm_str,
            "power_on_count": poc_str,
            "power_on_hours": poh_str,
            "temperature_c": temp_str,
        }

    def _style_meta_label(self, label: QLabel, text: str, state: str | None) -> None:
        label.setText(text)
        if state == "match":
            label.setStyleSheet(
                f"background-color: {self.COLOR_MATCH_BG.name()}; "
                f"color: {self.COLOR_MATCH_FG.name()}; padding: 3px 6px; border-radius: 4px; font-weight: bold;"
            )
        elif state == "within_tol":
            label.setStyleSheet(
                f"background-color: {self.COLOR_TOL_BG.name()}; "
                f"color: {self.COLOR_TOL_FG.name()}; padding: 3px 6px; border-radius: 4px; font-weight: bold;"
            )
        elif state == "diff":
            label.setStyleSheet(
                f"background-color: {self.COLOR_DIFF_BG.name()}; "
                f"color: {self.COLOR_DIFF_FG.name()}; padding: 3px 6px; border-radius: 4px; font-weight: bold;"
            )
        elif state == "unpub":
            label.setStyleSheet(
                f"background-color: {self.COLOR_UNPUB_BG.name()}; "
                f"color: {self.COLOR_UNPUB_FG.name()}; padding: 3px 6px; border-radius: 4px;"
            )
        else:
            label.setStyleSheet("padding: 3px 6px; border-radius: 4px;")

    def _refresh_rendered_view(self) -> None:
        live_meta = self._extract_live_meta(self.latest_data)
        attrs = self._parse_attributes(self.latest_data) if self.latest_data else []
        use_tol = self.tolerances_enabled

        if self.latest_data:
            health_state = self._evaluate_health(self.latest_data, attrs)
            self._set_health_style(health_state)
        else:
            self._set_health_style("UNKNOWN")

        temp_text = live_meta.get("temperature_c", "-- °C")
        temp_state: str | None = None
        if self.published_specs and self.latest_data and temp_text != "-- °C":
            pub_temp = self.published_specs.meta.get("temperature_c")
            if pub_temp is None:
                temp_state = "unpub"
            else:
                res = evaluate_meta_field(
                    "temperature_c", temp_text, pub_temp, use_tolerances=use_tol
                )
                temp_state = res.state
                if res.detail:
                    temp_text = f"{temp_text} ({res.detail})"
        self._style_meta_label(self.temp_label, temp_text, temp_state)

        meta_matches = 0
        meta_tol = 0
        meta_diffs = 0
        meta_unpub = 0

        for meta_key, ui_name in self.meta_key_to_label.items():
            lbl = self.info_fields[ui_name]
            live_val = live_meta.get(meta_key, "--")
            if not self.published_specs or not self.latest_data or live_val == "--":
                self._style_meta_label(lbl, live_val, None)
                continue

            pub_val = self.published_specs.meta.get(meta_key)
            if pub_val is None or pub_val == "":
                meta_unpub += 1
                self._style_meta_label(lbl, f"{live_val}  [Not in CSV]", "unpub")
            else:
                res = evaluate_meta_field(
                    meta_key, live_val, pub_val, use_tolerances=use_tol
                )
                if res.state == "match":
                    meta_matches += 1
                    self._style_meta_label(lbl, live_val, "match")
                elif res.state == "within_tol":
                    meta_tol += 1
                    self._style_meta_label(lbl, f"{live_val}  ({res.detail})", "within_tol")
                else:
                    meta_diffs += 1
                    self._style_meta_label(lbl, f"{live_val}  (CSV: {pub_val})", "diff")

        attr_stats = self._populate_table(attrs)

        if self.published_specs and self.latest_data:
            total_matches = meta_matches + attr_stats["match"]
            total_tol = meta_tol + attr_stats["within_tol"]
            total_diffs = meta_diffs + attr_stats["diff"]
            total_unpub = meta_unpub + attr_stats["unpub"]
            missing_in_live = attr_stats["missing_live"]
            tol_badge = "ON" if use_tol else "OFF (Strict)"
            self.compare_summary_label.setText(
                f"<b>Comparison Summary</b> [Tolerances: <b>{tol_badge}</b>]: "
                f"<span style='color:{self.COLOR_MATCH_FG.name()};'><b>{total_matches} Exact Match</b></span> | "
                f"<span style='color:{self.COLOR_TOL_FG.name()};'><b>{total_tol} Within Tolerance</b></span> | "
                f"<span style='color:{self.COLOR_DIFF_FG.name()};'><b>{total_diffs} Differ</b></span> | "
                f"<span style='color:{self.COLOR_UNPUB_FG.name()};'><b>{total_unpub} Not Published in CSV</b></span> | "
                f"<b>{missing_in_live} CSV-only attributes</b>"
            )
        elif self.published_specs and not self.latest_data:
            self.compare_summary_label.setText(
                "Published CSV loaded. Click 'Read SMART Data' to scan your drive and compare."
            )

    def _parse_attributes(self, data: dict[str, Any]) -> list[SmartAttrRow]:
        rows: list[SmartAttrRow] = []
        table = data.get("ata_smart_attributes", {}).get("table", [])
        if isinstance(table, list):
            for entry in table:
                attr_id = entry.get("id")
                hex_id = f"{int(attr_id):02X}" if isinstance(attr_id, int) else "--"
                name = str(entry.get("name", "Unknown"))
                current = entry.get("value") if isinstance(entry.get("value"), int) else None
                worst = entry.get("worst") if isinstance(entry.get("worst"), int) else None
                thresh = entry.get("thresh") if isinstance(entry.get("thresh"), int) else None

                raw = entry.get("raw", {})
                raw_str = str(raw.get("string", ""))
                raw_val = raw.get("value") if isinstance(raw.get("value"), int) else None

                rows.append(
                    SmartAttrRow(
                        attr_id_hex=hex_id,
                        name=name,
                        current=current,
                        worst=worst,
                        thresh=thresh,
                        raw_string=raw_str,
                        raw_value=raw_val,
                    )
                )
        return rows

    def _populate_table(self, attrs: list[SmartAttrRow]) -> dict[str, int]:
        stats = {"match": 0, "within_tol": 0, "diff": 0, "unpub": 0, "missing_live": 0}
        critical_ids = {"05", "C5", "C6"}
        use_tol = self.tolerances_enabled

        pub_map = self.published_specs.smart_attrs if self.published_specs else {}
        live_ids = {a.attr_id_hex for a in attrs}

        missing_pub_attrs: list[PublishedSmartAttr] = []
        if self.published_specs:
            missing_pub_attrs = [
                pub for hex_id, pub in pub_map.items() if hex_id not in live_ids
            ]

        total_rows = len(attrs) + len(missing_pub_attrs)
        self.attr_table.setRowCount(total_rows)

        for row_idx, item in enumerate(attrs):
            live_raw_dec = parse_raw_decimal(item.raw_string, item.raw_value)
            live_raw_display = (
                item.raw_string
                or (str(item.raw_value) if item.raw_value is not None else "--")
            )

            pub_attr = pub_map.get(item.attr_id_hex) if self.published_specs else None
            pub_name = pub_attr.name if pub_attr else ("--" if not self.published_specs else "Not Published")
            pub_raw_display = "--"
            status_text = "--"
            row_bg: QColor | None = None
            row_fg: QColor | None = None
            diff_cols: set[int] = set()

            if pub_attr is not None:
                if pub_attr.raw_hex and pub_attr.raw_dec is not None:
                    pub_raw_display = f"{pub_attr.raw_dec} (0x{pub_attr.raw_hex})"
                elif pub_attr.raw_hex:
                    pub_raw_display = f"0x{pub_attr.raw_hex}"
                elif pub_attr.raw_dec is not None:
                    pub_raw_display = str(pub_attr.raw_dec)

                eval_res = evaluate_smart_attribute(
                    item, pub_attr, live_raw_dec, use_tolerances=use_tol
                )
                status_text = eval_res.detail
                diff_cols = eval_res.diff_cols

                if eval_res.state == "diff":
                    stats["diff"] += 1
                    row_bg = self.COLOR_DIFF_BG
                    row_fg = self.COLOR_DIFF_FG
                elif eval_res.state == "within_tol":
                    stats["within_tol"] += 1
                    row_bg = self.COLOR_TOL_BG
                    row_fg = self.COLOR_TOL_FG
                else:
                    stats["match"] += 1
                    row_bg = self.COLOR_MATCH_BG
                    row_fg = self.COLOR_MATCH_FG
            elif self.published_specs:
                stats["unpub"] += 1
                status_text = "NOT IN CSV"
                row_bg = self.COLOR_UNPUB_BG
                row_fg = self.COLOR_UNPUB_FG

            is_critical = False
            if (
                item.current is not None
                and item.thresh is not None
                and item.thresh > 0
                and item.current <= item.thresh
            ):
                is_critical = True
            if item.attr_id_hex in critical_ids and (live_raw_dec or 0) > 0:
                is_critical = True

            if is_critical:
                row_bg = self.COLOR_CRIT_BG
                row_fg = self.COLOR_CRIT_FG
                status_text = f"CRITICAL! ({status_text})" if status_text != "--" else "CRITICAL!"

            values = [
                item.attr_id_hex,
                item.name,
                pub_name,
                str(item.current) if item.current is not None else "--",
                str(item.worst) if item.worst is not None else "--",
                str(item.thresh) if item.thresh is not None else "--",
                live_raw_display,
                pub_raw_display,
                status_text,
            ]

            for col_idx, text in enumerate(values):
                cell = QTableWidgetItem(text)
                if col_idx in (0, 3, 4, 5):
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if row_bg is not None and row_fg is not None:
                    cell.setBackground(row_bg)
                    cell.setForeground(row_fg)
                    if col_idx in diff_cols or col_idx == 8:
                        f = cell.font()
                        f.setBold(True)
                        cell.setFont(f)
                self.attr_table.setItem(row_idx, col_idx, cell)

        for offset, pub_attr in enumerate(missing_pub_attrs):
            stats["missing_live"] += 1
            row_idx = len(attrs) + offset
            pub_raw_display = (
                f"{pub_attr.raw_dec} (0x{pub_attr.raw_hex})"
                if pub_attr.raw_hex and pub_attr.raw_dec is not None
                else (f"0x{pub_attr.raw_hex}" if pub_attr.raw_hex else "--")
            )
            values = [
                pub_attr.attr_id_hex,
                "Not reported by smartctl" if self.latest_data else "Pending live scan",
                pub_attr.name,
                f"-- (CSV: {pub_attr.current})" if pub_attr.current is not None else "--",
                f"-- (CSV: {pub_attr.worst})" if pub_attr.worst is not None else "--",
                f"-- (CSV: {pub_attr.thresh})" if pub_attr.thresh is not None else "--",
                "--",
                pub_raw_display,
                "CSV ONLY (Not in live scan)" if self.latest_data else "CSV LOADED (Pending scan)",
            ]
            for col_idx, text in enumerate(values):
                cell = QTableWidgetItem(text)
                if col_idx in (0, 3, 4, 5):
                    cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                cell.setBackground(self.COLOR_DIFF_BG if self.latest_data else self.COLOR_UNPUB_BG)
                cell.setForeground(self.COLOR_DIFF_FG if self.latest_data else self.COLOR_UNPUB_FG)
                self.attr_table.setItem(row_idx, col_idx, cell)

        return stats

    def _evaluate_health(self, data: dict[str, Any], attrs: list[SmartAttrRow]) -> str:
        smart_passed = data.get("smart_status", {}).get("passed")
        if smart_passed is False:
            return "BAD"

        critical_ids = {"05", "C5", "C6"}
        for attr in attrs:
            if (
                attr.current is not None
                and attr.thresh is not None
                and attr.thresh > 0
                and attr.current <= attr.thresh
            ):
                return "BAD"
            if attr.attr_id_hex in critical_ids and (attr.raw_value or 0) > 0:
                return "CAUTION"

        return "GOOD" if smart_passed is True else "UNKNOWN"

    def build_export_rows(self) -> list[list[str]]:
        """Build full CSV export rows containing drive metadata comparison and the SMART comparison table."""
        export_rows: list[list[str]] = [
            [
                "Section",
                "Key_or_ID",
                "Field_or_Live_Name",
                "Published_CSV_Name",
                "Live_Value_or_Current",
                "Live_Worst",
                "Live_Thresh",
                "Live_Raw",
                "Published_Value_or_Raw",
                "Comparison_Status",
            ]
        ]

        live_meta = self._extract_live_meta(self.latest_data)
        pub_meta = self.published_specs.meta if self.published_specs else {}
        use_tol = self.tolerances_enabled

        ordered_keys = [
            ("model", "Model"),
            ("serial_number", "Serial Number"),
            ("firmware", "Firmware"),
            ("capacity_gb", "Capacity"),
            ("interface", "Interface / Protocol"),
            ("rotation_rate_rpm", "Rotation Rate"),
            ("power_on_count", "Power-On Count"),
            ("power_on_hours", "Power-On Hours"),
            ("temperature_c", "Temperature"),
        ]
        seen_meta_keys: set[str] = set()
        for key, display_name in ordered_keys:
            seen_meta_keys.add(key)
            live_val = live_meta.get(key, "--")
            pub_val = pub_meta.get(key, "")
            if not self.published_specs:
                status = "NO_CSV_LOADED"
            elif not self.latest_data or live_val == "--":
                status = "PENDING_LIVE_SCAN" if pub_val else "NO_DATA"
            elif not pub_val:
                status = "NOT_IN_CSV"
            else:
                res = evaluate_meta_field(
                    key, live_val, pub_val, use_tolerances=use_tol
                )
                if res.state == "match":
                    status = "MATCH"
                elif res.state == "within_tol":
                    status = f"WITHIN_TOLERANCE ({res.detail})"
                else:
                    status = "DIFF"

            export_rows.append(
                [
                    "META",
                    key,
                    display_name,
                    display_name if pub_val else "",
                    live_val,
                    "",
                    "",
                    "",
                    pub_val or "--",
                    status,
                ]
            )

        for key, pub_val in pub_meta.items():
            if key not in seen_meta_keys:
                export_rows.append(
                    [
                        "META",
                        key,
                        key,
                        key,
                        "--",
                        "",
                        "",
                        "",
                        pub_val,
                        "CSV_ONLY",
                    ]
                )

        for row_idx in range(self.attr_table.rowCount()):
            cols = [
                (self.attr_table.item(row_idx, c).text() if self.attr_table.item(row_idx, c) else "")
                for c in range(self.attr_table.columnCount())
            ]
            export_rows.append(
                [
                    "SMART",
                    cols[0],
                    cols[1],
                    cols[2],
                    cols[3],
                    cols[4],
                    cols[5],
                    cols[6],
                    cols[7],
                    cols[8],
                ]
            )

        return export_rows

    def export_comparison_csv(self) -> None:
        if not self.latest_data and not self.published_specs:
            QMessageBox.warning(
                self,
                "Nothing to Export",
                "Scan a drive or load a published CSV before exporting.",
            )
            return

        serial = str(self.latest_data.get("serial_number", "")).strip()
        default_name = (
            f"smart_comparison_{serial}.csv" if serial and serial != "--" else "smart_comparison_report.csv"
        )
        out_path, _ = QFileDialog.getSaveFileName(
            self,
            "Export SMART Comparison CSV",
            default_name,
            "CSV Files (*.csv);;All Files (*)",
        )
        if not out_path:
            return
        if not out_path.lower().endswith(".csv"):
            out_path += ".csv"

        try:
            rows = self.build_export_rows()
            with open(out_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerows(rows)
        except OSError as exc:
            QMessageBox.critical(self, "Export Error", f"Failed to write CSV:\n{exc}")
            return

        self.statusBar().showMessage(f"Exported comparison report to {out_path}")
        QMessageBox.information(
            self,
            "Export Complete",
            f"Saved {len(rows) - 1} comparison rows to:\n{out_path}",
        )


def main() -> int:
    app = QApplication(sys.argv)
    window = CrystalDiskCloneWindow()

    # Install app-level drag-and-drop filter so drops work over every child widget/viewport
    drop_filter = GlobalCsvDropFilter(app)
    drop_filter.csv_dropped.connect(window.load_csv_file)
    drop_filter.drag_state_changed.connect(window.drop_banner.set_drag_hover)
    app.installEventFilter(drop_filter)

    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
