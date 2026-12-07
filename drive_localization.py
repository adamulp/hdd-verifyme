"""Modular TOML-based localization engine for Linux SMART Drive Checker & Spec Comparison Tool.

Zero hardcoded translated strings:
- `ENGLISH_STRINGS` serves solely as the canonical English base key/text registry.
- All non-English localizations are discovered dynamically from `<locale_dir>/<lang>.toml`
  (and legacy flat `<app_dir>/<lang>.toml` if present).
- New languages are scaffolded directly from `ENGLISH_STRINGS` without touching application code.
"""

from __future__ import annotations

import locale
import os
import re
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

try:
    from PySide6.QtCore import QLocale
except Exception:  # pragma: no cover
    QLocale = None  # type: ignore[assignment]


# Canonical English baseline registry (keys + English base strings only; no hardcoded translations)
ENGLISH_STRINGS: dict[str, str] = {
    "app_title": "Linux SMART Drive Checker & Spec Comparison Tool",
    "target_device": "Target Device:",
    "refresh_devices": "Refresh Devices",
    "read_smart_data": "Read SMART Data",
    "run_short_selftest": "Run Short Self-Test",
    "selftest_panel_title": "Self-Test",
    "selftest_no_data": "NO SELF-TEST DATA",
    "selftest_none_recorded": "No self-test recorded",
    "selftest_passed": "Self-Test Passed",
    "selftest_failed": "Self-Test Failed",
    "selftest_history_btn": "Self-Test History",
    "selftest_history_title": "SMART Self-Test History",
    "selftest_history_subtitle": "Logged Self-Test Entries (Local Time)",
    "selftest_col_num": "#",
    "selftest_col_type": "Test Type",
    "selftest_col_status": "Status",
    "selftest_col_hours": "Lifetime (h)",
    "selftest_col_local_time": "Local Time",
    "allow_tolerances": "Allow Verification Tolerances",
    "allow_tolerances_tooltip": (
        "Allow small expected verification deltas configured in drive_verifier.toml, "
        "and ignore room temperature & vendor-packed telemetry."
    ),
    "settings_btn": "Settings...",
    "export_csv": "Export Comparison CSV...",
    "no_csv_pill": "NO CSV",
    "csv_loaded_pill": "CSV LOADED",
    "drop_banner_prompt": (
        "Drag & drop published specs CSV anywhere on this window (e.g. seller_published_specs.csv) or click Browse..."
    ),
    "drop_banner_loaded": "Loaded {meta_count} metadata fields and {attr_count} SMART attributes for comparison.",
    "browse_csv": "Browse CSV...",
    "clear_csv": "Clear CSV",
    "legend_title": "Granular Comparison Legend:",
    "legend_match": "Exact Match",
    "legend_within_tol": "Within Tolerance",
    "legend_diff": "Differs from Published",
    "legend_unpub": "Not Published in CSV",
    "legend_crit": "SMART Critical / Alert",
    "health_status_label": "Health Status",
    "health_good": "GOOD",
    "health_caution": "CAUTION",
    "health_bad": "BAD",
    "health_unknown": "UNKNOWN",
    "temperature_label": "Temperature",
    "drive_info_group": "Drive Identity & Counters (Live vs. Published CSV)",
    "field_model": "Model",
    "field_serial_number": "Serial Number",
    "field_firmware": "Firmware",
    "field_capacity": "Capacity",
    "field_interface": "Interface / Protocol",
    "field_rotation_rate": "Rotation Rate",
    "field_power_on_count": "Power-On Count",
    "field_power_on_hours": "Power-On Hours",
    "compare_prompt_initial": "Load a published CSV and scan a drive to see granular field-by-field differences.",
    "compare_prompt_pending_scan": "Published CSV loaded. Click 'Read SMART Data' to scan your drive and compare.",
    "compare_prompt_cleared": "Published CSV cleared. Drag & drop a CSV file to compare.",
    "compare_summary_template": (
        "Comparison Summary [Tolerances: {tol_state} | Zoom: {zoom}%]: "
        "{match} Exact Match | {tol} Within Tolerance | {diff} Differ | "
        "{unpub} Not Published in CSV | {csv_only} CSV-only attributes"
    ),
    "tol_on": "ON",
    "tol_off": "OFF (Strict)",
    "smart_table_group": "SMART Attributes (Granular Cross-Tool Comparison by Hex ID — Ctrl+Wheel to Zoom)",
    "col_id": "ID",
    "col_live_name": "Attribute Name (smartctl)",
    "col_pub_name": "Published Name (CSV)",
    "col_current": "Current",
    "col_worst": "Worst",
    "col_thresh": "Thresh",
    "col_live_raw": "Raw Value (Live)",
    "col_pub_raw": "Published Raw (CSV)",
    "col_status": "Comparison Status",
    "status_ready": "Ready — drag & drop a CSV file anywhere onto the window",
    "status_loaded_csv": "Loaded published specs: {filename}",
    "status_cleared_csv": "Published CSV cleared",
    "status_scanning": "Scanning {device}...",
    "status_auth_cancelled": "Authentication cancelled",
    "status_selftest_started": "Short self-test started on {device}. Re-scan in ~1-2 minutes.",
    "status_scan_failed": "Scan failed",
    "status_loaded_smart": "Loaded SMART data for {model} ({serial})",
    "status_exported": "Exported comparison report to {path}",
    "status_zoom": "SMART table zoom: {zoom}%",
    "dlg_select_csv": "Select Published Drive Specs CSV",
    "dlg_csv_error_title": "CSV Load Error",
    "dlg_csv_error_msg": "Failed to parse CSV:\n{error}",
    "dlg_missing_dev_title": "Missing Device",
    "dlg_missing_dev_msg": "Please enter or select a device path.",
    "dlg_auth_title": "Authentication Required",
    "dlg_auth_prompt": "{reason}\n\nEnter your sudo password:",
    "dlg_selftest_title": "Short Self-Test",
    "dlg_selftest_sent": "Sent short self-test command to {device}.",
    "dlg_error_title": "Error",
    "dlg_scan_error_title": "SMART Scan Error",
    "dlg_nothing_export_title": "Nothing to Export",
    "dlg_nothing_export_msg": "Scan a drive or load a published CSV before exporting.",
    "dlg_export_title": "Export SMART Comparison CSV",
    "dlg_export_error_title": "Export Error",
    "dlg_export_error_msg": "Failed to write CSV:\n{error}",
    "dlg_export_done_title": "Export Complete",
    "dlg_export_done_msg": "Saved {count} comparison rows to:\n{path}",
    "settings_title": "Settings — Tolerances & Localization",
    "tab_tolerances": "Verification Tolerances",
    "tab_localization": "Localization",
    "tol_meta_group": "Drive Metadata Tolerances (drive_verifier.toml)",
    "tol_smart_group": "SMART Attribute Tolerances (drive_verifier.toml)",
    "tol_reset_defaults": "Reset Tolerances to Defaults",
    "tol_col_key": "Key / ID",
    "tol_col_mode": "Mode",
    "tol_col_min": "Min Delta",
    "tol_col_max": "Max Delta",
    "tol_col_rel": "Rel Tol",
    "tol_col_norm": "Norm Tol",
    "tol_col_reason": "Notes / Reason",
    "loc_active_lang_label": "Active Interface Language:",
    "loc_detected_os_label": "Detected OS Locale: {os_locale}",
    "loc_lang_auto": "Auto-detect from OS ({resolved})",
    "loc_edit_file_label": "Editing Localization File:",
    "loc_new_lang_btn": "New Locale File...",
    "loc_save_lang_btn": "Save Locale File",
    "loc_col_key": "Translation Key",
    "loc_col_english": "English Base Text (Reference)",
    "loc_col_translated": "Translated Text",
    "loc_new_lang_title": "Create Localization File",
    "loc_new_lang_prompt": "Enter ISO language code (e.g., es, fr, de, pt):",
    "loc_saved_msg": "Saved localization file:\n{path}",
    "settings_saved_msg": "Saved tolerances and configuration to:\n{path}",
}


def toml_escape_str(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def parse_toml_simple_fallback(text: str) -> dict[str, Any]:
    """Minimal fallback parser for flat/nested [section] TOML files if tomllib is absent."""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            sec_path = [p.strip().strip('"').strip("'") for p in line[1:-1].split(".")]
            current = root
            for part in sec_path:
                current = current.setdefault(part, {})
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            key = k.strip().strip('"').strip("'")
            val_str = v.strip()
            if val_str.startswith('"') and val_str.endswith('"'):
                current[key] = bytes(val_str[1:-1], "utf-8").decode("unicode_escape")
            elif val_str.lower() in ("true", "false"):
                current[key] = val_str.lower() == "true"
            else:
                try:
                    current[key] = int(val_str)
                except ValueError:
                    try:
                        current[key] = float(val_str)
                    except ValueError:
                        current[key] = val_str
    return root


def load_toml_file(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    raw_bytes = path.read_bytes()
    if tomllib is not None:
        return tomllib.loads(raw_bytes.decode("utf-8"))
    return parse_toml_simple_fallback(raw_bytes.decode("utf-8"))


def normalize_lang_code(lang_code: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", lang_code.strip().lower())
    return cleaned


def detect_platform_language(supported: set[str] | None = None) -> str:
    """Detect the platform's primary ISO 639-1 language code and match against available locales."""
    allowed = supported if supported is not None else {"en"}
    candidates: list[str] = []

    for env_var in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        val = os.environ.get(env_var, "").strip()
        if val:
            for item in val.split(":"):
                if item and item.upper() not in ("C", "POSIX"):
                    candidates.append(item)

    if QLocale is not None:
        try:
            qloc_name = QLocale.system().name()
            if qloc_name:
                candidates.append(qloc_name)
        except Exception:
            pass

    try:
        loc_lang, _ = locale.getlocale()
        if loc_lang:
            candidates.append(loc_lang)
    except Exception:
        pass

    for raw in candidates:
        base = re.split(r"[_\-.@]", raw.strip().lower())[0]
        if base in allowed:
            return base
    return "en"


class LocalizationManager:
    """Data-driven, modular localization loader backed exclusively by external TOML files."""

    RESERVED_TOML_STEMS = {"drive_verifier", "pyproject", "cargo", "config"}

    def __init__(self, locale_dir: Path, fallback_search_dir: Path | None = None) -> None:
        self.locale_dir = Path(locale_dir)
        self.fallback_search_dir = (
            Path(fallback_search_dir) if fallback_search_dir is not None else self.locale_dir.parent
        )
        self.active_lang: str = "en"
        self.translations: dict[str, str] = {}
        self._locale_metadata: dict[str, dict[str, str]] = {}
        self.bootstrap_locale_directory()

    def bootstrap_locale_directory(self) -> None:
        """Ensure `<locale_dir>` exists and migrate any standalone `<lang>.toml` from app root."""
        try:
            self.locale_dir.mkdir(parents=True, exist_ok=True)
            if self.fallback_search_dir.exists() and self.fallback_search_dir != self.locale_dir:
                for candidate in self.fallback_search_dir.glob("*.toml"):
                    stem = normalize_lang_code(candidate.stem)
                    if not stem or stem in self.RESERVED_TOML_STEMS or stem == "en":
                        continue
                    data = load_toml_file(candidate)
                    if isinstance(data, dict) and isinstance(data.get("strings"), dict):
                        target = self.locale_dir / f"{stem}.toml"
                        if not target.exists():
                            target.write_bytes(candidate.read_bytes())
        except OSError:
            pass

    def _discover_locale_files(self) -> dict[str, Path]:
        discovered: dict[str, Path] = {}
        search_dirs = [self.fallback_search_dir, self.locale_dir]
        for directory in search_dirs:
            if not directory.exists():
                continue
            for path in sorted(directory.glob("*.toml")):
                stem = normalize_lang_code(path.stem)
                if not stem or stem in self.RESERVED_TOML_STEMS or stem == "en":
                    continue
                data = load_toml_file(path)
                if isinstance(data, dict) and isinstance(data.get("strings"), dict):
                    discovered[stem] = path
        return discovered

    def available_languages(self) -> list[str]:
        files = self._discover_locale_files()
        return ["en"] + sorted(files.keys())

    def locale_display_name(self, lang_code: str) -> str:
        code = normalize_lang_code(lang_code)
        if code == "en":
            return "English (en)"
        files = self._discover_locale_files()
        path = files.get(code)
        if path is not None:
            data = load_toml_file(path)
            if isinstance(data, dict):
                display = data.get("display_name") or data.get("language_name")
                if isinstance(display, str) and display.strip():
                    return f"{display.strip()} ({code})"
        return code

    def locale_file_path(self, lang_code: str) -> Path:
        clean = normalize_lang_code(lang_code) or "custom"
        files = self._discover_locale_files()
        if clean in files:
            return files[clean]
        return self.locale_dir / f"{clean}.toml"

    def load_locale_dict(self, lang_code: str) -> dict[str, str]:
        code = normalize_lang_code(lang_code)
        if code == "en":
            return dict(ENGLISH_STRINGS)
        path = self.locale_file_path(code)
        data = load_toml_file(path)
        section = data.get("strings", data) if isinstance(data, dict) else {}
        result: dict[str, str] = {}
        if isinstance(section, dict):
            for k, v in section.items():
                if isinstance(v, str):
                    result[str(k)] = v
        return result

    def save_locale_file(
        self,
        lang_code: str,
        mapping: dict[str, str],
        display_name: str | None = None,
    ) -> Path:
        code = normalize_lang_code(lang_code)
        if not code or code == "en":
            raise ValueError("Cannot overwrite built-in English base registry.")
        self.locale_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.locale_dir / f"{code}.toml"

        existing_data = load_toml_file(out_path) if out_path.exists() else {}
        resolved_display = (
            display_name
            or (
                existing_data.get("display_name")
                if isinstance(existing_data, dict)
                else None
            )
            or code
        )

        lines = [
            f"# Localization file for '{code}' (based on English keys)",
            f"language = {toml_escape_str(code)}",
            f"display_name = {toml_escape_str(str(resolved_display))}",
            "",
            "[strings]",
        ]
        ordered_keys = list(ENGLISH_STRINGS.keys()) + [
            k for k in mapping.keys() if k not in ENGLISH_STRINGS
        ]
        for key in ordered_keys:
            val = mapping.get(key, ENGLISH_STRINGS.get(key, ""))
            lines.append(f"{key} = {toml_escape_str(val)}")
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out_path

    def set_language(self, lang_preference: str) -> str:
        avail = set(self.available_languages())
        pref = lang_preference.strip() if lang_preference else "auto"
        if pref.lower() == "auto":
            resolved = detect_platform_language(avail)
        else:
            resolved = normalize_lang_code(pref)
            if resolved not in avail and not self.locale_file_path(resolved).exists():
                resolved = "en"
        self.active_lang = resolved
        self.translations = self.load_locale_dict(resolved) if resolved != "en" else {}
        return resolved

    def tr(self, key: str, **kwargs: Any) -> str:
        template = self.translations.get(key) or ENGLISH_STRINGS.get(key, key)
        if kwargs:
            try:
                return template.format(**kwargs)
            except (KeyError, ValueError):
                return template
        return template
