from __future__ import annotations

import csv
import json
import locale
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

from PySide6.QtCore import QEvent, QLocale, QObject, Qt, QThread, Signal
from PySide6.QtGui import QColor, QDragEnterEvent, QDropEvent, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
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
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

APP_VERSION = "0.1"
APP_ICON_CHAR = "🖴"  # UTF-8 Hard Disk character (U+1F5B4)
APP_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = APP_DIR / "drive_verifier.toml"
DEFAULT_LOCALE_DIR = APP_DIR / "locales"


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
    rel_tol: float = 0.0  # optional relative tolerance (e.g., 0.01 = 1% for Host Reads/Writes)
    norm_tol: int = 0     # optional normalized Current/Worst tolerance when raw delta is within tolerance
    reason: str = ""


@dataclass
class FieldEvalResult:
    """Outcome of comparing a single metadata field or SMART attribute."""
    state: str            # "match", "within_tol", "diff", "unpub"
    detail: str = ""
    diff_cols: set[int] = field(default_factory=set)


@dataclass
class AppConfig:
    """Application settings persisted in drive_verifier.toml."""
    language: str = "auto"  # "auto", "en", "es", or another locale code
    allow_tolerances: bool = True
    table_zoom_percent: int = 100
    meta_tolerances: dict[str, FieldToleranceRule] = field(default_factory=dict)
    smart_tolerances: dict[str, FieldToleranceRule] = field(default_factory=dict)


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
        reason="Allows +-1.0 GB rounding differences between tools.",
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
        reason="Head Flying Hours (low 24 bits on Seagate) increases alongside Power-On Hours.",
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

# English is the authoritative baseline dictionary for all UI strings and translation keys.
ENGLISH_STRINGS: dict[str, str] = {
    "app_title": "Linux SMART Drive Checker & Spec Comparator",
    "target_device": "Target Device:",
    "refresh_devices": "Refresh Devices",
    "read_smart_data": "Read SMART Data",
    "run_short_selftest": "Run Short Self-Test",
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

DEFAULT_SPANISH_STRINGS: dict[str, str] = {
    "app_title": "Verificador de Discos SMART y Comparador de Especificaciones",
    "target_device": "Dispositivo de destino:",
    "refresh_devices": "Actualizar dispositivos",
    "read_smart_data": "Leer datos SMART",
    "run_short_selftest": "Ejecutar autoprueba corta",
    "allow_tolerances": "Permitir tolerancias de verificación",
    "allow_tolerances_tooltip": (
        "Permite pequeñas diferencias esperadas configuradas en drive_verifier.toml "
        "e ignora la temperatura ambiente y telemetría empaquetada del fabricante."
    ),
    "settings_btn": "Configuración...",
    "export_csv": "Exportar CSV de comparación...",
    "no_csv_pill": "SIN CSV",
    "csv_loaded_pill": "CSV CARGADO",
    "drop_banner_prompt": (
        "Arrastra y suelta el CSV de especificaciones publicadas aquí (ej. seller_published_specs.csv) o haz clic en Examinar..."
    ),
    "drop_banner_loaded": "Se cargaron {meta_count} campos de metadatos y {attr_count} atributos SMART para comparar.",
    "browse_csv": "Examinar CSV...",
    "clear_csv": "Limpiar CSV",
    "legend_title": "Leyenda de comparación granular:",
    "legend_match": "Coincidencia exacta",
    "legend_within_tol": "Dentro de tolerancia",
    "legend_diff": "Difiere de lo publicado",
    "legend_unpub": "No publicado en CSV",
    "legend_crit": "SMART Crítico / Alerta",
    "health_status_label": "Estado de salud",
    "health_good": "BUENO",
    "health_caution": "PRECAUCIÓN",
    "health_bad": "MALO",
    "health_unknown": "DESCONOCIDO",
    "temperature_label": "Temperatura",
    "drive_info_group": "Identidad y contadores del disco (En vivo vs. CSV publicado)",
    "field_model": "Modelo",
    "field_serial_number": "Número de serie",
    "field_firmware": "Firmware",
    "field_capacity": "Capacidad",
    "field_interface": "Interfaz / Protocolo",
    "field_rotation_rate": "Velocidad de rotación",
    "field_power_on_count": "N.º de encendidos",
    "field_power_on_hours": "Horas de encendido",
    "compare_prompt_initial": "Carga un CSV publicado y escanea un disco para ver diferencias campo por campo.",
    "compare_prompt_pending_scan": "CSV publicado cargado. Haz clic en 'Leer datos SMART' para escanear y comparar.",
    "compare_prompt_cleared": "CSV publicado eliminado. Arrastra y suelta un archivo CSV para comparar.",
    "compare_summary_template": (
        "Resumen de comparación [Tolerancias: {tol_state} | Zoom: {zoom}%]: "
        "{match} Coincidencia exacta | {tol} Dentro de tolerancia | {diff} Difieren | "
        "{unpub} No publicados en CSV | {csv_only} Solo en CSV"
    ),
    "tol_on": "ACTIVADAS",
    "tol_off": "DESACTIVADAS (Estricto)",
    "smart_table_group": "Atributos SMART (Comparación granular por ID Hex — Ctrl+Rueda para hacer zoom)",
    "col_id": "ID",
    "col_live_name": "Nombre del atributo (smartctl)",
    "col_pub_name": "Nombre publicado (CSV)",
    "col_current": "Actual",
    "col_worst": "Peor",
    "col_thresh": "Umbral",
    "col_live_raw": "Valor crudo (En vivo)",
    "col_pub_raw": "Valor crudo publicado (CSV)",
    "col_status": "Estado de comparación",
    "status_ready": "Listo — arrastra y suelta un archivo CSV en cualquier parte de la ventana",
    "status_loaded_csv": "Especificaciones publicadas cargadas: {filename}",
    "status_cleared_csv": "CSV publicado eliminado",
    "status_scanning": "Escaneando {device}...",
    "status_auth_cancelled": "Autenticación cancelada",
    "status_selftest_started": "Autoprueba corta iniciada en {device}. Vuelve a escanear en ~1-2 minutos.",
    "status_scan_failed": "Error en el escaneo",
    "status_loaded_smart": "Datos SMART cargados para {model} ({serial})",
    "status_exported": "Informe de comparación exportado a {path}",
    "status_zoom": "Zoom de tabla SMART: {zoom}%",
    "dlg_select_csv": "Seleccionar CSV de especificaciones publicadas",
    "dlg_csv_error_title": "Error al cargar CSV",
    "dlg_csv_error_msg": "No se pudo analizar el CSV:\n{error}",
    "dlg_missing_dev_title": "Falta el dispositivo",
    "dlg_missing_dev_msg": "Ingresa o selecciona una ruta de dispositivo.",
    "dlg_auth_title": "Autenticación requerida",
    "dlg_auth_prompt": "{reason}\n\nIngresa tu contraseña de sudo:",
    "dlg_selftest_title": "Autoprueba corta",
    "dlg_selftest_sent": "Comando de autoprueba corta enviado a {device}.",
    "dlg_error_title": "Error",
    "dlg_scan_error_title": "Error de escaneo SMART",
    "dlg_nothing_export_title": "Nada que exportar",
    "dlg_nothing_export_msg": "Escanea un disco o carga un CSV publicado antes de exportar.",
    "dlg_export_title": "Exportar CSV de comparación SMART",
    "dlg_export_error_title": "Error de exportación",
    "dlg_export_error_msg": "No se pudo escribir el archivo CSV:\n{error}",
    "dlg_export_done_title": "Exportación completa",
    "dlg_export_done_msg": "Se guardaron {count} filas de comparación en:\n{path}",
    "settings_title": "Configuración — Tolerancias e Idioma",
    "tab_tolerances": "Tolerancias de verificación",
    "tab_localization": "Localización / Idioma",
    "tol_meta_group": "Tolerancias de metadatos del disco (drive_verifier.toml)",
    "tol_smart_group": "Tolerancias de atributos SMART (drive_verifier.toml)",
    "tol_reset_defaults": "Restaurar tolerancias predeterminadas",
    "tol_col_key": "Clave / ID",
    "tol_col_mode": "Modo",
    "tol_col_min": "Delta mín.",
    "tol_col_max": "Delta máx.",
    "tol_col_rel": "Tol. rel.",
    "tol_col_norm": "Tol. norm.",
    "tol_col_reason": "Notas / Motivo",
    "loc_active_lang_label": "Idioma activo de la interfaz:",
    "loc_detected_os_label": "Idioma detectado del sistema: {os_locale}",
    "loc_lang_auto": "Detectar automáticamente del sistema ({resolved})",
    "loc_edit_file_label": "Editando archivo de idioma:",
    "loc_new_lang_btn": "Nuevo archivo de idioma...",
    "loc_save_lang_btn": "Guardar archivo de idioma",
    "loc_col_key": "Clave de traducción",
    "loc_col_english": "Texto base en inglés (Referencia)",
    "loc_col_translated": "Texto traducido",
    "loc_new_lang_title": "Crear archivo de localización",
    "loc_new_lang_prompt": "Ingresa el código ISO del idioma (ej. es, fr, de, pt):",
    "loc_saved_msg": "Archivo de localización guardado:\n{path}",
    "settings_saved_msg": "Tolerancias y configuración guardadas en:\n{path}",
}


def detect_platform_language(supported: set[str] | None = None) -> str:
    """Detect the platform's primary ISO 639-1 language code (defaults to 'en')."""
    allowed = supported if supported is not None else {"en", "es"}
    candidates: list[str] = []

    for env_var in ("LC_ALL", "LC_MESSAGES", "LANG", "LANGUAGE"):
        val = os.environ.get(env_var, "").strip()
        if val:
            for item in val.split(":"):
                if item and item.upper() not in ("C", "POSIX"):
                    candidates.append(item)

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


def _toml_escape_str(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _format_toml_number(val: float | int) -> str:
    if isinstance(val, int) or (isinstance(val, float) and val.is_integer()):
        return str(int(val))
    return f"{val:.6g}"


def _parse_toml_simple_fallback(text: str) -> dict[str, Any]:
    """Minimal fallback parser for flat/nested [section] and [section.sub] TOML files if tomllib is absent."""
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
    return _parse_toml_simple_fallback(raw_bytes.decode("utf-8"))


class LocalizationManager:
    """Manages external localization files (English base + external translated TOML files)."""

    def __init__(self, locale_dir: Path = DEFAULT_LOCALE_DIR) -> None:
        self.locale_dir = Path(locale_dir)
        self.active_lang: str = "en"
        self.translations: dict[str, str] = {}
        self.ensure_default_locale_files()

    def ensure_default_locale_files(self) -> None:
        """Create locales/ directory and seed default es.toml if not yet present."""
        try:
            self.locale_dir.mkdir(parents=True, exist_ok=True)
            es_path = self.locale_dir / "es.toml"
            if not es_path.exists():
                self.save_locale_file("es", DEFAULT_SPANISH_STRINGS)
        except OSError:
            pass

    def available_languages(self) -> list[str]:
        langs = {"en", "es"}
        if self.locale_dir.exists():
            for p in self.locale_dir.glob("*.toml"):
                code = p.stem.strip().lower()
                if code:
                    langs.add(code)
        ordered = ["en", "es"] + sorted(l for l in langs if l not in {"en", "es"})
        return ordered

    def locale_file_path(self, lang_code: str) -> Path:
        clean = re.sub(r"[^a-zA-Z0-9_-]", "", lang_code.strip().lower()) or "es"
        return self.locale_dir / f"{clean}.toml"

    def load_locale_dict(self, lang_code: str) -> dict[str, str]:
        code = lang_code.strip().lower()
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
        if not result and code == "es":
            return dict(DEFAULT_SPANISH_STRINGS)
        return result

    def save_locale_file(self, lang_code: str, mapping: dict[str, str]) -> Path:
        code = re.sub(r"[^a-zA-Z0-9_-]", "", lang_code.strip().lower()) or "es"
        self.locale_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.locale_file_path(code)
        lines = [
            f"# Localization file for '{code}' (based on English keys)",
            f'language = {_toml_escape_str(code)}',
            "",
            "[strings]",
        ]
        # Write keys ordered by ENGLISH_STRINGS first, then any custom keys
        ordered_keys = list(ENGLISH_STRINGS.keys()) + [
            k for k in mapping.keys() if k not in ENGLISH_STRINGS
        ]
        for key in ordered_keys:
            val = mapping.get(key, ENGLISH_STRINGS.get(key, ""))
            lines.append(f"{key} = {_toml_escape_str(val)}")
        out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return out_path

    def set_language(self, lang_preference: str) -> str:
        avail = set(self.available_languages())
        if lang_preference == "auto" or not lang_preference:
            resolved = detect_platform_language(avail)
        else:
            resolved = lang_preference.strip().lower()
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


def _rule_from_toml_dict(raw: dict[str, Any], fallback: FieldToleranceRule | None = None) -> FieldToleranceRule:
    mode = str(raw.get("mode", fallback.mode if fallback else "exact")).strip().lower()
    if mode not in {"exact", "delta", "ignore"}:
        mode = "exact"
    min_delta = float(raw.get("min_delta", fallback.min_delta if fallback else 0.0))
    max_delta = float(raw.get("max_delta", fallback.max_delta if fallback else 0.0))
    rel_tol = float(raw.get("rel_tol", fallback.rel_tol if fallback else 0.0))
    norm_tol = int(raw.get("norm_tol", fallback.norm_tol if fallback else 0))
    reason = str(raw.get("reason", fallback.reason if fallback else ""))
    return FieldToleranceRule(
        mode=mode,
        min_delta=min_delta,
        max_delta=max_delta,
        rel_tol=rel_tol,
        norm_tol=norm_tol,
        reason=reason,
    )


def build_default_app_config() -> AppConfig:
    return AppConfig(
        language="auto",
        allow_tolerances=True,
        table_zoom_percent=100,
        meta_tolerances=dict(DEFAULT_META_TOLERANCES),
        smart_tolerances=dict(DEFAULT_SMART_TOLERANCES),
    )


def save_app_config(config: AppConfig, config_path: Path = DEFAULT_CONFIG_PATH) -> Path:
    """Serialize AppConfig (general settings + metadata & SMART tolerance rules) to TOML."""
    lines = [
        "# Linux SMART Drive Checker & Spec Comparator Configuration",
        f"# Version {APP_VERSION}",
        "",
        "[general]",
        f"language = {_toml_escape_str(config.language)}",
        f"allow_tolerances = {'true' if config.allow_tolerances else 'false'}",
        f"table_zoom_percent = {int(config.table_zoom_percent)}",
        "",
    ]

    for key, rule in config.meta_tolerances.items():
        lines.extend(
            [
                f"[meta_tolerances.{key}]",
                f"mode = {_toml_escape_str(rule.mode)}",
                f"min_delta = {_format_toml_number(rule.min_delta)}",
                f"max_delta = {_format_toml_number(rule.max_delta)}",
                f"rel_tol = {_format_toml_number(rule.rel_tol)}",
                f"norm_tol = {int(rule.norm_tol)}",
                f"reason = {_toml_escape_str(rule.reason)}",
                "",
            ]
        )

    for hex_id, rule in config.smart_tolerances.items():
        clean_id = hex_id.upper().zfill(2)
        lines.extend(
            [
                f'[smart_tolerances."{clean_id}"]',
                f"mode = {_toml_escape_str(rule.mode)}",
                f"min_delta = {_format_toml_number(rule.min_delta)}",
                f"max_delta = {_format_toml_number(rule.max_delta)}",
                f"rel_tol = {_format_toml_number(rule.rel_tol)}",
                f"norm_tol = {int(rule.norm_tol)}",
                f"reason = {_toml_escape_str(rule.reason)}",
                "",
            ]
        )

    config_path.write_text("\n".join(lines), encoding="utf-8")
    return config_path


def load_or_create_app_config(config_path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    """Load drive_verifier.toml from disk, creating it with defaults if missing."""
    cfg = build_default_app_config()
    if not config_path.exists():
        try:
            save_app_config(cfg, config_path)
        except OSError:
            pass
        return cfg

    data = load_toml_file(config_path)
    if not isinstance(data, dict):
        return cfg

    general = data.get("general", {})
    if isinstance(general, dict):
        if isinstance(general.get("language"), str):
            cfg.language = general["language"].strip() or "auto"
        if isinstance(general.get("allow_tolerances"), bool):
            cfg.allow_tolerances = general["allow_tolerances"]
        if isinstance(general.get("table_zoom_percent"), int):
            cfg.table_zoom_percent = max(60, min(250, general["table_zoom_percent"]))

    raw_meta = data.get("meta_tolerances", {})
    if isinstance(raw_meta, dict):
        for key, raw_rule in raw_meta.items():
            if isinstance(raw_rule, dict):
                k_low = str(key).strip().lower()
                cfg.meta_tolerances[k_low] = _rule_from_toml_dict(
                    raw_rule, cfg.meta_tolerances.get(k_low)
                )

    raw_smart = data.get("smart_tolerances", {})
    if isinstance(raw_smart, dict):
        for hex_id, raw_rule in raw_smart.items():
            if isinstance(raw_rule, dict):
                h_up = str(hex_id).strip().upper().zfill(2)
                cfg.smart_tolerances[h_up] = _rule_from_toml_dict(
                    raw_rule, cfg.smart_tolerances.get(h_up)
                )

    return cfg


def create_disk_icon(char: str = APP_ICON_CHAR, size: int = 64) -> QIcon:
    """Render a crisp UTF-8 disk glyph onto a QPixmap for the window/application icon."""
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)

    # Subtle rounded slate badge behind the UTF-8 disk glyph so it stays legible on dark/light panels
    painter.setBrush(QColor("#1e293b"))
    painter.setPen(QColor("#38bdf8"))
    painter.drawRoundedRect(2, 2, size - 4, size - 4, 12, 12)

    font = QFont()
    font.setPixelSize(int(size * 0.64))
    painter.setFont(font)
    painter.setPen(QColor("#f8fafc"))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, char)
    painter.end()
    return QIcon(pixmap)


def mask_vendor_packed_raw(hex_id: str, raw_dec: int | None) -> int | None:
    """Normalize vendor-specific 48-bit packed SMART raw values where applicable."""
    if raw_dec is None:
        return None
    if hex_id.upper() == "F0" and raw_dec > 0xFFFFFFFF:
        return raw_dec & 0xFFFFFF
    return raw_dec


def extract_csv_path_from_mimedata(mime_data: Any) -> str | None:
    """Robustly extract a local .csv file path from Qt QMimeData across X11, Wayland, and desktop file managers."""
    if mime_data is None:
        return None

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
            if rule is not None and rule.mode == "ignore":
                return FieldEvalResult(
                    state="within_tol",
                    detail=f"CSV: {pub}, Δ {_format_signed_delta(delta)} GB (ignored)",
                )
            max_d = rule.max_delta if (rule and rule.mode == "delta") else (1.0 if use_tolerances else 0.0)
            min_d = rule.min_delta if (rule and rule.mode == "delta") else (-1.0 if use_tolerances else 0.0)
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
    rules: dict[str, FieldToleranceRule] | None = None,
) -> bool:
    res = evaluate_meta_field(key, actual, published, use_tolerances=use_tolerances, rules=rules)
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

    if pub_attr.thresh is not None and item.thresh is not None and pub_attr.thresh != item.thresh:
        diffs.append(f"Thresh {item.thresh} vs {pub_attr.thresh}")
        diff_cols.add(5)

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

    def __init__(self, parent: QWidget | None = None, loc: LocalizationManager | None = None) -> None:
        self.parent = parent
        self.loc = loc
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
        title = self.loc.tr("dlg_auth_title") if self.loc else "Authentication Required"
        prompt = (
            self.loc.tr("dlg_auth_prompt", reason=reason)
            if self.loc
            else f"{reason}\n\nEnter your sudo password:"
        )
        pwd, ok = QInputDialog.getText(
            self.parent,
            title,
            prompt,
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


class ZoomableSmartTable(QTableWidget):
    """QTableWidget supporting Ctrl + MouseWheel zooming with proportional row & column scaling."""

    zoom_changed = Signal(int)

    MIN_ZOOM = 60
    MAX_ZOOM = 250
    STEP_ZOOM = 10

    def __init__(self, rows: int, cols: int, initial_zoom: int = 100, parent: QWidget | None = None) -> None:
        super().__init__(rows, cols, parent)
        self._base_font_pt = max(9.0, float(self.font().pointSizeF() if self.font().pointSizeF() > 0 else 10.0))
        self._base_row_height = 24
        self._base_col_widths = [52, 210, 210, 72, 72, 72, 145, 165, 250]
        self._zoom_percent = max(self.MIN_ZOOM, min(self.MAX_ZOOM, initial_zoom))
        self.apply_zoom(self._zoom_percent, emit_signal=False)

    @property
    def zoom_percent(self) -> int:
        return self._zoom_percent

    def apply_zoom(self, percent: int, emit_signal: bool = True) -> None:
        clamped = max(self.MIN_ZOOM, min(self.MAX_ZOOM, int(percent)))
        self._zoom_percent = clamped
        scale = clamped / 100.0

        f = self.font()
        f.setPointSizeF(max(6.0, self._base_font_pt * scale))
        self.setFont(f)

        hf = self.horizontalHeader().font()
        hf.setPointSizeF(max(6.0, self._base_font_pt * scale))
        self.horizontalHeader().setFont(hf)

        row_h = max(18, int(round(self._base_row_height * scale)))
        self.verticalHeader().setDefaultSectionSize(row_h)
        for r in range(self.rowCount()):
            self.setRowHeight(r, row_h)

        for idx, base_w in enumerate(self._base_col_widths):
            if idx < self.columnCount():
                self.setColumnWidth(idx, max(36, int(round(base_w * scale))))

        if emit_signal:
            self.zoom_changed.emit(self._zoom_percent)

    def wheelEvent(self, event: Any) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta_y = event.angleDelta().y()
            if delta_y > 0:
                self.apply_zoom(self._zoom_percent + self.STEP_ZOOM)
            elif delta_y < 0:
                self.apply_zoom(self._zoom_percent - self.STEP_ZOOM)
            event.accept()
            return
        super().wheelEvent(event)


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

    def __init__(self, loc: LocalizationManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.loc = loc
        self.setObjectName("CsvDropBanner")
        self.setAcceptDrops(True)
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setStyleSheet(self.STYLE_EMPTY)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(8)

        self.status_pill = QLabel(self.loc.tr("no_csv_pill"))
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

        self.label = QLabel(self.loc.tr("drop_banner_prompt"))
        self.label.setWordWrap(True)
        layout.addWidget(self.label, stretch=1)

        self.browse_btn = QPushButton(self.loc.tr("browse_csv"))
        layout.addWidget(self.browse_btn)

        self.clear_btn = QPushButton(self.loc.tr("clear_csv"))
        self.clear_btn.setEnabled(False)
        layout.addWidget(self.clear_btn)

        self._is_loaded = False
        self._last_filename = ""
        self._last_meta_count = 0
        self._last_attr_count = 0

    def retranslate(self) -> None:
        self.browse_btn.setText(self.loc.tr("browse_csv"))
        self.clear_btn.setText(self.loc.tr("clear_csv"))
        if self._is_loaded:
            self.status_pill.setText(self.loc.tr("csv_loaded_pill"))
            self.label.setText(
                self.loc.tr(
                    "drop_banner_loaded",
                    meta_count=self._last_meta_count,
                    attr_count=self._last_attr_count,
                )
            )
        else:
            self.status_pill.setText(self.loc.tr("no_csv_pill"))
            self.label.setText(self.loc.tr("drop_banner_prompt"))

    def set_drag_hover(self, hovering: bool) -> None:
        if hovering:
            self.setStyleSheet(self.STYLE_DRAG_HOVER)
        else:
            self.setStyleSheet(self.STYLE_LOADED if self._is_loaded else self.STYLE_EMPTY)

    def set_loaded_state(self, filename: str, meta_count: int, attr_count: int) -> None:
        self._is_loaded = True
        self._last_filename = filename
        self._last_meta_count = meta_count
        self._last_attr_count = attr_count
        self.setStyleSheet(self.STYLE_LOADED)
        self.status_pill.setText(self.loc.tr("csv_loaded_pill"))
        self.status_pill.setStyleSheet(
            "background-color: #0d47a1; color: #ffffff; font-weight: bold; "
            "border-radius: 4px; padding: 4px 10px;"
        )
        self.file_badge.setText(filename)
        self.file_badge.setVisible(True)
        self.label.setText(
            self.loc.tr("drop_banner_loaded", meta_count=meta_count, attr_count=attr_count)
        )
        self.clear_btn.setEnabled(True)

    def set_empty_state(self) -> None:
        self._is_loaded = False
        self._last_filename = ""
        self.setStyleSheet(self.STYLE_EMPTY)
        self.status_pill.setText(self.loc.tr("no_csv_pill"))
        self.status_pill.setStyleSheet(
            "background-color: #546e7a; color: #ffffff; font-weight: bold; "
            "border-radius: 4px; padding: 4px 10px;"
        )
        self.file_badge.setText("")
        self.file_badge.setVisible(False)
        self.label.setText(self.loc.tr("drop_banner_prompt"))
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


class SettingsDialog(QDialog):
    """Tabbed Settings dialog for editing TOML tolerances and creating/editing localization files."""

    settings_applied = Signal()

    def __init__(
        self,
        config: AppConfig,
        config_path: Path,
        loc: LocalizationManager,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.config = config
        self.config_path = config_path
        self.loc = loc
        self._editing_lang_code = "es"

        self.setWindowTitle(f"{APP_ICON_CHAR} {self.loc.tr('settings_title')} (v{APP_VERSION})")
        self.resize(960, 680)
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()

        # Tab 1: Verification Tolerances
        tol_tab = QWidget()
        tol_layout = QVBoxLayout(tol_tab)

        meta_group = QGroupBox(self.loc.tr("tol_meta_group"))
        meta_vbox = QVBoxLayout(meta_group)
        self.meta_tol_table = self._create_tolerance_table(self.config.meta_tolerances)
        meta_vbox.addWidget(self.meta_tol_table)
        tol_layout.addWidget(meta_group, stretch=2)

        smart_group = QGroupBox(self.loc.tr("tol_smart_group"))
        smart_vbox = QVBoxLayout(smart_group)
        self.smart_tol_table = self._create_tolerance_table(self.config.smart_tolerances)
        smart_vbox.addWidget(self.smart_tol_table)
        tol_layout.addWidget(smart_group, stretch=3)

        reset_bar = QHBoxLayout()
        self.reset_tol_btn = QPushButton(self.loc.tr("tol_reset_defaults"))
        self.reset_tol_btn.clicked.connect(self._reset_tolerances)
        reset_bar.addWidget(self.reset_tol_btn)
        reset_bar.addStretch()
        tol_layout.addLayout(reset_bar)

        self.tabs.addTab(tol_tab, self.loc.tr("tab_tolerances"))

        # Tab 2: Localization Editor & Creator
        loc_tab = QWidget()
        loc_layout = QVBoxLayout(loc_tab)

        lang_top = QFormLayout()
        self.active_lang_combo = QComboBox()
        self._populate_active_lang_combo()
        lang_top.addRow(self.loc.tr("loc_active_lang_label"), self.active_lang_combo)

        os_detected = detect_platform_language(set(self.loc.available_languages()))
        self.os_locale_lbl = QLabel(self.loc.tr("loc_detected_os_label", os_locale=os_detected))
        lang_top.addRow("", self.os_locale_lbl)
        loc_layout.addLayout(lang_top)

        editor_bar = QHBoxLayout()
        editor_bar.addWidget(QLabel(self.loc.tr("loc_edit_file_label")))
        self.edit_file_combo = QComboBox()
        self._populate_edit_file_combo()
        self.edit_file_combo.currentTextChanged.connect(self._on_edit_file_changed)
        editor_bar.addWidget(self.edit_file_combo)

        self.new_lang_btn = QPushButton(self.loc.tr("loc_new_lang_btn"))
        self.new_lang_btn.clicked.connect(self._create_new_locale_file)
        editor_bar.addWidget(self.new_lang_btn)

        self.save_lang_btn = QPushButton(self.loc.tr("loc_save_lang_btn"))
        self.save_lang_btn.clicked.connect(self._save_current_locale_file)
        editor_bar.addWidget(self.save_lang_btn)
        editor_bar.addStretch()
        loc_layout.addLayout(editor_bar)

        self.loc_table = QTableWidget(len(ENGLISH_STRINGS), 3)
        self.loc_table.setHorizontalHeaderLabels(
            [
                self.loc.tr("loc_col_key"),
                self.loc.tr("loc_col_english"),
                self.loc.tr("loc_col_translated"),
            ]
        )
        loc_header = self.loc_table.horizontalHeader()
        loc_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        loc_header.setStretchLastSection(True)
        self.loc_table.setColumnWidth(0, 210)
        self.loc_table.setColumnWidth(1, 330)
        loc_layout.addWidget(self.loc_table, stretch=1)

        if self.edit_file_combo.count() > 0:
            self._load_locale_into_table(self.edit_file_combo.currentData() or "es")

        self.tabs.addTab(loc_tab, self.loc.tr("tab_localization"))
        layout.addWidget(self.tabs)

        # Dialog Save / Apply / Cancel buttons
        btn_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Apply
            | QDialogButtonBox.StandardButton.Cancel
        )
        btn_box.accepted.connect(self._on_save_and_close)
        btn_box.rejected.connect(self.reject)
        apply_btn = btn_box.button(QDialogButtonBox.StandardButton.Apply)
        if apply_btn is not None:
            apply_btn.clicked.connect(self._apply_changes)
        layout.addWidget(btn_box)

    def _create_tolerance_table(self, rules: dict[str, FieldToleranceRule]) -> QTableWidget:
        table = QTableWidget(len(rules), 7)
        table.setHorizontalHeaderLabels(
            [
                self.loc.tr("tol_col_key"),
                self.loc.tr("tol_col_mode"),
                self.loc.tr("tol_col_min"),
                self.loc.tr("tol_col_max"),
                self.loc.tr("tol_col_rel"),
                self.loc.tr("tol_col_norm"),
                self.loc.tr("tol_col_reason"),
            ]
        )
        header = table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        widths = [140, 100, 105, 115, 85, 85, 260]
        for idx, w in enumerate(widths):
            table.setColumnWidth(idx, w)

        self._populate_tolerance_table(table, rules)
        return table

    def _populate_tolerance_table(
        self, table: QTableWidget, rules: dict[str, FieldToleranceRule]
    ) -> None:
        table.setRowCount(len(rules))
        for row_idx, (key, rule) in enumerate(rules.items()):
            key_item = QTableWidgetItem(key)
            key_item.setFlags(key_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            table.setItem(row_idx, 0, key_item)

            mode_combo = QComboBox()
            mode_combo.addItems(["exact", "delta", "ignore"])
            mode_combo.setCurrentText(rule.mode)
            table.setCellWidget(row_idx, 1, mode_combo)

            min_spin = QDoubleSpinBox()
            min_spin.setRange(-1_000_000_000.0, 1_000_000_000.0)
            min_spin.setDecimals(2)
            min_spin.setValue(float(rule.min_delta))
            table.setCellWidget(row_idx, 2, min_spin)

            max_spin = QDoubleSpinBox()
            max_spin.setRange(-1_000_000_000.0, 1_000_000_000.0)
            max_spin.setDecimals(2)
            max_spin.setValue(float(rule.max_delta))
            table.setCellWidget(row_idx, 3, max_spin)

            rel_spin = QDoubleSpinBox()
            rel_spin.setRange(0.0, 1.0)
            rel_spin.setSingleStep(0.01)
            rel_spin.setDecimals(4)
            rel_spin.setValue(float(rule.rel_tol))
            table.setCellWidget(row_idx, 4, rel_spin)

            norm_spin = QSpinBox()
            norm_spin.setRange(0, 255)
            norm_spin.setValue(int(rule.norm_tol))
            table.setCellWidget(row_idx, 5, norm_spin)

            reason_item = QTableWidgetItem(rule.reason)
            table.setItem(row_idx, 6, reason_item)

    def _read_tolerance_table(self, table: QTableWidget) -> dict[str, FieldToleranceRule]:
        updated: dict[str, FieldToleranceRule] = {}
        for row_idx in range(table.rowCount()):
            key_item = table.item(row_idx, 0)
            if key_item is None:
                continue
            key = key_item.text().strip()
            mode_w = table.cellWidget(row_idx, 1)
            min_w = table.cellWidget(row_idx, 2)
            max_w = table.cellWidget(row_idx, 3)
            rel_w = table.cellWidget(row_idx, 4)
            norm_w = table.cellWidget(row_idx, 5)
            reason_item = table.item(row_idx, 6)

            mode = mode_w.currentText() if isinstance(mode_w, QComboBox) else "exact"
            min_d = min_w.value() if isinstance(min_w, QDoubleSpinBox) else 0.0
            max_d = max_w.value() if isinstance(max_w, QDoubleSpinBox) else 0.0
            rel_t = rel_w.value() if isinstance(rel_w, QDoubleSpinBox) else 0.0
            norm_t = norm_w.value() if isinstance(norm_w, QSpinBox) else 0
            reason = reason_item.text().strip() if reason_item else ""

            updated[key] = FieldToleranceRule(
                mode=mode,
                min_delta=min_d,
                max_delta=max_d,
                rel_tol=rel_t,
                norm_tol=norm_t,
                reason=reason,
            )
        return updated

    def _reset_tolerances(self) -> None:
        self._populate_tolerance_table(self.meta_tol_table, dict(DEFAULT_META_TOLERANCES))
        self._populate_tolerance_table(self.smart_tol_table, dict(DEFAULT_SMART_TOLERANCES))

    def _populate_active_lang_combo(self) -> None:
        current_pref = self.config.language
        self.active_lang_combo.clear()
        resolved_os = detect_platform_language(set(self.loc.available_languages()))
        self.active_lang_combo.addItem(
            self.loc.tr("loc_lang_auto", resolved=resolved_os), "auto"
        )
        for code in self.loc.available_languages():
            label = "English (en)" if code == "en" else ("Español (es)" if code == "es" else code)
            self.active_lang_combo.addItem(label, code)

        idx = self.active_lang_combo.findData(current_pref)
        if idx >= 0:
            self.active_lang_combo.setCurrentIndex(idx)

    def _populate_edit_file_combo(self) -> None:
        prev_code = self.edit_file_combo.currentData() or self._editing_lang_code
        self.edit_file_combo.blockSignals(True)
        self.edit_file_combo.clear()
        editable_codes = [c for c in self.loc.available_languages() if c != "en"]
        if not editable_codes:
            editable_codes = ["es"]
        for code in editable_codes:
            path = self.loc.locale_file_path(code)
            self.edit_file_combo.addItem(f"{code} ({path.name})", code)
        idx = self.edit_file_combo.findData(prev_code)
        if idx >= 0:
            self.edit_file_combo.setCurrentIndex(idx)
        self.edit_file_combo.blockSignals(False)

    def _on_edit_file_changed(self, _: str) -> None:
        code = self.edit_file_combo.currentData()
        if code:
            self._load_locale_into_table(str(code))

    def _load_locale_into_table(self, lang_code: str) -> None:
        self._editing_lang_code = lang_code
        translated_map = self.loc.load_locale_dict(lang_code)
        self.loc_table.setRowCount(len(ENGLISH_STRINGS))
        for row_idx, (key, en_text) in enumerate(ENGLISH_STRINGS.items()):
            k_item = QTableWidgetItem(key)
            k_item.setFlags(k_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.loc_table.setItem(row_idx, 0, k_item)

            en_item = QTableWidgetItem(en_text)
            en_item.setFlags(en_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.loc_table.setItem(row_idx, 1, en_item)

            tr_text = translated_map.get(key, en_text)
            tr_item = QTableWidgetItem(tr_text)
            self.loc_table.setItem(row_idx, 2, tr_item)

    def _collect_locale_table_dict(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for row_idx in range(self.loc_table.rowCount()):
            k_item = self.loc_table.item(row_idx, 0)
            tr_item = self.loc_table.item(row_idx, 2)
            if k_item is not None:
                key = k_item.text().strip()
                out[key] = tr_item.text() if tr_item is not None else ENGLISH_STRINGS.get(key, "")
        return out

    def _create_new_locale_file(self) -> None:
        code, ok = QInputDialog.getText(
            self,
            self.loc.tr("loc_new_lang_title"),
            self.loc.tr("loc_new_lang_prompt"),
        )
        if not ok or not code.strip():
            return
        clean_code = re.sub(r"[^a-zA-Z0-9_-]", "", code.strip().lower())
        if not clean_code or clean_code == "en":
            return
        # Always base new localization files off English strings
        saved_path = self.loc.save_locale_file(clean_code, dict(ENGLISH_STRINGS))
        self._populate_edit_file_combo()
        idx = self.edit_file_combo.findData(clean_code)
        if idx >= 0:
            self.edit_file_combo.setCurrentIndex(idx)
        self._load_locale_into_table(clean_code)
        self._populate_active_lang_combo()
        QMessageBox.information(
            self,
            self.loc.tr("loc_new_lang_title"),
            self.loc.tr("loc_saved_msg", path=str(saved_path)),
        )

    def _save_current_locale_file(self) -> None:
        code = str(self.edit_file_combo.currentData() or self._editing_lang_code or "es")
        mapping = self._collect_locale_table_dict()
        saved_path = self.loc.save_locale_file(code, mapping)
        if self.loc.active_lang == code:
            self.loc.set_language(self.config.language)
        QMessageBox.information(
            self,
            self.loc.tr("tab_localization"),
            self.loc.tr("loc_saved_msg", path=str(saved_path)),
        )

    def _apply_changes(self) -> None:
        self.config.meta_tolerances = self._read_tolerance_table(self.meta_tol_table)
        self.config.smart_tolerances = self._read_tolerance_table(self.smart_tol_table)

        selected_lang = str(self.active_lang_combo.currentData() or "auto")
        self.config.language = selected_lang

        # Also persist current translation table edits to the active edited locale file
        edit_code = str(self.edit_file_combo.currentData() or self._editing_lang_code or "es")
        if edit_code != "en":
            self.loc.save_locale_file(edit_code, self._collect_locale_table_dict())

        save_app_config(self.config, self.config_path)
        self.loc.set_language(self.config.language)
        self.settings_applied.emit()

    def _on_save_and_close(self) -> None:
        self._apply_changes()
        self.accept()


class CrystalDiskCloneWindow(QMainWindow):
    COLOR_MATCH_BG = QColor("#e8f5e9")
    COLOR_MATCH_FG = QColor("#1b5e20")
    COLOR_TOL_BG = QColor("#e0f7fa")
    COLOR_TOL_FG = QColor("#006064")
    COLOR_DIFF_BG = QColor("#fff3e0")
    COLOR_DIFF_FG = QColor("#e65100")
    COLOR_UNPUB_BG = QColor("#ede7f6")
    COLOR_UNPUB_FG = QColor("#4527a0")
    COLOR_CRIT_BG = QColor("#ffebee")
    COLOR_CRIT_FG = QColor("#b71c1c")

    def __init__(
        self,
        config_path: Path = DEFAULT_CONFIG_PATH,
        locale_dir: Path = DEFAULT_LOCALE_DIR,
    ) -> None:
        super().__init__()
        self.config_path = Path(config_path)
        self.config = load_or_create_app_config(self.config_path)
        self.loc = LocalizationManager(locale_dir)
        self.loc.set_language(self.config.language)

        self.setWindowIcon(create_disk_icon(APP_ICON_CHAR))
        self._update_window_title()
        self.resize(1260, 850)
        self.setAcceptDrops(True)

        self.worker: SmartWorker | None = None
        self.latest_data: dict[str, Any] = {}
        self.published_specs: PublishedSpecs | None = None
        self.priv_manager = PrivilegeManager(self, loc=self.loc)

        self._build_ui()
        self._populate_devices()

    def _update_window_title(self, loaded_csv_name: str | None = None) -> None:
        base = f"{APP_ICON_CHAR} {self.loc.tr('app_title')} v{APP_VERSION}"
        if loaded_csv_name:
            self.setWindowTitle(f"{base} — [{loaded_csv_name}]")
        else:
            self.setWindowTitle(base)

    def _build_ui(self) -> None:
        root = QWidget()
        root.setAcceptDrops(True)
        self.setCentralWidget(root)
        main_layout = QVBoxLayout(root)
        main_layout.setSpacing(10)

        # Top device, scan, settings, and export controls
        top_bar = QHBoxLayout()
        self.target_dev_lbl = QLabel(self.loc.tr("target_device"))
        top_bar.addWidget(self.target_dev_lbl)

        self.device_combo = QComboBox()
        self.device_combo.setEditable(True)
        self.device_combo.setMinimumWidth(180)
        top_bar.addWidget(self.device_combo)

        self.refresh_btn = QPushButton(self.loc.tr("refresh_devices"))
        self.refresh_btn.clicked.connect(self._populate_devices)
        top_bar.addWidget(self.refresh_btn)

        self.scan_btn = QPushButton(self.loc.tr("read_smart_data"))
        self.scan_btn.clicked.connect(
            lambda: self.start_scan(password=self.priv_manager.cached_password)
        )
        top_bar.addWidget(self.scan_btn)

        self.short_test_btn = QPushButton(self.loc.tr("run_short_selftest"))
        self.short_test_btn.clicked.connect(self.start_short_selftest)
        top_bar.addWidget(self.short_test_btn)

        top_bar.addStretch()

        self.tolerance_chk = QCheckBox(self.loc.tr("allow_tolerances"))
        self.tolerance_chk.setChecked(self.config.allow_tolerances)
        self.tolerance_chk.setToolTip(self.loc.tr("allow_tolerances_tooltip"))
        self.tolerance_chk.toggled.connect(self._on_tolerance_toggled)
        top_bar.addWidget(self.tolerance_chk)

        self.settings_btn = QPushButton(self.loc.tr("settings_btn"))
        self.settings_btn.clicked.connect(self.open_settings_dialog)
        top_bar.addWidget(self.settings_btn)

        self.export_csv_btn = QPushButton(self.loc.tr("export_csv"))
        self.export_csv_btn.clicked.connect(self.export_comparison_csv)
        top_bar.addWidget(self.export_csv_btn)

        main_layout.addLayout(top_bar)

        # Drag-and-drop CSV bar + color legend
        self.drop_banner = CsvDropBanner(self.loc)
        self.drop_banner.file_dropped.connect(self.load_csv_file)
        self.drop_banner.browse_btn.clicked.connect(self._browse_csv)
        self.drop_banner.clear_btn.clicked.connect(self.clear_csv_specs)
        main_layout.addWidget(self.drop_banner)

        legend_bar = QHBoxLayout()
        self.legend_title_lbl = QLabel(f"<b>{self.loc.tr('legend_title')}</b>")
        legend_bar.addWidget(self.legend_title_lbl)

        self.chip_match = self._make_legend_chip(
            self.loc.tr("legend_match"), self.COLOR_MATCH_BG, self.COLOR_MATCH_FG
        )
        self.chip_tol = self._make_legend_chip(
            self.loc.tr("legend_within_tol"), self.COLOR_TOL_BG, self.COLOR_TOL_FG
        )
        self.chip_diff = self._make_legend_chip(
            self.loc.tr("legend_diff"), self.COLOR_DIFF_BG, self.COLOR_DIFF_FG
        )
        self.chip_unpub = self._make_legend_chip(
            self.loc.tr("legend_unpub"), self.COLOR_UNPUB_BG, self.COLOR_UNPUB_FG
        )
        self.chip_crit = self._make_legend_chip(
            self.loc.tr("legend_crit"), self.COLOR_CRIT_BG, self.COLOR_CRIT_FG
        )
        for chip in (self.chip_match, self.chip_tol, self.chip_diff, self.chip_unpub, self.chip_crit):
            legend_bar.addWidget(chip)
        legend_bar.addStretch()
        main_layout.addLayout(legend_bar)

        # Summary header (Health badge, Temp, Drive Info)
        summary_layout = QHBoxLayout()
        summary_layout.setSpacing(10)

        status_frame = QFrame()
        status_frame.setFrameShape(QFrame.Shape.StyledPanel)
        status_layout = QVBoxLayout(status_frame)

        self.health_title_lbl = QLabel(self.loc.tr("health_status_label"))
        status_layout.addWidget(self.health_title_lbl)
        self.health_badge = QLabel(self.loc.tr("health_unknown"))
        self.health_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge_font = QFont()
        badge_font.setPointSize(16)
        badge_font.setBold(True)
        self.health_badge.setFont(badge_font)
        self.health_badge.setMinimumSize(150, 44)
        self._set_health_style("UNKNOWN")
        status_layout.addWidget(self.health_badge)

        self.temp_title_lbl = QLabel(self.loc.tr("temperature_label"))
        status_layout.addWidget(self.temp_title_lbl)
        self.temp_label = QLabel("-- °C")
        temp_font = QFont()
        temp_font.setPointSize(15)
        temp_font.setBold(True)
        self.temp_label.setFont(temp_font)
        self.temp_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        status_layout.addWidget(self.temp_label)

        summary_layout.addWidget(status_frame)

        # Drive metadata panel with granular styling per field
        self.info_group = QGroupBox(self.loc.tr("drive_info_group"))
        info_grid = QGridLayout(self.info_group)

        self.info_fields: dict[str, QLabel] = {}
        self.info_title_labels: dict[str, QLabel] = {}
        self.meta_key_to_loc_key: dict[str, str] = {
            "model": "field_model",
            "serial_number": "field_serial_number",
            "firmware": "field_firmware",
            "capacity_gb": "field_capacity",
            "interface": "field_interface",
            "rotation_rate_rpm": "field_rotation_rate",
            "power_on_count": "field_power_on_count",
            "power_on_hours": "field_power_on_hours",
        }
        grid_positions = [
            ("model", 0, 0),
            ("serial_number", 1, 0),
            ("firmware", 2, 0),
            ("capacity_gb", 3, 0),
            ("interface", 0, 2),
            ("rotation_rate_rpm", 1, 2),
            ("power_on_count", 2, 2),
            ("power_on_hours", 3, 2),
        ]
        for meta_key, row, col in grid_positions:
            loc_key = self.meta_key_to_loc_key[meta_key]
            title_lbl = QLabel(f"{self.loc.tr(loc_key)}:")
            info_grid.addWidget(title_lbl, row, col)
            self.info_title_labels[meta_key] = title_lbl

            val_lbl = QLabel("--")
            val_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            val_lbl.setStyleSheet("padding: 3px 6px; border-radius: 4px;")
            info_grid.addWidget(val_lbl, row, col + 1)
            self.info_fields[meta_key] = val_lbl

        summary_layout.addWidget(self.info_group, stretch=1)
        main_layout.addLayout(summary_layout)

        # Comparison summary banner
        self.compare_summary_label = QLabel(self.loc.tr("compare_prompt_initial"))
        self.compare_summary_label.setWordWrap(True)
        self.compare_summary_label.setStyleSheet(
            "background-color: palette(alternate-base); border: 1px solid palette(mid); "
            "border-radius: 4px; padding: 6px;"
        )
        main_layout.addWidget(self.compare_summary_label)

        # Zoomable SMART Attributes Table
        self.attr_group = QGroupBox(self.loc.tr("smart_table_group"))
        attr_layout = QVBoxLayout(self.attr_group)

        self.attr_table = ZoomableSmartTable(
            0, 9, initial_zoom=self.config.table_zoom_percent
        )
        self.attr_table.setAcceptDrops(True)
        self.attr_table.viewport().setAcceptDrops(True)
        self.attr_table.setHorizontalHeaderLabels(self._table_headers())
        self.attr_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.attr_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.attr_table.setAlternatingRowColors(False)
        self.attr_table.zoom_changed.connect(self._on_table_zoom_changed)

        header = self.attr_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)

        attr_layout.addWidget(self.attr_table)
        main_layout.addWidget(self.attr_group, stretch=1)

        self.statusBar().showMessage(self.loc.tr("status_ready"))

    def _table_headers(self) -> list[str]:
        return [
            self.loc.tr("col_id"),
            self.loc.tr("col_live_name"),
            self.loc.tr("col_pub_name"),
            self.loc.tr("col_current"),
            self.loc.tr("col_worst"),
            self.loc.tr("col_thresh"),
            self.loc.tr("col_live_raw"),
            self.loc.tr("col_pub_raw"),
            self.loc.tr("col_status"),
        ]

    def retranslate_ui(self) -> None:
        loaded_name = Path(self.published_specs.source_path).name if self.published_specs else None
        self._update_window_title(loaded_name)
        self.target_dev_lbl.setText(self.loc.tr("target_device"))
        self.refresh_btn.setText(self.loc.tr("refresh_devices"))
        self.scan_btn.setText(self.loc.tr("read_smart_data"))
        self.short_test_btn.setText(self.loc.tr("run_short_selftest"))
        self.tolerance_chk.setText(self.loc.tr("allow_tolerances"))
        self.tolerance_chk.setToolTip(self.loc.tr("allow_tolerances_tooltip"))
        self.settings_btn.setText(self.loc.tr("settings_btn"))
        self.export_csv_btn.setText(self.loc.tr("export_csv"))
        self.drop_banner.retranslate()

        self.legend_title_lbl.setText(f"<b>{self.loc.tr('legend_title')}</b>")
        self.chip_match.setText(self.loc.tr("legend_match"))
        self.chip_tol.setText(self.loc.tr("legend_within_tol"))
        self.chip_diff.setText(self.loc.tr("legend_diff"))
        self.chip_unpub.setText(self.loc.tr("legend_unpub"))
        self.chip_crit.setText(self.loc.tr("legend_crit"))

        self.health_title_lbl.setText(self.loc.tr("health_status_label"))
        self.temp_title_lbl.setText(self.loc.tr("temperature_label"))
        self.info_group.setTitle(self.loc.tr("drive_info_group"))
        for meta_key, lbl in self.info_title_labels.items():
            lbl.setText(f"{self.loc.tr(self.meta_key_to_loc_key[meta_key])}:")

        self.attr_group.setTitle(self.loc.tr("smart_table_group"))
        self.attr_table.setHorizontalHeaderLabels(self._table_headers())
        self._refresh_rendered_view()

    def open_settings_dialog(self) -> None:
        dlg = SettingsDialog(self.config, self.config_path, self.loc, parent=self)
        dlg.settings_applied.connect(self._on_settings_applied)
        dlg.exec()

    def _on_settings_applied(self) -> None:
        self.retranslate_ui()
        self.statusBar().showMessage(
            self.loc.tr("settings_saved_msg", path=str(self.config_path)).replace("\n", " ")
        )

    def _on_tolerance_toggled(self, checked: bool) -> None:
        self.config.allow_tolerances = checked
        try:
            save_app_config(self.config, self.config_path)
        except OSError:
            pass
        self._refresh_rendered_view()

    def _on_table_zoom_changed(self, zoom_percent: int) -> None:
        self.config.table_zoom_percent = zoom_percent
        self.statusBar().showMessage(self.loc.tr("status_zoom", zoom=zoom_percent))
        if self.published_specs and self.latest_data:
            self._refresh_rendered_view()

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
            self.loc.tr("dlg_select_csv"),
            "",
            "CSV Files (*.csv);;All Files (*)",
        )
        if path:
            self.load_csv_file(path)

    def load_csv_file(self, csv_path: str) -> None:
        try:
            specs = load_published_csv(csv_path)
        except (OSError, ValueError, csv.Error) as exc:
            QMessageBox.critical(
                self,
                self.loc.tr("dlg_csv_error_title"),
                self.loc.tr("dlg_csv_error_msg", error=str(exc)),
            )
            return

        self.published_specs = specs
        filename = Path(csv_path).name
        self.drop_banner.set_loaded_state(
            filename=filename,
            meta_count=len(specs.meta),
            attr_count=len(specs.smart_attrs),
        )
        self._update_window_title(filename)
        self.statusBar().showMessage(self.loc.tr("status_loaded_csv", filename=filename))
        self._refresh_rendered_view()

    def clear_csv_specs(self) -> None:
        self.published_specs = None
        self.drop_banner.set_empty_state()
        self._update_window_title(None)
        self.compare_summary_label.setText(self.loc.tr("compare_prompt_cleared"))
        self.statusBar().showMessage(self.loc.tr("status_cleared_csv"))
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
            "GOOD": ("#1565c0", "#ffffff", self.loc.tr("health_good")),
            "CAUTION": ("#f9a825", "#111111", self.loc.tr("health_caution")),
            "BAD": ("#c62828", "#ffffff", self.loc.tr("health_bad")),
            "UNKNOWN": ("#546e7a", "#ffffff", self.loc.tr("health_unknown")),
        }
        bg, fg, label_text = styles.get(state, styles["UNKNOWN"])
        self.health_badge.setText(label_text)
        self.health_badge.setStyleSheet(
            f"background-color: {bg}; color: {fg}; border-radius: 6px; padding: 6px;"
        )

    def start_scan(self, password: str | None = None) -> None:
        dev = self.device_combo.currentText().strip()
        if not dev:
            QMessageBox.warning(
                self,
                self.loc.tr("dlg_missing_dev_title"),
                self.loc.tr("dlg_missing_dev_msg"),
            )
            return
        if self.worker is not None and self.worker.isRunning():
            return

        self.scan_btn.setEnabled(False)
        self.statusBar().showMessage(self.loc.tr("status_scanning", device=dev))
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
            self.statusBar().showMessage(self.loc.tr("status_auth_cancelled"))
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
                self.loc.tr("dlg_selftest_title"),
                output or self.loc.tr("dlg_selftest_sent", device=dev),
            )
            self.statusBar().showMessage(
                self.loc.tr("status_selftest_started", device=dev)
            )
        except OSError as exc:
            QMessageBox.critical(
                self,
                self.loc.tr("dlg_error_title"),
                f"Could not start self-test: {exc}",
            )

    def _on_scan_error(self, message: str) -> None:
        self.statusBar().showMessage(self.loc.tr("status_scan_failed"))
        self._set_health_style("UNKNOWN")
        QMessageBox.critical(self, self.loc.tr("dlg_scan_error_title"), message)

    def _on_scan_finished(self, data: dict[str, Any]) -> None:
        self.latest_data = data
        self._refresh_rendered_view()
        model = str(data.get("model_name", "--"))
        serial = str(data.get("serial_number", "--"))
        self.statusBar().showMessage(
            self.loc.tr("status_loaded_smart", model=model, serial=serial)
        )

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
        meta_rules = self.config.meta_tolerances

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
                    "temperature_c", temp_text, pub_temp, use_tolerances=use_tol, rules=meta_rules
                )
                temp_state = res.state
                if res.detail:
                    temp_text = f"{temp_text} ({res.detail})"
        self._style_meta_label(self.temp_label, temp_text, temp_state)

        meta_matches = 0
        meta_tol = 0
        meta_diffs = 0
        meta_unpub = 0

        for meta_key, lbl in self.info_fields.items():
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
                    meta_key, live_val, pub_val, use_tolerances=use_tol, rules=meta_rules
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
            tol_badge = self.loc.tr("tol_on") if use_tol else self.loc.tr("tol_off")
            self.compare_summary_label.setText(
                self.loc.tr(
                    "compare_summary_template",
                    tol_state=tol_badge,
                    zoom=self.attr_table.zoom_percent,
                    match=total_matches,
                    tol=total_tol,
                    diff=total_diffs,
                    unpub=total_unpub,
                    csv_only=missing_in_live,
                )
            )
        elif self.published_specs and not self.latest_data:
            self.compare_summary_label.setText(self.loc.tr("compare_prompt_pending_scan"))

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
        smart_rules = self.config.smart_tolerances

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
                    item, pub_attr, live_raw_dec, use_tolerances=use_tol, rules=smart_rules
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

        row_h = max(18, int(round(24 * (self.attr_table.zoom_percent / 100.0))))
        for r in range(total_rows):
            self.attr_table.setRowHeight(r, row_h)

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
        meta_rules = self.config.meta_tolerances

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
                    key, live_val, pub_val, use_tolerances=use_tol, rules=meta_rules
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
                self.loc.tr("dlg_nothing_export_title"),
                self.loc.tr("dlg_nothing_export_msg"),
            )
            return

        serial = str(self.latest_data.get("serial_number", "")).strip()
        default_name = (
            f"smart_comparison_{serial}.csv" if serial and serial != "--" else "smart_comparison_report.csv"
        )
        out_path, _ = QFileDialog.getSaveFileName(
            self,
            self.loc.tr("dlg_export_title"),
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
            QMessageBox.critical(
                self,
                self.loc.tr("dlg_export_error_title"),
                self.loc.tr("dlg_export_error_msg", error=str(exc)),
            )
            return

        self.statusBar().showMessage(self.loc.tr("status_exported", path=out_path))
        QMessageBox.information(
            self,
            self.loc.tr("dlg_export_done_title"),
            self.loc.tr("dlg_export_done_msg", count=len(rows) - 1, path=out_path),
        )


def main() -> int:
    app = QApplication(sys.argv)
    app.setWindowIcon(create_disk_icon(APP_ICON_CHAR))
    window = CrystalDiskCloneWindow()

    drop_filter = GlobalCsvDropFilter(app)
    drop_filter.csv_dropped.connect(window.load_csv_file)
    drop_filter.drag_state_changed.connect(window.drop_banner.set_drag_hover)
    app.installEventFilter(drop_filter)

    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
