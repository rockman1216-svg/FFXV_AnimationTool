"""Standalone Windows GUI for FFXV PS4/PC Animation Conversion (`.ani` / `.pka` <-> `.glb`).

Supports bidirectional conversion:
  * `.ani` / `.pka` -> `.glb` (+ optional Retail PC `.ani`):
      - Episode Duscae (PS4)  -- `.amdl` v0.63 + `.ani` v0.61 (loose or inside `.pka`)
      - Platinum Demo (PS4)   -- `.amdl` v0.63 + `.ani` v0.66
      - Retail PC (Windows)   -- `.amdl` v0.67 + `.ani` v0.67 (loose or inside `.pka`)
      - Native `.glb` preview, PS4 -> Retail PC retargeted `.glb` (+ optional `.ani`),
        and self-contained Skinned `.glb` when paired with a `.gmdl.gfxbin` + `.gpubin`.
  * `.glb` -> Retail PC v0.67 `.ani`:
      - Clean-room glTF 2.0 `.glb` animation reader (`LINEAR`, `STEP`, `CUBICSPLINE`)
        resampled onto a uniform FFXV frame grid (default 30.0 FPS) with strict
        quaternion hemisphere continuity, `mask[1]` static constant classification,
        and donor-free OR donor-assisted Retail PC `v0.67` `.ani` compilation.

Direct Noesis integration:
  * Persistent `Noesis.exe`/`Noesis64.exe` path in `%APPDATA%\\FFXVAniToGLB\\config.json`,
    startup auto-scan, clickable official "Get Noesis" link (no Noesis binaries bundled),
    double-click row or button preview, auto-open after convert, and `F6` skeleton-overlay tip.

Pure Python stdlib (`tkinter`/`ttk`, `threading`, `subprocess`, `webbrowser`,
`json`, `queue`); zero external runtime dependencies.

License: GNU General Public License v3.0 (GPLv3).  Exported assets originate
from Square Enix's Final Fantasy XV and carry automated license guardrails.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Callable

# Support both `python tools/standalone_ani_gui.py`, `python standalone_ani_gui.py`,
# and PyInstaller one-file `.exe`.
_THIS_DIR = Path(__file__).resolve().parent
if str(_THIS_DIR) not in sys.path:
    sys.path.insert(0, str(_THIS_DIR))

from assets import ani_cross_build as A  # noqa: E402
from assets import gmdl_to_gltf as G     # noqa: E402

APP_TITLE = "FFXV Animation Converter (.ani / .pka <-> .glb)"
APP_VERSION = "2.0.0"
CONFIG_DIR_NAME = "FFXVAniToGLB"
CONFIG_FILE_NAME = "config.json"
NOESIS_DOWNLOAD_URL = (
    "https://www.richwhitehouse.com/index.php?content=inc_projects.php&showproject=91"
)
NOESIS_EXE_NAMES = ("Noesis64.exe", "Noesis.exe")

PROFILE_DISPLAY_TO_KEY = {
    "Auto-Detect": "auto",
    "Episode Duscae (PS4)": "episode_duscae",
    "Platinum Demo (PS4)": "platinum_demo",
    "Retail PC": "retail_pc",
}
PROFILE_KEY_TO_DISPLAY = {v: k for k, v in PROFILE_DISPLAY_TO_KEY.items()}
PROFILE_SHORT_BADGE = {
    "episode_duscae": "EPD",
    "platinum_demo": "PD",
    "retail_pc": "PC",
    "glb": "glTF",
}

DEFAULT_CONFIG = {
    "direction": "ani_to_glb",
    "noesis_path": "",
    "auto_open_noesis": False,
    "build_profile": "auto",
    "recursive": True,
    "also_export_pc_ani": False,
    "last_src_amdl": "",
    "last_dst_amdl": "",
    "last_gmdl": "",
    "last_ani_source": "",
    "last_out_dir": "",
    "source_mode": "folder",
    "glb_source_mode": "file",
    "last_glb_source": "",
    "last_glb_dst_amdl": "",
    "last_glb_donor_ani": "",
    "last_glb_out_dir": "",
    "glb_fps": 30.0,
    "glb_recursive": True,
    "glb_export_preview": False,
}

# Dark palette (clean slate / cobalt accent)
THEME = {
    "bg": "#15181e",
    "panel": "#1d222b",
    "panel_alt": "#242a35",
    "border": "#303846",
    "fg": "#e6eaf2",
    "fg_muted": "#9aa4b5",
    "accent": "#4c8bf5",
    "accent_hover": "#629af7",
    "success": "#45c486",
    "warning": "#e6b450",
    "error": "#f06868",
    "input_bg": "#111419",
    "select_bg": "#2b426b",
}


# ---------------------------------------------------------------------------
# Headless-safe config, Noesis discovery/launch, and source-scanning helpers
# ---------------------------------------------------------------------------

def get_config_path(appdata_dir: str | Path | None = None) -> Path:
    """Return ``%APPDATA%\\FFXVAniToGLB\\config.json`` (or explicit override)."""
    if appdata_dir is not None:
        base = Path(appdata_dir)
    else:
        env_appdata = os.environ.get("APPDATA")
        if env_appdata:
            base = Path(env_appdata)
        else:
            base = Path.home() / "AppData" / "Roaming"
    return base / CONFIG_DIR_NAME / CONFIG_FILE_NAME


def load_config(config_path: str | Path | None = None) -> dict:
    """Load persisted settings, falling back to defaults on missing/corrupt JSON."""
    cfg = dict(DEFAULT_CONFIG)
    path = Path(config_path) if config_path is not None else get_config_path()
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in DEFAULT_CONFIG:
                    if key in raw:
                        cfg[key] = raw[key]
        except (OSError, ValueError, TypeError):
            pass
    return cfg


def save_config(config: dict, config_path: str | Path | None = None) -> Path:
    """Persist settings atomically to ``%APPDATA%\\FFXVAniToGLB\\config.json``."""
    path = Path(config_path) if config_path is not None else get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    merged = dict(DEFAULT_CONFIG)
    for key in DEFAULT_CONFIG:
        if key in config:
            merged[key] = config[key]
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(merged, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
    return path


def validate_noesis_executable(path: str | Path | None) -> tuple[bool, str]:
    """Validate that ``path`` points to an existing ``Noesis.exe`` / ``Noesis64.exe``."""
    if not path:
        return False, "Noesis path is not set."
    p = Path(path)
    if not p.is_file():
        return False, f"File not found: {p}"
    lower = p.name.lower()
    if not lower.endswith(".exe"):
        return False, f"Expected a Windows executable (.exe), got: {p.name}"
    if lower not in ("noesis.exe", "noesis64.exe"):
        return False, f"Expected Noesis.exe or Noesis64.exe, got: {p.name}"
    return True, f"Ready: {p.name}"


def _default_noesis_search_dirs() -> list[Path]:
    """Common local Windows directories where users unpack Noesis (non-recursive)."""
    home = Path.home()
    candidates: list[Path] = []
    for root in (
        Path(r"C:\Noesis"),
        Path(r"C:\Tools\Noesis"),
        Path(r"C:\Program Files\Noesis"),
        Path(r"C:\Program Files (x86)\Noesis"),
        Path(r"D:\Noesis"),
        Path(r"D:\Tools\Noesis"),
        Path(r"F:\Tools\Noesis"),
        home / "Noesis",
        home / "Tools" / "Noesis",
        home / "Desktop" / "Noesis",
        home / "Downloads" / "Noesis",
    ):
        candidates.append(root)
    for parent in (home / "Downloads", home / "Desktop", Path(r"C:\Tools")):
        if parent.is_dir():
            try:
                for child in sorted(parent.iterdir()):
                    if child.is_dir() and "noesis" in child.name.lower():
                        candidates.append(child)
            except OSError:
                pass
    return candidates


def find_noesis_executable(
    extra_dirs: list[str | Path] | None = None,
    *,
    search_path: bool = True,
) -> Path | None:
    """Auto-locate ``Noesis64.exe`` or ``Noesis.exe`` on ``%PATH%`` or common dirs."""
    if search_path:
        for exe_name in NOESIS_EXE_NAMES:
            found = shutil.which(exe_name)
            if found:
                p = Path(found)
                ok, _ = validate_noesis_executable(p)
                if ok:
                    return p
    dirs = [Path(d) for d in (extra_dirs or [])] + _default_noesis_search_dirs()
    seen: set[str] = set()
    for folder in dirs:
        key = str(folder).lower()
        if key in seen or not folder.is_dir():
            continue
        seen.add(key)
        for exe_name in NOESIS_EXE_NAMES:
            cand = folder / exe_name
            if cand.is_file():
                ok, _ = validate_noesis_executable(cand)
                if ok:
                    return cand
    return None


def launch_in_noesis(
    noesis_exe: str | Path,
    glb_path: str | Path,
    *,
    popen_fn: Callable = subprocess.Popen,
):
    """Launch ``glb_path`` directly in Noesis via ``subprocess.Popen([noesis, glb])``."""
    ok, msg = validate_noesis_executable(noesis_exe)
    if not ok:
        raise ValueError(msg)
    glb = Path(glb_path)
    if not glb.is_file():
        raise FileNotFoundError(f"Preview .glb not found: {glb}")
    cmd = [str(Path(noesis_exe)), str(glb)]
    return popen_fn(cmd)


def format_amdl_summary(amdl_path: str | Path, build_profile: str = "auto") -> tuple[dict, str]:
    """Parse an `.amdl` and return ``(parsed_skeleton, human_summary)``."""
    p = Path(amdl_path)
    skel = A.parse_amdl_skeleton(p.read_bytes(), build_profile=build_profile)
    prof = PROFILE_KEY_TO_DISPLAY.get(skel.get("buildProfile", ""), skel.get("buildProfile", "?"))
    bc = skel["boneCount"]
    full = skel.get("fullBoneCount", bc)
    bone_str = f"{bc} bones" if full == bc else f"{bc} anim / {full} full bones"
    summary = (
        f"{prof} | v{skel['version']:.2f} | {bone_str} | "
        f"{skel['totalParts']} parts ({skel['bindPoseSource']})"
    )
    return skel, summary


def format_gmdl_summary(gmdl_path: str | Path) -> tuple[tuple[dict, bytes], str]:
    """Parse a `.gmdl.gfxbin` + companion `.gpubin` and return ``((gmdl, gpubin), summary)``."""
    p = Path(gmdl_path)
    gmdl = G.parse_gmdl(p.read_bytes())
    gpubin_path = A._resolve_companion_gpubin(p)
    gpubin_bytes = gpubin_path.read_bytes()
    all_meshes = [m for obj in gmdl["meshObjects"] for m in obj["meshes"]]
    lod0 = [m for m in all_meshes if m.get("lodNear", 0.0) == 0.0]
    shown = len(lod0) if lod0 else len(all_meshes)
    summary = (
        f"{p.name} | {shown} LOD0 meshes ({len(all_meshes)} total) | "
        f"{len(gmdl['bones'])} joints | {gpubin_path.name} ({len(gpubin_bytes) // 1024:,} KB)"
    )
    return (gmdl, gpubin_bytes), summary


def format_donor_ani_summary(ani_path: str | Path) -> tuple[bytes, str]:
    """Inspect an optional donor Retail PC `.ani` and return ``(raw_bytes, summary)``."""
    p = Path(ani_path)
    raw = p.read_bytes()
    meta = A.detect_ani_build_profile(raw)
    prof = PROFILE_KEY_TO_DISPLAY.get(meta["profile"], meta["profile"])
    summary = (
        f"{p.name} | {prof} v{meta['version']:.2f} | "
        f"triggers={meta['triggerCount']} | CUD={meta['customUserDataCount']} | id={meta['idHex']}"
    )
    return raw, summary


def has_noesis_amdl_ancestor(ani_path: str | Path, amdl_path: str | Path) -> bool:
    """Return True if Noesis's FF15 plugin can resolve ``<char>/<char>.amdl`` for ``ani_path``.

    Noesis walks ancestor directories of an ``.ani`` looking for a folder named
    ``<char>`` that contains ``<char>.amdl`` (e.g. ``.../nh16/anim/clip/x.ani``
    resolves ``.../nh16/nh16.amdl``).  Placing compiled ``.ani`` clips outside
    that directory tree causes Noesis ``-loadanim`` / direct preview to abort
    without a skeleton even when the ``.ani`` binary is completely valid.
    """
    stem = Path(amdl_path).stem.lower()
    if not stem:
        return False
    cur = Path(os.path.abspath(str(ani_path))).parent
    for folder in (cur, *cur.parents):
        if folder.name.lower() != stem:
            continue
        if (folder / f"{folder.name}.amdl").is_file():
            return True
        try:
            for child in folder.iterdir():
                if child.is_file() and child.name.lower() == f"{stem}.amdl":
                    return True
        except OSError:
            pass
    return False


def scan_ani_sources(
    source_path: str | Path,
    *,
    recursive: bool = True,
    cancel_event: threading.Event | None = None,
) -> list[dict]:
    """Scan a single `.ani`/`.pka` file or folder (recursively) into clip descriptors."""
    p = Path(source_path)
    files: list[Path] = []
    base_root: Path
    if p.is_file():
        files = [p]
        base_root = p.parent
    elif p.is_dir():
        base_root = p
        it = p.rglob("*") if recursive else p.glob("*")
        files = sorted(
            f for f in it
            if f.is_file() and f.suffix.lower() in (".ani", ".pka")
        )
    else:
        return []

    entries: list[dict] = []
    for f in files:
        if cancel_event is not None and cancel_event.is_set():
            break
        rel = f.relative_to(base_root)
        try:
            inspected = A.inspect_ani_file(f)
        except Exception as exc:  # noqa: BLE001
            entries.append({
                "sourcePath": str(f),
                "relPath": str(rel),
                "isPka": f.suffix.lower() == ".pka",
                "isGlb": False,
                "pkaIndex": None,
                "clipName": f.stem,
                "displayName": str(rel),
                "profile": "unknown",
                "version": 0.0,
                "frameCount": 0,
                "durationSeconds": 0.0,
                "keyframeFPS": 0,
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        for item in inspected:
            if item["isPka"]:
                rel_out = rel.parent / f.stem / (item["clipName"] + ".glb")
                display = f"{rel} :: [{item['pkaIndex']:04d}] {item['idHex']}"
            else:
                rel_out = rel.with_suffix(".glb")
                display = str(rel)
            item["relPath"] = str(rel)
            item["relOutGlb"] = str(rel_out)
            item["displayName"] = display
            item["isGlb"] = False
            item["error"] = None
            entries.append(item)
    return entries


def scan_glb_sources(
    source_path: str | Path,
    *,
    recursive: bool = True,
    fps: float = 30.0,
    cancel_event: threading.Event | None = None,
) -> list[dict]:
    """Scan a single `.glb` file or folder (recursively) into animation descriptors."""
    p = Path(source_path)
    files: list[Path] = []
    base_root: Path
    if p.is_file():
        files = [p]
        base_root = p.parent
    elif p.is_dir():
        base_root = p
        it = p.rglob("*") if recursive else p.glob("*")
        files = sorted(
            f for f in it
            if f.is_file() and f.suffix.lower() == ".glb"
        )
    else:
        return []

    entries: list[dict] = []
    for f in files:
        if cancel_event is not None and cancel_event.is_set():
            break
        rel = f.relative_to(base_root)
        try:
            inspected = A.inspect_glb_file(f, fps=fps)
        except Exception as exc:  # noqa: BLE001
            entries.append({
                "sourcePath": str(f),
                "relPath": str(rel),
                "isPka": False,
                "isGlb": True,
                "animationIndex": 0,
                "clipName": f.stem,
                "displayName": str(rel),
                "profile": "glb",
                "version": 0.0,
                "frameCount": 0,
                "durationSeconds": 0.0,
                "keyframeFPS": int(round(fps)),
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue
        multi = len(inspected) > 1
        for item in inspected:
            if multi:
                safe_name = "".join(
                    ch if (ch.isalnum() or ch in "_-") else "_"
                    for ch in item["clipName"]
                )
                rel_out = rel.parent / (safe_name + ".ani")
                display = f"{rel} :: [{item['animationIndex']:02d}] {item['animationName']}"
            else:
                rel_out = rel.with_suffix(".ani")
                display = str(rel)
            item["relPath"] = str(rel)
            item["relOutAni"] = str(rel_out)
            item["displayName"] = display
            item["error"] = None
            entries.append(item)
    return entries


def convert_source_entry(
    entry: dict,
    src_amdl_path: str | Path,
    out_dir: str | Path,
    *,
    target_amdl_path: str | Path | None = None,
    gmdl_path: str | Path | None = None,
    build_profile: str = "auto",
    also_export_pc_ani: bool = False,
    src_amdl_cache: dict | None = None,
    dst_amdl_cache: dict | None = None,
    gmdl_cache: tuple | None = None,
    pka_blob_cache: dict[str, list[dict]] | None = None,
) -> dict:
    """Convert one scanned `.ani`/`.pka` entry into ``out_dir``."""
    if entry.get("error"):
        raise A.AniCrossBuildError(entry["error"])
    src_path = Path(entry["sourcePath"])
    rel_out = Path(entry.get("relOutGlb") or (entry["clipName"] + ".glb"))
    out_glb = Path(out_dir) / rel_out
    ani_bytes = None
    if entry.get("isPka"):
        key = str(src_path)
        if pka_blob_cache is not None:
            if key not in pka_blob_cache:
                pka_blob_cache[key] = A.extract_pka_anis(src_path.read_bytes(), pack_name=src_path.stem)
            items = pka_blob_cache[key]
        else:
            items = A.extract_pka_anis(src_path.read_bytes(), pack_name=src_path.stem)
        ani_bytes = items[entry["pkaIndex"]]["bytes"]
    return A.convert_ps4_ani_to_glb(
        src_path,
        src_amdl_path,
        out_glb,
        target_amdl_path=target_amdl_path or None,
        gmdl_path=gmdl_path or None,
        build_profile=build_profile,
        also_export_pc_ani=bool(also_export_pc_ani and target_amdl_path),
        ani_bytes=ani_bytes,
        clip_name=entry["clipName"],
        src_amdl_cache=src_amdl_cache,
        dst_amdl_cache=dst_amdl_cache,
        gmdl_cache=gmdl_cache,
    )


def convert_glb_source_entry(
    entry: dict,
    dst_amdl_path: str | Path,
    out_dir: str | Path,
    *,
    donor_ani_bytes: bytes | None = None,
    fps: float = 30.0,
    export_preview_glb: bool = False,
    gmdl_path: str | Path | None = None,
    dst_amdl_cache: dict | None = None,
    gmdl_cache: tuple | None = None,
) -> dict:
    """Compile one scanned `.glb` animation entry into a Retail PC `v0.67` `.ani`."""
    if entry.get("error"):
        raise A.AniCrossBuildError(entry["error"])
    src_path = Path(entry["sourcePath"])
    rel_out = Path(entry.get("relOutAni") or (entry["clipName"] + ".ani"))
    out_ani = Path(out_dir) / rel_out
    out_ani.parent.mkdir(parents=True, exist_ok=True)
    dst_skel = (
        dst_amdl_cache if dst_amdl_cache is not None
        else A.parse_amdl_skeleton(Path(dst_amdl_path).read_bytes())
    )
    ani_bytes, report = A.convert_glb_to_pc_ani(
        src_path,
        dst_skel,
        donor_pc_ani_bytes=donor_ani_bytes,
        fps=fps,
        animation_index=int(entry.get("animationIndex", 0)),
    )
    if not report["verification"]["ok"]:
        raise A.AniCrossBuildError(
            f"Compiled .ani failed verification: {report['verification']}"
        )
    out_ani.write_bytes(ani_bytes)

    preview_glb_str = ""
    skinned = False
    if export_preview_glb:
        preview_glb = out_ani.with_name(out_ani.stem + "_roundtrip_preview.glb")
        if gmdl_cache is not None or gmdl_path:
            if gmdl_cache is not None:
                parsed_gmdl, gpubin_bytes = gmdl_cache
                gmdl_bytes = b""
            else:
                gp = Path(gmdl_path)
                gmdl_bytes = gp.read_bytes()
                gpubin_bytes = A._resolve_companion_gpubin(gp).read_bytes()
                parsed_gmdl = None
            A.export_skinned_ani_glb(
                ani_bytes, None, gmdl_bytes, gpubin_bytes, preview_glb,
                name=out_ani.stem, dst_amdl=dst_skel, parsed_gmdl=parsed_gmdl,
            )
            skinned = True
        else:
            A.export_converted_ani_preview_glb(
                ani_bytes, None, preview_glb, name=out_ani.stem, dst_amdl=dst_skel,
            )
        preview_glb_str = str(preview_glb)

    return {
        "ani": str(out_ani),
        "glb": preview_glb_str or str(src_path),
        "previewGlb": preview_glb_str,
        "sourceGlb": str(src_path),
        "skinned": skinned,
        "frames": report["verification"]["frames"],
        "animatedParts": report["conversion"]["animatedParts"],
        "constantParts": report["conversion"]["constantParts"],
        "mappedBones": report["mapping"]["mappedBones"],
        "unmatchedNodes": report["mapping"]["unmatchedGlbNodes"],
        "unmatchedAnimatedNodes": report["mapping"]["unmatchedAnimatedNodes"],
        "headerSource": report["headerSource"],
        "noesisAmdlDiscoverable": has_noesis_amdl_ancestor(out_ani, dst_amdl_path),
        "report": report,
    }


# ---------------------------------------------------------------------------
# Tkinter Dark-Themed Desktop GUI
# ---------------------------------------------------------------------------

def _configure_dark_style(root) -> None:
    from tkinter import ttk

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:  # noqa: BLE001
        pass

    root.configure(bg=THEME["bg"])
    style.configure(".", background=THEME["bg"], foreground=THEME["fg"],
                    font=("Segoe UI", 9))
    style.configure("TFrame", background=THEME["bg"])
    style.configure("Card.TFrame", background=THEME["panel"], relief="flat")
    style.configure("Card.TLabelframe", background=THEME["panel"],
                    foreground=THEME["fg"], bordercolor=THEME["border"],
                    lightcolor=THEME["border"], darkcolor=THEME["border"],
                    relief="solid")
    style.configure("Card.TLabelframe.Label", background=THEME["panel"],
                    foreground=THEME["accent"], font=("Segoe UI", 9, "bold"))
    style.configure("TNotebook", background=THEME["bg"], borderwidth=0, tabmargins=(0, 0, 0, 0))
    style.configure("TNotebook.Tab", background=THEME["panel_alt"], foreground=THEME["fg_muted"],
                    padding=(14, 5), font=("Segoe UI", 9, "bold"), bordercolor=THEME["border"])
    style.map("TNotebook.Tab",
              background=[("selected", THEME["panel"]), ("active", "#2c3442")],
              foreground=[("selected", "#ffffff"), ("active", THEME["fg"])])
    style.configure("TPanedwindow", background=THEME["bg"])
    style.configure("Sash", sashthickness=5, gripcount=0, background=THEME["border"])

    style.configure("TLabel", background=THEME["panel"], foreground=THEME["fg"])
    style.configure("Bg.TLabel", background=THEME["bg"], foreground=THEME["fg"])
    style.configure("Title.TLabel", background=THEME["bg"], foreground=THEME["fg"],
                    font=("Segoe UI", 12, "bold"))
    style.configure("Subtitle.TLabel", background=THEME["bg"], foreground=THEME["fg_muted"],
                    font=("Segoe UI", 8))
    style.configure("Muted.TLabel", background=THEME["panel"], foreground=THEME["fg_muted"],
                    font=("Segoe UI", 8))
    style.configure("Ok.TLabel", background=THEME["panel"], foreground=THEME["success"],
                    font=("Segoe UI", 8, "bold"))
    style.configure("Warn.TLabel", background=THEME["panel"], foreground=THEME["warning"],
                    font=("Segoe UI", 8, "bold"))
    style.configure("Err.TLabel", background=THEME["panel"], foreground=THEME["error"],
                    font=("Segoe UI", 8, "bold"))
    style.configure("Hint.TLabel", background=THEME["panel_alt"], foreground=THEME["warning"],
                    font=("Segoe UI", 8), padding=(6, 3))

    style.configure("TEntry", fieldbackground=THEME["input_bg"], foreground=THEME["fg"],
                    insertcolor=THEME["fg"], bordercolor=THEME["border"],
                    lightcolor=THEME["border"], darkcolor=THEME["border"])
    style.configure("TCombobox", fieldbackground=THEME["input_bg"],
                    background=THEME["panel_alt"], foreground=THEME["fg"],
                    arrowcolor=THEME["fg"], bordercolor=THEME["border"])
    style.map("TCombobox",
              fieldbackground=[("readonly", THEME["input_bg"])],
              foreground=[("readonly", THEME["fg"])],
              selectbackground=[("readonly", THEME["select_bg"])],
              selectforeground=[("readonly", THEME["fg"])])
    style.configure("TCheckbutton", background=THEME["panel"], foreground=THEME["fg"],
                    indicatorbackground=THEME["input_bg"], indicatorforeground=THEME["accent"])
    style.map("TCheckbutton", background=[("active", THEME["panel"])])
    style.configure("TRadiobutton", background=THEME["panel"], foreground=THEME["fg"],
                    indicatorbackground=THEME["input_bg"], indicatorforeground=THEME["accent"])
    style.map("TRadiobutton", background=[("active", THEME["panel"])])

    style.configure("TButton", background=THEME["panel_alt"], foreground=THEME["fg"],
                    bordercolor=THEME["border"], focusthickness=1, padding=(8, 3))
    style.map("TButton",
              background=[("active", "#323a48"), ("disabled", "#1b1f27")],
              foreground=[("disabled", "#5d6678")])
    style.configure("Accent.TButton", background=THEME["accent"], foreground="#ffffff",
                    bordercolor=THEME["accent"], font=("Segoe UI", 9, "bold"), padding=(12, 4))
    style.map("Accent.TButton",
              background=[("active", THEME["accent_hover"]), ("disabled", "#2a3b57")],
              foreground=[("disabled", "#8fa4c8")])
    style.configure("Link.TButton", background=THEME["panel_alt"], foreground="#7ab3ff",
                    bordercolor=THEME["accent"], font=("Segoe UI", 8, "underline"), padding=(8, 3))
    style.map("Link.TButton", background=[("active", "#2a3b57")])
    style.configure("Danger.TButton", background="#59282c", foreground="#ffd4d4",
                    bordercolor="#8f3b42", padding=(10, 4))
    style.map("Danger.TButton", background=[("active", "#733238")])

    style.configure("Treeview", background=THEME["input_bg"], fieldbackground=THEME["input_bg"],
                    foreground=THEME["fg"], bordercolor=THEME["border"], rowheight=20)
    style.configure("Treeview.Heading", background=THEME["panel_alt"], foreground=THEME["fg"],
                    bordercolor=THEME["border"], font=("Segoe UI", 8, "bold"))
    style.map("Treeview", background=[("selected", THEME["select_bg"])],
              foreground=[("selected", "#ffffff")])
    style.configure("Horizontal.TProgressbar", background=THEME["accent"],
                    troughcolor=THEME["input_bg"], bordercolor=THEME["border"],
                    lightcolor=THEME["accent"], darkcolor=THEME["accent"])


class StandaloneAniGuiApp:
    """Dark-themed Tkinter desktop app for bidirectional FFXV `.ani`/`.pka` <-> `.glb`."""

    def __init__(self, root, *, config_path: str | Path | None = None):
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.ttk = ttk
        self.root = root
        self.config_path = Path(config_path) if config_path else get_config_path()
        self.config = load_config(self.config_path)

        # Auto-scan Noesis on startup if not configured or stale
        ok_noesis, _ = validate_noesis_executable(self.config.get("noesis_path"))
        if not ok_noesis:
            found = find_noesis_executable()
            if found is not None:
                self.config["noesis_path"] = str(found)
                save_config(self.config, self.config_path)

        self.root.title(f"{APP_TITLE}  v{APP_VERSION}")
        screen_w = max(800, self.root.winfo_screenwidth())
        screen_h = max(600, self.root.winfo_screenheight())
        init_w = min(1100, int(screen_w * 0.92))
        init_h = min(760, int(screen_h * 0.90))
        min_w = min(880, init_w)
        min_h = min(600, init_h)
        self.root.geometry(f"{init_w}x{init_h}")
        self.root.minsize(min_w, min_h)
        _configure_dark_style(self.root)

        # State
        self.direction: str = (
            self.config.get("direction")
            if self.config.get("direction") in ("ani_to_glb", "glb_to_ani")
            else "ani_to_glb"
        )
        self.entries: list[dict] = []
        self.row_to_entry_idx: dict[str, int] = {}
        self.entry_to_row_id: dict[int, str] = {}
        self.converted_outputs: dict[int, str] = {}
        self.last_converted_glb: str = ""
        self._src_amdl_cache: dict | None = None
        self._src_amdl_cache_key: tuple[str, str] | None = None
        self._dst_amdl_cache: dict | None = None
        self._dst_amdl_cache_path: str = ""
        self._gmdl_cache: tuple | None = None
        self._gmdl_cache_path: str = ""
        self._glb_dst_amdl_cache: dict | None = None
        self._glb_dst_amdl_cache_path: str = ""
        self._glb_donor_bytes: bytes | None = None
        self._glb_donor_cache_path: str = ""
        self._ui_queue: queue.Queue = queue.Queue()
        self._cancel_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._scan_thread: threading.Thread | None = None

        # Tk variables — Tab 0 (.ani/.pka -> .glb)
        self.var_profile = tk.StringVar(
            value=PROFILE_KEY_TO_DISPLAY.get(self.config.get("build_profile", "auto"), "Auto-Detect"))
        self.var_src_amdl = tk.StringVar(value=self.config.get("last_src_amdl", ""))
        self.var_src_mode = tk.StringVar(value=self.config.get("source_mode", "folder"))
        self.var_ani_source = tk.StringVar(value=self.config.get("last_ani_source", ""))
        self.var_recursive = tk.BooleanVar(value=bool(self.config.get("recursive", True)))
        self.var_dst_amdl = tk.StringVar(value=self.config.get("last_dst_amdl", ""))
        self.var_also_ani = tk.BooleanVar(value=bool(self.config.get("also_export_pc_ani", False)))
        self.var_gmdl = tk.StringVar(value=self.config.get("last_gmdl", ""))
        self.var_out_dir = tk.StringVar(value=self.config.get("last_out_dir", ""))

        # Tk variables — Tab 1 (.glb -> Retail PC .ani)
        self.var_glb_mode = tk.StringVar(value=self.config.get("glb_source_mode", "file"))
        self.var_glb_source = tk.StringVar(value=self.config.get("last_glb_source", ""))
        self.var_glb_recursive = tk.BooleanVar(value=bool(self.config.get("glb_recursive", True)))
        self.var_glb_dst_amdl = tk.StringVar(
            value=self.config.get("last_glb_dst_amdl") or self.config.get("last_dst_amdl", ""))
        self.var_glb_donor_ani = tk.StringVar(value=self.config.get("last_glb_donor_ani", ""))
        self.var_glb_fps = tk.StringVar(value=str(self.config.get("glb_fps", 30.0)))
        self.var_glb_out_dir = tk.StringVar(value=self.config.get("last_glb_out_dir", ""))
        self.var_glb_export_preview = tk.BooleanVar(
            value=bool(self.config.get("glb_export_preview", False)))

        # Shared variables
        self.var_noesis = tk.StringVar(value=self.config.get("noesis_path", ""))
        self.var_auto_open = tk.BooleanVar(value=bool(self.config.get("auto_open_noesis", False)))
        self.var_filter = tk.StringVar(value="")
        self.var_progress_text = tk.StringVar(
            value="Idle — choose source files above and click Convert.")

        self._build_ui()
        self._refresh_noesis_status()
        if self.var_src_amdl.get() and Path(self.var_src_amdl.get()).is_file():
            self._inspect_src_amdl()
        if self.var_dst_amdl.get() and Path(self.var_dst_amdl.get()).is_file():
            self._inspect_dst_amdl()
        if self.var_gmdl.get() and Path(self.var_gmdl.get()).is_file():
            self._inspect_gmdl()
        if self.var_glb_dst_amdl.get() and Path(self.var_glb_dst_amdl.get()).is_file():
            self._inspect_glb_dst_amdl()
        if self.var_glb_donor_ani.get() and Path(self.var_glb_donor_ani.get()).is_file():
            self._inspect_glb_donor_ani()

        # Select persisted direction tab and scan active source
        self.mode_notebook.select(1 if self.direction == "glb_to_ani" else 0)
        self._apply_direction_ui()
        if self._active_source_path() and Path(self._active_source_path()).exists():
            self._start_scan()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(60, self._poll_queue)

    # ---- UI construction (DPI-safe bottom-first footer + vertical PanedWindow) ----

    def _build_ui(self) -> None:
        tk = self.tk
        ttk = self.ttk

        outer = ttk.Frame(self.root, padding=(8, 6))
        outer.pack(fill="both", expand=True)

        # 1. Header row (side="top")
        hdr = ttk.Frame(outer)
        hdr.pack(side="top", fill="x", pady=(0, 4))
        ttk.Label(hdr, text=APP_TITLE, style="Title.TLabel").pack(side="left")
        ttk.Label(
            hdr,
            text="Episode Duscae v0.61  |  Platinum Demo v0.66  |  Retail PC v0.67  |  GPLv3",
            style="Subtitle.TLabel",
        ).pack(side="right", pady=(3, 0))

        # 2. Bottom Action Footer — packed with side="bottom" BEFORE the expanding
        #    middle PanedWindow so Convert/Cancel/Preview can NEVER clip off-screen.
        self.act_bar = ttk.Frame(outer)
        self.act_bar.pack(side="bottom", fill="x", pady=(4, 0))
        self.btn_convert_all = ttk.Button(
            self.act_bar, text="Convert All", style="Accent.TButton",
            command=lambda: self._start_conversion(selected_only=False),
        )
        self.btn_convert_all.pack(side="left", padx=(0, 5))
        self.btn_convert_sel = ttk.Button(
            self.act_bar, text="Convert Selected",
            command=lambda: self._start_conversion(selected_only=True),
        )
        self.btn_convert_sel.pack(side="left", padx=(0, 5))
        self.btn_cancel = ttk.Button(
            self.act_bar, text="Cancel", style="Danger.TButton",
            command=self._cancel_work, state="disabled",
        )
        self.btn_cancel.pack(side="left", padx=(0, 10))
        self.btn_preview = ttk.Button(
            self.act_bar, text="Preview in Noesis",
            command=self._preview_selected_in_noesis,
        )
        self.btn_preview.pack(side="left", padx=(0, 5))
        ttk.Button(
            self.act_bar, text="Open Output Folder", command=self._open_out_dir
        ).pack(side="left")

        self.progress = ttk.Progressbar(self.act_bar, mode="determinate", length=180)
        self.progress.pack(side="right", padx=(6, 0))
        ttk.Label(
            self.act_bar, textvariable=self.var_progress_text, style="Subtitle.TLabel"
        ).pack(side="right")

        # 3. Section 1: Conversion Direction Tabs (side="top", compact vertical padding)
        self.mode_notebook = ttk.Notebook(outer)
        self.mode_notebook.pack(side="top", fill="x", pady=(0, 4))

        tab_ani = ttk.Frame(self.mode_notebook, style="Card.TFrame", padding=(8, 4))
        tab_glb = ttk.Frame(self.mode_notebook, style="Card.TFrame", padding=(8, 4))
        self.mode_notebook.add(tab_ani, text="  .ani / .pka -> .glb (+ PC .ani)  ")
        self.mode_notebook.add(tab_glb, text="  .glb -> Retail PC .ani  ")
        self._build_ani_to_glb_tab(tab_ani)
        self._build_glb_to_ani_tab(tab_glb)
        self.mode_notebook.bind("<<NotebookTabChanged>>", self._on_tab_changed)

        # 4. Section 2: Direct Noesis Launcher (side="top", tight padding + dynamic wrap)
        sec_noe = ttk.LabelFrame(outer, text="2. Direct Noesis Launcher",
                                 style="Card.TLabelframe", padding=(8, 4))
        sec_noe.pack(side="top", fill="x", pady=(0, 4))
        sec_noe.columnconfigure(1, weight=1)

        ttk.Label(sec_noe, text="Noesis.exe / Noesis64.exe:").grid(row=0, column=0, sticky="w", pady=1)
        ent_noe = ttk.Entry(sec_noe, textvariable=self.var_noesis)
        ent_noe.grid(row=0, column=1, sticky="ew", padx=6, pady=1)
        ent_noe.bind("<FocusOut>", lambda _e: self._on_noesis_edited())
        noe_btns = ttk.Frame(sec_noe, style="Card.TFrame")
        noe_btns.grid(row=0, column=2, sticky="e", pady=1)
        ttk.Button(noe_btns, text="Browse...", command=self._pick_noesis).pack(side="left", padx=(0, 4))
        ttk.Button(noe_btns, text="Auto-Scan", command=self._autoscan_noesis).pack(side="left", padx=(0, 4))
        self.btn_get_noesis = ttk.Button(
            noe_btns, text="Get Noesis", style="Link.TButton",
            command=lambda: webbrowser.open(NOESIS_DOWNLOAD_URL),
        )
        self.btn_get_noesis.pack(side="left")

        noe_row1 = ttk.Frame(sec_noe, style="Card.TFrame")
        noe_row1.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(2, 2))
        self.lbl_noesis_status = ttk.Label(noe_row1, text="", style="Muted.TLabel")
        self.lbl_noesis_status.pack(side="left")
        ttk.Checkbutton(
            noe_row1, text="Auto-open in Noesis after convert",
            variable=self.var_auto_open, command=self._persist_settings,
        ).pack(side="right")

        self.lbl_noesis_tip = ttk.Label(
            sec_noe,
            text=(
                "Tip: Press F6 in Noesis to toggle the skeleton overlay when inspecting "
                "skeleton-only .glb previews (or select a .gmdl.gfxbin mesh for an "
                "instant skinned character preview). Double-click any row below to preview."
            ),
            style="Hint.TLabel",
            anchor="w",
            justify="left",
            wraplength=960,
        )
        self.lbl_noesis_tip.grid(row=2, column=0, columnspan=3, sticky="ew", pady=(1, 0))

        def _update_tip_wrap(event) -> None:
            new_wrap = max(240, int(event.width) - 24)
            if int(self.lbl_noesis_tip.cget("wraplength") or 0) != new_wrap:
                self.lbl_noesis_tip.configure(wraplength=new_wrap)

        sec_noe.bind("<Configure>", _update_tip_wrap)

        # 5. Expanding Middle Area: Resizable Vertical PanedWindow (Clip List + Log)
        self.paned = ttk.PanedWindow(outer, orient="vertical")
        self.paned.pack(side="top", fill="both", expand=True)

        # Top pane: Section 3 — Clip Treeview (compact height=6)
        sec_list = ttk.LabelFrame(self.paned, text="3. Discovered Animation Clips",
                                  style="Card.TLabelframe", padding=(6, 4))
        self.paned.add(sec_list, weight=3)

        filter_bar = ttk.Frame(sec_list, style="Card.TFrame")
        filter_bar.pack(fill="x", pady=(0, 4))
        ttk.Label(filter_bar, text="Filter:").pack(side="left", padx=(0, 6))
        ent_flt = ttk.Entry(filter_bar, textvariable=self.var_filter, width=30)
        ent_flt.pack(side="left", padx=(0, 8))
        ent_flt.bind("<KeyRelease>", lambda _e: self._populate_tree())
        self.lbl_clip_count = ttk.Label(filter_bar, text="0 clips", style="Muted.TLabel")
        self.lbl_clip_count.pack(side="left")
        ttk.Button(filter_bar, text="Select All", command=self._select_all_rows).pack(side="right", padx=(4, 0))
        ttk.Button(filter_bar, text="Clear Selection", command=self._clear_selection).pack(side="right")

        tree_wrap = ttk.Frame(sec_list, style="Card.TFrame")
        tree_wrap.pack(fill="both", expand=True)
        cols = ("clip", "version", "frames", "duration", "status")
        self.tree = ttk.Treeview(
            tree_wrap, columns=cols, show="headings", selectmode="extended", height=6
        )
        self.tree.heading("clip", text="Clip / Pack Entry")
        self.tree.heading("version", text="Build / Version")
        self.tree.heading("frames", text="Frames")
        self.tree.heading("duration", text="Duration (s)")
        self.tree.heading("status", text="Status")
        self.tree.column("clip", width=460, anchor="w")
        self.tree.column("version", width=115, anchor="center")
        self.tree.column("frames", width=75, anchor="e")
        self.tree.column("duration", width=90, anchor="e")
        self.tree.column("status", width=190, anchor="w")

        vsb = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self._on_tree_double_click)

        # Bottom pane: Section 4 — Conversion Log (resizable)
        sec_log = ttk.LabelFrame(self.paned, text="Conversion Log",
                                 style="Card.TLabelframe", padding=(6, 4))
        self.paned.add(sec_log, weight=1)
        log_wrap = ttk.Frame(sec_log, style="Card.TFrame")
        log_wrap.pack(fill="both", expand=True)
        self.txt_log = tk.Text(
            log_wrap, height=4, bg=THEME["input_bg"], fg=THEME["fg"],
            insertbackground=THEME["fg"], relief="flat", wrap="word",
            font=("Consolas", 8), state="disabled",
        )
        log_sb = ttk.Scrollbar(log_wrap, orient="vertical", command=self.txt_log.yview)
        self.txt_log.configure(yscrollcommand=log_sb.set)
        self.txt_log.pack(side="left", fill="both", expand=True)
        log_sb.pack(side="right", fill="y")

    def _build_ani_to_glb_tab(self, parent) -> None:
        ttk = self.ttk
        parent.columnconfigure(1, weight=1)

        row0 = ttk.Frame(parent, style="Card.TFrame")
        row0.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 3))
        ttk.Label(row0, text="Build Profile:").pack(side="left", padx=(0, 5))
        cb_prof = ttk.Combobox(row0, textvariable=self.var_profile, state="readonly",
                               values=list(PROFILE_DISPLAY_TO_KEY.keys()), width=20)
        cb_prof.pack(side="left", padx=(0, 14))
        cb_prof.bind("<<ComboboxSelected>>", lambda _e: self._on_profile_changed())

        ttk.Label(row0, text="Input:").pack(side="left", padx=(0, 5))
        ttk.Radiobutton(row0, text="Single File (.ani / .pka)", value="file",
                        variable=self.var_src_mode).pack(side="left", padx=(0, 8))
        ttk.Radiobutton(row0, text="Batch Folder", value="folder",
                        variable=self.var_src_mode).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(row0, text="Recursive", variable=self.var_recursive,
                        command=self._start_scan).pack(side="left")

        ttk.Label(parent, text="Source .amdl (required):").grid(row=1, column=0, sticky="w", pady=1)
        ent_src_amdl = ttk.Entry(parent, textvariable=self.var_src_amdl)
        ent_src_amdl.grid(row=1, column=1, sticky="ew", padx=6, pady=1)
        ent_src_amdl.bind("<FocusOut>", lambda _e: self._on_src_amdl_edited())
        ttk.Button(parent, text="Browse...", command=self._pick_src_amdl).grid(row=1, column=2, columnspan=2, sticky="e", pady=1)
        self.lbl_src_amdl = ttk.Label(parent, text="No source skeleton loaded.", style="Muted.TLabel")
        self.lbl_src_amdl.grid(row=2, column=1, columnspan=3, sticky="w", padx=6, pady=(0, 2))

        ttk.Label(parent, text="Source .ani / .pka / Folder:").grid(row=3, column=0, sticky="w", pady=1)
        ttk.Entry(parent, textvariable=self.var_ani_source).grid(row=3, column=1, sticky="ew", padx=6, pady=1)
        btn_src = ttk.Frame(parent, style="Card.TFrame")
        btn_src.grid(row=3, column=2, columnspan=2, sticky="e", pady=1)
        ttk.Button(btn_src, text="Browse...", command=self._pick_ani_source).pack(side="left", padx=(0, 4))
        ttk.Button(btn_src, text="Rescan", command=self._start_scan).pack(side="left")

        ttk.Label(parent, text="Target PC .amdl (optional):").grid(row=4, column=0, sticky="w", pady=1)
        ent_dst_amdl = ttk.Entry(parent, textvariable=self.var_dst_amdl)
        ent_dst_amdl.grid(row=4, column=1, sticky="ew", padx=6, pady=1)
        ent_dst_amdl.bind("<FocusOut>", lambda _e: self._on_dst_amdl_edited())
        btn_dst = ttk.Frame(parent, style="Card.TFrame")
        btn_dst.grid(row=4, column=2, columnspan=2, sticky="e", pady=1)
        ttk.Button(btn_dst, text="Browse...", command=self._pick_dst_amdl).pack(side="left", padx=(0, 4))
        ttk.Button(btn_dst, text="Clear", command=self._clear_dst_amdl).pack(side="left")
        row_dst_info = ttk.Frame(parent, style="Card.TFrame")
        row_dst_info.grid(row=5, column=1, columnspan=3, sticky="ew", padx=6, pady=(0, 2))
        self.lbl_dst_amdl = ttk.Label(
            row_dst_info,
            text="Optional — leave blank for native preview, or set PC .amdl to retarget.",
            style="Muted.TLabel",
        )
        self.lbl_dst_amdl.pack(side="left")
        ttk.Checkbutton(
            row_dst_info, text="Also export Retail PC .ani", variable=self.var_also_ani,
        ).pack(side="right")

        ttk.Label(parent, text="Mesh .gmdl.gfxbin (optional):").grid(row=6, column=0, sticky="w", pady=1)
        ent_gmdl = ttk.Entry(parent, textvariable=self.var_gmdl)
        ent_gmdl.grid(row=6, column=1, sticky="ew", padx=6, pady=1)
        ent_gmdl.bind("<FocusOut>", lambda _e: self._on_gmdl_edited())
        btn_gmdl = ttk.Frame(parent, style="Card.TFrame")
        btn_gmdl.grid(row=6, column=2, columnspan=2, sticky="e", pady=1)
        ttk.Button(btn_gmdl, text="Browse...", command=self._pick_gmdl).pack(side="left", padx=(0, 4))
        ttk.Button(btn_gmdl, text="Clear", command=self._clear_gmdl).pack(side="left")
        self.lbl_gmdl = ttk.Label(
            parent,
            text="Optional — exports a self-contained Skinned .glb (auto-reads companion .gpubin).",
            style="Muted.TLabel",
        )
        self.lbl_gmdl.grid(row=7, column=1, columnspan=3, sticky="w", padx=6, pady=(0, 2))

        ttk.Label(parent, text="Output Folder:").grid(row=8, column=0, sticky="w", pady=1)
        ent_out = ttk.Entry(parent, textvariable=self.var_out_dir)
        ent_out.grid(row=8, column=1, sticky="ew", padx=6, pady=1)
        ent_out.bind("<FocusOut>", lambda _e: self._persist_settings())
        btn_out = ttk.Frame(parent, style="Card.TFrame")
        btn_out.grid(row=8, column=2, columnspan=2, sticky="e", pady=1)
        ttk.Button(btn_out, text="Browse...", command=self._pick_out_dir).pack(side="left", padx=(0, 4))
        ttk.Button(btn_out, text="Open Folder", command=self._open_out_dir).pack(side="left")

    def _build_glb_to_ani_tab(self, parent) -> None:
        ttk = self.ttk
        parent.columnconfigure(1, weight=1)

        row0 = ttk.Frame(parent, style="Card.TFrame")
        row0.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 3))
        ttk.Label(row0, text="Input:").pack(side="left", padx=(0, 5))
        ttk.Radiobutton(row0, text="Single .glb File", value="file",
                        variable=self.var_glb_mode).pack(side="left", padx=(0, 8))
        ttk.Radiobutton(row0, text="Batch Folder", value="folder",
                        variable=self.var_glb_mode).pack(side="left", padx=(0, 8))
        ttk.Checkbutton(row0, text="Recursive", variable=self.var_glb_recursive,
                        command=self._start_scan).pack(side="left", padx=(0, 14))
        ttk.Label(row0, text="Target FPS:").pack(side="left", padx=(0, 4))
        ent_fps = ttk.Entry(row0, textvariable=self.var_glb_fps, width=7)
        ent_fps.pack(side="left", padx=(0, 12))
        ent_fps.bind("<FocusOut>", lambda _e: self._persist_settings())
        ttk.Checkbutton(
            row0, text="Also write round-trip preview .glb",
            variable=self.var_glb_export_preview, command=self._persist_settings,
        ).pack(side="right")

        ttk.Label(parent, text="Source .glb / Folder:").grid(row=1, column=0, sticky="w", pady=1)
        ttk.Entry(parent, textvariable=self.var_glb_source).grid(row=1, column=1, sticky="ew", padx=6, pady=1)
        btn_gsrc = ttk.Frame(parent, style="Card.TFrame")
        btn_gsrc.grid(row=1, column=2, columnspan=2, sticky="e", pady=1)
        ttk.Button(btn_gsrc, text="Browse...", command=self._pick_glb_source).pack(side="left", padx=(0, 4))
        ttk.Button(btn_gsrc, text="Rescan", command=self._start_scan).pack(side="left")

        ttk.Label(parent, text="Target Retail PC .amdl (required):").grid(row=2, column=0, sticky="w", pady=1)
        ent_gdst = ttk.Entry(parent, textvariable=self.var_glb_dst_amdl)
        ent_gdst.grid(row=2, column=1, sticky="ew", padx=6, pady=1)
        ent_gdst.bind("<FocusOut>", lambda _e: self._on_glb_dst_amdl_edited())
        ttk.Button(parent, text="Browse...", command=self._pick_glb_dst_amdl).grid(row=2, column=2, columnspan=2, sticky="e", pady=1)
        self.lbl_glb_dst_amdl = ttk.Label(
            parent, text="Select the target Retail PC v0.67 .amdl skeleton.", style="Muted.TLabel")
        self.lbl_glb_dst_amdl.grid(row=3, column=1, columnspan=3, sticky="w", padx=6, pady=(0, 2))

        ttk.Label(parent, text="Donor PC .ani (optional):").grid(row=4, column=0, sticky="w", pady=1)
        ent_gdon = ttk.Entry(parent, textvariable=self.var_glb_donor_ani)
        ent_gdon.grid(row=4, column=1, sticky="ew", padx=6, pady=1)
        ent_gdon.bind("<FocusOut>", lambda _e: self._on_glb_donor_ani_edited())
        btn_don = ttk.Frame(parent, style="Card.TFrame")
        btn_don.grid(row=4, column=2, columnspan=2, sticky="e", pady=1)
        ttk.Button(btn_don, text="Browse...", command=self._pick_glb_donor_ani).pack(side="left", padx=(0, 4))
        ttk.Button(btn_don, text="Clear", command=self._clear_glb_donor_ani).pack(side="left")
        self.lbl_glb_donor_ani = ttk.Label(
            parent,
            text="Optional — leave blank for clean donor-free v0.67 synthesis, or set donor to inherit triggers/CUD/flags.",
            style="Muted.TLabel",
        )
        self.lbl_glb_donor_ani.grid(row=5, column=1, columnspan=3, sticky="w", padx=6, pady=(0, 2))

        ttk.Label(parent, text="Preview Mesh .gmdl (optional):").grid(row=6, column=0, sticky="w", pady=1)
        ent_gmdl2 = ttk.Entry(parent, textvariable=self.var_gmdl)
        ent_gmdl2.grid(row=6, column=1, sticky="ew", padx=6, pady=1)
        ent_gmdl2.bind("<FocusOut>", lambda _e: self._on_gmdl_edited())
        btn_gmdl2 = ttk.Frame(parent, style="Card.TFrame")
        btn_gmdl2.grid(row=6, column=2, columnspan=2, sticky="e", pady=1)
        ttk.Button(btn_gmdl2, text="Browse...", command=self._pick_gmdl).pack(side="left", padx=(0, 4))
        ttk.Button(btn_gmdl2, text="Clear", command=self._clear_gmdl).pack(side="left")
        self.lbl_gmdl_glb = ttk.Label(
            parent,
            text="Optional — used only if 'Also write round-trip preview .glb' is checked.",
            style="Muted.TLabel",
        )
        self.lbl_gmdl_glb.grid(row=7, column=1, columnspan=3, sticky="w", padx=6, pady=(0, 2))

        ttk.Label(parent, text="Output Folder (.ani):").grid(row=8, column=0, sticky="w", pady=1)
        ent_gout = ttk.Entry(parent, textvariable=self.var_glb_out_dir)
        ent_gout.grid(row=8, column=1, sticky="ew", padx=6, pady=1)
        ent_gout.bind("<FocusOut>", lambda _e: self._persist_settings())
        btn_gout = ttk.Frame(parent, style="Card.TFrame")
        btn_gout.grid(row=8, column=2, columnspan=2, sticky="e", pady=1)
        ttk.Button(btn_gout, text="Browse...", command=self._pick_glb_out_dir).pack(side="left", padx=(0, 4))
        ttk.Button(btn_gout, text="Open Folder", command=self._open_out_dir).pack(side="left")

    # ---- Helpers -----------------------------------------------------------

    def _log(self, msg: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", msg + "\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _profile_key(self) -> str:
        return PROFILE_DISPLAY_TO_KEY.get(self.var_profile.get(), "auto")

    def _parsed_glb_fps(self) -> float:
        try:
            val = float(self.var_glb_fps.get().strip())
            if val > 0.0:
                return val
        except ValueError:
            pass
        return 30.0

    def _active_source_path(self) -> str:
        if self.direction == "glb_to_ani":
            return self.var_glb_source.get().strip()
        return self.var_ani_source.get().strip()

    def _active_out_dir(self) -> str:
        if self.direction == "glb_to_ani":
            return self.var_glb_out_dir.get().strip()
        return self.var_out_dir.get().strip()

    def _apply_direction_ui(self) -> None:
        if self.direction == "glb_to_ani":
            self.tree.heading("clip", text="Source .glb / Animation")
            self.tree.heading("version", text="Format")
            self.btn_convert_all.configure(text="Compile All to .ani")
            self.btn_convert_sel.configure(text="Compile Selected")
        else:
            self.tree.heading("clip", text="Clip / Pack Entry")
            self.tree.heading("version", text="Build / Version")
            self.btn_convert_all.configure(text="Convert All")
            self.btn_convert_sel.configure(text="Convert Selected")

    def _on_tab_changed(self, _event=None) -> None:
        idx = self.mode_notebook.index("current")
        new_dir = "glb_to_ani" if idx == 1 else "ani_to_glb"
        if new_dir == self.direction:
            return
        self.direction = new_dir
        self._apply_direction_ui()
        self._persist_settings()
        self.entries = []
        self.converted_outputs.clear()
        self._populate_tree()
        if self._active_source_path() and Path(self._active_source_path()).exists():
            self._start_scan()
        else:
            self.var_progress_text.set(
                "Idle — select a .glb file/folder and target PC .amdl."
                if self.direction == "glb_to_ani"
                else "Idle — select a source .amdl and .ani / .pka folder."
            )

    def _persist_settings(self) -> None:
        self.config.update({
            "direction": self.direction,
            "noesis_path": self.var_noesis.get().strip(),
            "auto_open_noesis": bool(self.var_auto_open.get()),
            "build_profile": self._profile_key(),
            "recursive": bool(self.var_recursive.get()),
            "also_export_pc_ani": bool(self.var_also_ani.get()),
            "last_src_amdl": self.var_src_amdl.get().strip(),
            "last_dst_amdl": self.var_dst_amdl.get().strip(),
            "last_gmdl": self.var_gmdl.get().strip(),
            "last_ani_source": self.var_ani_source.get().strip(),
            "last_out_dir": self.var_out_dir.get().strip(),
            "source_mode": self.var_src_mode.get(),
            "glb_source_mode": self.var_glb_mode.get(),
            "last_glb_source": self.var_glb_source.get().strip(),
            "last_glb_dst_amdl": self.var_glb_dst_amdl.get().strip(),
            "last_glb_donor_ani": self.var_glb_donor_ani.get().strip(),
            "last_glb_out_dir": self.var_glb_out_dir.get().strip(),
            "glb_fps": self._parsed_glb_fps(),
            "glb_recursive": bool(self.var_glb_recursive.get()),
            "glb_export_preview": bool(self.var_glb_export_preview.get()),
        })
        try:
            save_config(self.config, self.config_path)
        except OSError:
            pass

    def _refresh_noesis_status(self) -> None:
        ok, msg = validate_noesis_executable(self.var_noesis.get().strip())
        if ok:
            self.lbl_noesis_status.configure(
                text=f"Noesis ready ({self.var_noesis.get().strip()})", style="Ok.TLabel")
        else:
            self.lbl_noesis_status.configure(
                text=f"{msg} Click 'Get Noesis' to download from richwhitehouse.com.",
                style="Warn.TLabel",
            )

    def _on_noesis_edited(self) -> None:
        self._refresh_noesis_status()
        self._persist_settings()

    def _on_profile_changed(self) -> None:
        self._persist_settings()
        if self.var_src_amdl.get().strip() and Path(self.var_src_amdl.get().strip()).is_file():
            self._inspect_src_amdl()

    # ---- File pickers & inspectors -----------------------------------------

    def _pick_src_amdl(self) -> None:
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title="Select Source .amdl Skeleton",
            filetypes=[("FFXV Animation Model", "*.amdl"), ("All Files", "*.*")],
        )
        if path:
            self.var_src_amdl.set(path)
            self._inspect_src_amdl()
            self._persist_settings()

    def _on_src_amdl_edited(self) -> None:
        key = (self.var_src_amdl.get().strip(), self._profile_key())
        if key != self._src_amdl_cache_key:
            self._inspect_src_amdl()
            self._persist_settings()

    def _on_dst_amdl_edited(self) -> None:
        if self.var_dst_amdl.get().strip() != self._dst_amdl_cache_path:
            self._inspect_dst_amdl()
            self._persist_settings()

    def _on_gmdl_edited(self) -> None:
        if self.var_gmdl.get().strip() != self._gmdl_cache_path:
            self._inspect_gmdl()
            self._persist_settings()

    def _on_glb_dst_amdl_edited(self) -> None:
        if self.var_glb_dst_amdl.get().strip() != self._glb_dst_amdl_cache_path:
            self._inspect_glb_dst_amdl()
            self._persist_settings()

    def _on_glb_donor_ani_edited(self) -> None:
        if self.var_glb_donor_ani.get().strip() != self._glb_donor_cache_path:
            self._inspect_glb_donor_ani()
            self._persist_settings()

    def _inspect_src_amdl(self) -> None:
        p = self.var_src_amdl.get().strip()
        prof = self._profile_key()
        if not p:
            self._src_amdl_cache = None
            self._src_amdl_cache_key = None
            self.lbl_src_amdl.configure(text="No source skeleton loaded.", style="Muted.TLabel")
            return
        try:
            skel, summary = format_amdl_summary(p, build_profile=prof)
            self._src_amdl_cache = skel
            self._src_amdl_cache_key = (p, prof)
            self.lbl_src_amdl.configure(text=summary, style="Ok.TLabel")
            self._log(f"[AMDL] Source: {Path(p).name} -> {summary}")
        except Exception as exc:  # noqa: BLE001
            self._src_amdl_cache = None
            self._src_amdl_cache_key = None
            self.lbl_src_amdl.configure(text=f"Error: {exc}", style="Err.TLabel")
            self._log(f"[ERROR] Source .amdl failed: {exc}")

    def _pick_dst_amdl(self) -> None:
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title="Select Target Retail PC .amdl Skeleton (Optional)",
            filetypes=[("FFXV Animation Model", "*.amdl"), ("All Files", "*.*")],
        )
        if path:
            self.var_dst_amdl.set(path)
            self._inspect_dst_amdl()
            self._persist_settings()

    def _clear_dst_amdl(self) -> None:
        self.var_dst_amdl.set("")
        self._dst_amdl_cache = None
        self._dst_amdl_cache_path = ""
        self.lbl_dst_amdl.configure(
            text="Optional — leave blank for native preview, or set PC .amdl to retarget.",
            style="Muted.TLabel",
        )
        self._persist_settings()

    def _inspect_dst_amdl(self) -> None:
        p = self.var_dst_amdl.get().strip()
        if not p:
            self._clear_dst_amdl()
            return
        try:
            skel, summary = format_amdl_summary(p, build_profile="auto")
            self._dst_amdl_cache = skel
            self._dst_amdl_cache_path = p
            self.lbl_dst_amdl.configure(text=f"Retarget -> {summary}", style="Ok.TLabel")
            self._log(f"[AMDL] Target: {Path(p).name} -> {summary}")
        except Exception as exc:  # noqa: BLE001
            self._dst_amdl_cache = None
            self._dst_amdl_cache_path = ""
            self.lbl_dst_amdl.configure(text=f"Error: {exc}", style="Err.TLabel")
            self._log(f"[ERROR] Target .amdl failed: {exc}")

    def _pick_gmdl(self) -> None:
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title="Select Optional Character Mesh (.gmdl.gfxbin)",
            filetypes=[("FFXV Model", "*.gmdl.gfxbin;*.gmdl"), ("All Files", "*.*")],
        )
        if path:
            self.var_gmdl.set(path)
            self._inspect_gmdl()
            self._persist_settings()

    def _clear_gmdl(self) -> None:
        self.var_gmdl.set("")
        self._gmdl_cache = None
        self._gmdl_cache_path = ""
        self.lbl_gmdl.configure(
            text="Optional — exports a self-contained Skinned .glb (auto-reads companion .gpubin).",
            style="Muted.TLabel",
        )
        self.lbl_gmdl_glb.configure(
            text="Optional — used only if 'Also write round-trip preview .glb' is checked.",
            style="Muted.TLabel",
        )
        self._persist_settings()

    def _inspect_gmdl(self) -> None:
        p = self.var_gmdl.get().strip()
        if not p:
            self._clear_gmdl()
            return
        try:
            cache, summary = format_gmdl_summary(p)
            self._gmdl_cache = cache
            self._gmdl_cache_path = p
            self.lbl_gmdl.configure(text=f"Skinned GLB -> {summary}", style="Ok.TLabel")
            self.lbl_gmdl_glb.configure(text=f"Preview Mesh -> {summary}", style="Ok.TLabel")
            self._log(f"[GMDL] Mesh: {summary}")
        except Exception as exc:  # noqa: BLE001
            self._gmdl_cache = None
            self._gmdl_cache_path = ""
            self.lbl_gmdl.configure(text=f"Error: {exc}", style="Err.TLabel")
            self.lbl_gmdl_glb.configure(text=f"Error: {exc}", style="Err.TLabel")
            self._log(f"[ERROR] Mesh .gmdl failed: {exc}")

    def _pick_ani_source(self) -> None:
        from tkinter import filedialog
        if self.var_src_mode.get() == "file":
            path = filedialog.askopenfilename(
                title="Select .ani Clip or .pka Animation Pack",
                filetypes=[
                    ("FFXV Animations", "*.ani;*.pka"),
                    ("Animation Clip", "*.ani"),
                    ("Animation Package", "*.pka"),
                    ("All Files", "*.*"),
                ],
            )
        else:
            path = filedialog.askdirectory(title="Select Animation Folder (.ani / .pka)")
        if path:
            self.var_ani_source.set(path)
            if not self.var_out_dir.get().strip():
                p = Path(path)
                default_out = (p.parent if p.is_file() else p) / "glb_out"
                self.var_out_dir.set(str(default_out))
            self._persist_settings()
            self._start_scan()

    def _pick_glb_source(self) -> None:
        from tkinter import filedialog
        if self.var_glb_mode.get() == "file":
            path = filedialog.askopenfilename(
                title="Select glTF 2.0 Animation (.glb)",
                filetypes=[("glTF Binary", "*.glb"), ("All Files", "*.*")],
            )
        else:
            path = filedialog.askdirectory(title="Select Folder of .glb Animations")
        if path:
            self.var_glb_source.set(path)
            if not self.var_glb_out_dir.get().strip():
                p = Path(path)
                default_out = (p.parent if p.is_file() else p) / "ani_out"
                self.var_glb_out_dir.set(str(default_out))
            self._persist_settings()
            self._start_scan()

    def _pick_glb_dst_amdl(self) -> None:
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title="Select Target Retail PC .amdl Skeleton (Required)",
            filetypes=[("FFXV Animation Model", "*.amdl"), ("All Files", "*.*")],
        )
        if path:
            self.var_glb_dst_amdl.set(path)
            self._inspect_glb_dst_amdl()
            self._persist_settings()

    def _inspect_glb_dst_amdl(self) -> None:
        p = self.var_glb_dst_amdl.get().strip()
        if not p:
            self._glb_dst_amdl_cache = None
            self._glb_dst_amdl_cache_path = ""
            self.lbl_glb_dst_amdl.configure(
                text="Select the target Retail PC v0.67 .amdl skeleton.", style="Muted.TLabel")
            return
        try:
            skel, summary = format_amdl_summary(p, build_profile="auto")
            self._glb_dst_amdl_cache = skel
            self._glb_dst_amdl_cache_path = p
            style = "Ok.TLabel" if skel.get("platform") == "pc" else "Warn.TLabel"
            note = "" if skel.get("platform") == "pc" else " (Warning: non-PC skeleton)"
            self.lbl_glb_dst_amdl.configure(text=f"Target -> {summary}{note}", style=style)
            self._log(f"[AMDL] GLB Target: {Path(p).name} -> {summary}")
        except Exception as exc:  # noqa: BLE001
            self._glb_dst_amdl_cache = None
            self._glb_dst_amdl_cache_path = ""
            self.lbl_glb_dst_amdl.configure(text=f"Error: {exc}", style="Err.TLabel")
            self._log(f"[ERROR] Target PC .amdl failed: {exc}")

    def _pick_glb_donor_ani(self) -> None:
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title="Select Optional Donor Retail PC .ani",
            filetypes=[("FFXV Animation Clip", "*.ani"), ("All Files", "*.*")],
        )
        if path:
            self.var_glb_donor_ani.set(path)
            self._inspect_glb_donor_ani()
            self._persist_settings()

    def _clear_glb_donor_ani(self) -> None:
        self.var_glb_donor_ani.set("")
        self._glb_donor_bytes = None
        self._glb_donor_cache_path = ""
        self.lbl_glb_donor_ani.configure(
            text="Optional — leave blank for clean donor-free v0.67 synthesis, or set donor to inherit triggers/CUD/flags.",
            style="Muted.TLabel",
        )
        self._persist_settings()

    def _inspect_glb_donor_ani(self) -> None:
        p = self.var_glb_donor_ani.get().strip()
        if not p:
            self._clear_glb_donor_ani()
            return
        try:
            raw, summary = format_donor_ani_summary(p)
            meta = A.detect_ani_build_profile(raw)
            self._glb_donor_bytes = raw
            self._glb_donor_cache_path = p
            is_pc = meta.get("profile") == "retail_pc"
            style = "Ok.TLabel" if is_pc else "Warn.TLabel"
            note = "" if is_pc else " (non-PC donor: output version forced to PC v0.67)"
            self.lbl_glb_donor_ani.configure(text=f"Donor -> {summary}{note}", style=style)
            self._log(f"[DONOR] {summary}{note}")
        except Exception as exc:  # noqa: BLE001
            self._glb_donor_bytes = None
            self._glb_donor_cache_path = ""
            self.lbl_glb_donor_ani.configure(text=f"Error: {exc}", style="Err.TLabel")
            self._log(f"[ERROR] Donor .ani failed: {exc}")

    def _pick_out_dir(self) -> None:
        from tkinter import filedialog
        path = filedialog.askdirectory(title="Select Output Folder")
        if path:
            self.var_out_dir.set(path)
            self._persist_settings()

    def _pick_glb_out_dir(self) -> None:
        from tkinter import filedialog
        path = filedialog.askdirectory(title="Select Output Folder (.ani)")
        if path:
            self.var_glb_out_dir.set(path)
            self._persist_settings()

    def _open_out_dir(self) -> None:
        from tkinter import messagebox
        out = self._active_out_dir()
        if not out:
            messagebox.showinfo(APP_TITLE, "Please choose an output folder first.")
            return
        p = Path(out)
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(p))  # type: ignore[attr-defined]
        except AttributeError:
            subprocess.Popen(["explorer", str(p)])

    def _pick_noesis(self) -> None:
        from tkinter import filedialog, messagebox
        path = filedialog.askopenfilename(
            title="Locate Noesis.exe or Noesis64.exe",
            filetypes=[("Noesis Executable", "Noesis64.exe;Noesis.exe"), ("Executables", "*.exe")],
        )
        if not path:
            return
        ok, msg = validate_noesis_executable(path)
        if not ok:
            messagebox.showwarning(APP_TITLE, msg)
            return
        self.var_noesis.set(path)
        self._refresh_noesis_status()
        self._persist_settings()

    def _autoscan_noesis(self) -> None:
        found = find_noesis_executable()
        if found is not None:
            self.var_noesis.set(str(found))
            self._refresh_noesis_status()
            self._persist_settings()
            self._log(f"[NOESIS] Auto-detected: {found}")
        else:
            self._refresh_noesis_status()
            self._log("[NOESIS] Not found on PATH or standard folders. Use 'Get Noesis' or Browse.")

    # ---- Scanning & Treeview -----------------------------------------------

    def _start_scan(self) -> None:
        src = self._active_source_path()
        if not src or not Path(src).exists():
            self.entries = []
            self._populate_tree()
            return
        if self._worker_thread and self._worker_thread.is_alive():
            return
        self._cancel_event.clear()
        direction = self.direction
        self.var_progress_text.set(
            "Scanning .glb files..." if direction == "glb_to_ani" else "Scanning animation files..."
        )
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        recursive = bool(
            self.var_glb_recursive.get() if direction == "glb_to_ani" else self.var_recursive.get()
        )
        fps = self._parsed_glb_fps()

        def _scan_worker():
            if direction == "glb_to_ani":
                items = scan_glb_sources(src, recursive=recursive, fps=fps, cancel_event=self._cancel_event)
            else:
                items = scan_ani_sources(src, recursive=recursive, cancel_event=self._cancel_event)
            self._ui_queue.put(("scan_done", (direction, src, items)))

        self._scan_thread = threading.Thread(target=_scan_worker, daemon=True)
        self._scan_thread.start()

    def _populate_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.row_to_entry_idx.clear()
        self.entry_to_row_id.clear()
        flt = self.var_filter.get().strip().lower()
        shown = 0
        for idx, item in enumerate(self.entries):
            disp = item.get("displayName", item.get("clipName", ""))
            if flt and flt not in disp.lower() and flt not in str(item.get("profile", "")).lower():
                continue
            badge = PROFILE_SHORT_BADGE.get(item.get("profile", ""), "?")
            if item.get("isGlb"):
                ver_str = f"glTF {item.get('channelCount', 0)}ch" if not item.get("error") else "Error"
            else:
                ver_str = f"{badge} v{item.get('version', 0.0):.2f}" if item.get("version") else "Error"
            frames_str = str(item.get("frameCount", 0)) if not item.get("error") else "-"
            dur_str = f"{item.get('durationSeconds', 0.0):.2f}" if not item.get("error") else "-"
            status = item.get("_status") or ("Invalid" if item.get("error") else "Ready")
            iid = self.tree.insert("", "end", values=(disp, ver_str, frames_str, dur_str, status))
            self.row_to_entry_idx[iid] = idx
            self.entry_to_row_id[idx] = iid
            shown += 1
        total = len(self.entries)
        self.lbl_clip_count.configure(
            text=f"{shown} / {total} clips" if flt else f"{total} clips")

    def _select_all_rows(self) -> None:
        self.tree.selection_set(self.tree.get_children())

    def _clear_selection(self) -> None:
        self.tree.selection_remove(self.tree.selection())

    # ---- Threaded conversion -----------------------------------------------

    def _set_busy(self, busy: bool) -> None:
        state_idle = "disabled" if busy else "normal"
        self.btn_convert_all.configure(state=state_idle)
        self.btn_convert_sel.configure(state=state_idle)
        self.btn_cancel.configure(state="normal" if busy else "disabled")
        self.mode_notebook.tab(0, state=state_idle)
        self.mode_notebook.tab(1, state=state_idle)

    def _cancel_work(self) -> None:
        self._cancel_event.set()
        self.var_progress_text.set("Cancelling...")
        self._log("[CANCEL] Cancellation requested — finishing active clip...")

    def _start_conversion(self, *, selected_only: bool) -> None:
        if self.direction == "glb_to_ani":
            self._start_glb_to_ani_conversion(selected_only=selected_only)
        else:
            self._start_ani_to_glb_conversion(selected_only=selected_only)

    def _selected_indices(self, selected_only: bool) -> list[int]:
        from tkinter import messagebox
        if not self.entries:
            messagebox.showwarning(
                APP_TITLE,
                "No animation clips discovered. Select a source file or folder first.",
            )
            return []
        if selected_only:
            sel = self.tree.selection()
            if not sel:
                messagebox.showinfo(
                    APP_TITLE, "Select one or more clips in the list, or click Convert All.")
                return []
            return [self.row_to_entry_idx[iid] for iid in sel if iid in self.row_to_entry_idx]
        return [
            self.row_to_entry_idx[iid] for iid in self.tree.get_children()
            if iid in self.row_to_entry_idx
        ]

    def _start_ani_to_glb_conversion(self, *, selected_only: bool) -> None:
        from tkinter import messagebox

        src_amdl_str = self.var_src_amdl.get().strip()
        if not src_amdl_str or not Path(src_amdl_str).is_file():
            messagebox.showwarning(APP_TITLE, "Please select a valid source .amdl skeleton file.")
            return
        out_dir_str = self.var_out_dir.get().strip()
        if not out_dir_str:
            messagebox.showwarning(APP_TITLE, "Please select an output folder.")
            return
        indices = self._selected_indices(selected_only)
        if not indices:
            return

        dst_amdl_str = self.var_dst_amdl.get().strip() or None
        gmdl_str = self.var_gmdl.get().strip() or None
        profile = self._profile_key()
        also_ani = bool(self.var_also_ani.get() and dst_amdl_str)
        auto_open = bool(self.var_auto_open.get())
        self._persist_settings()

        if self._src_amdl_cache is None or self._src_amdl_cache_key != (src_amdl_str, profile):
            self._inspect_src_amdl()
            if self._src_amdl_cache is None:
                return
        if dst_amdl_str and (
            self._dst_amdl_cache is None or self._dst_amdl_cache_path != dst_amdl_str
        ):
            self._inspect_dst_amdl()
            if self._dst_amdl_cache is None:
                return
        if gmdl_str and (
            self._gmdl_cache is None or self._gmdl_cache_path != gmdl_str
        ):
            self._inspect_gmdl()
            if self._gmdl_cache is None:
                return

        self._cancel_event.clear()
        self._set_busy(True)
        self.progress.stop()
        self.progress.configure(mode="determinate", maximum=len(indices), value=0)
        self.var_progress_text.set(f"Converting 0 / {len(indices)}...")
        self._log(
            f"[START] .ani -> .glb: {len(indices)} clip(s) -> {out_dir_str} "
            f"(profile={profile}, retarget={'yes' if dst_amdl_str else 'no'}, "
            f"skinned={'yes' if gmdl_str else 'no'})"
        )

        src_cache = self._src_amdl_cache
        dst_cache = self._dst_amdl_cache if dst_amdl_str else None
        gmdl_cache = self._gmdl_cache if gmdl_str else None
        entries_snapshot = [(idx, dict(self.entries[idx])) for idx in indices]

        def _worker():
            pka_cache: dict[str, list[dict]] = {}
            ok_count = 0
            fail_count = 0
            first_glb = ""
            for done, (idx, entry) in enumerate(entries_snapshot, start=1):
                if self._cancel_event.is_set():
                    self._ui_queue.put(("cancelled", (ok_count, fail_count, len(entries_snapshot))))
                    return
                self._ui_queue.put(("item_start", (idx, done, len(entries_snapshot))))
                try:
                    res = convert_source_entry(
                        entry,
                        src_amdl_str,
                        out_dir_str,
                        target_amdl_path=dst_amdl_str,
                        gmdl_path=gmdl_str,
                        build_profile=profile,
                        also_export_pc_ani=also_ani,
                        src_amdl_cache=src_cache,
                        dst_amdl_cache=dst_cache,
                        gmdl_cache=gmdl_cache,
                        pka_blob_cache=pka_cache,
                    )
                    ok_count += 1
                    if not first_glb:
                        first_glb = res["glb"]
                    self._ui_queue.put(("item_ok_ani", (idx, done, len(entries_snapshot), res)))
                except Exception as exc:  # noqa: BLE001
                    fail_count += 1
                    self._ui_queue.put(("item_err", (idx, done, len(entries_snapshot), str(exc))))
            self._ui_queue.put(("done", (ok_count, fail_count, first_glb, auto_open)))

        self._worker_thread = threading.Thread(target=_worker, daemon=True)
        self._worker_thread.start()

    def _start_glb_to_ani_conversion(self, *, selected_only: bool) -> None:
        from tkinter import messagebox

        dst_amdl_str = self.var_glb_dst_amdl.get().strip()
        if not dst_amdl_str or not Path(dst_amdl_str).is_file():
            messagebox.showwarning(APP_TITLE, "Please select a valid target Retail PC .amdl skeleton.")
            return
        out_dir_str = self.var_glb_out_dir.get().strip()
        if not out_dir_str:
            messagebox.showwarning(APP_TITLE, "Please select an output folder for compiled .ani files.")
            return
        indices = self._selected_indices(selected_only)
        if not indices:
            return

        donor_str = self.var_glb_donor_ani.get().strip() or None
        gmdl_str = self.var_gmdl.get().strip() or None
        fps = self._parsed_glb_fps()
        export_preview = bool(self.var_glb_export_preview.get())
        auto_open = bool(self.var_auto_open.get())
        self._persist_settings()

        if (
            self._glb_dst_amdl_cache is None
            or self._glb_dst_amdl_cache_path != dst_amdl_str
        ):
            self._inspect_glb_dst_amdl()
            if self._glb_dst_amdl_cache is None:
                return
        if donor_str and (
            self._glb_donor_bytes is None
            or self._glb_donor_cache_path != donor_str
        ):
            self._inspect_glb_donor_ani()
            if self._glb_donor_bytes is None:
                return
        if export_preview and gmdl_str and (
            self._gmdl_cache is None or self._gmdl_cache_path != gmdl_str
        ):
            self._inspect_gmdl()
            if self._gmdl_cache is None:
                return

        self._cancel_event.clear()
        self._set_busy(True)
        self.progress.stop()
        self.progress.configure(mode="determinate", maximum=len(indices), value=0)
        self.var_progress_text.set(f"Compiling 0 / {len(indices)}...")
        self._log(
            f"[START] .glb -> Retail PC .ani: {len(indices)} clip(s) -> {out_dir_str} "
            f"(fps={fps:g}, donor={'yes' if donor_str else 'no'}, "
            f"preview={'yes' if export_preview else 'no'})"
        )
        char_name = Path(dst_amdl_str).stem
        if not has_noesis_amdl_ancestor(Path(out_dir_str) / "clip.ani", dst_amdl_str):
            self._log(
                f"[NOESIS TIP] Output folder is outside a '{char_name}\\{char_name}.amdl' tree. "
                f"To load compiled .ani clips directly in Noesis onto a .gmdl.gfxbin, place them "
                f"under ...\\{char_name}\\anim\\... (alongside {char_name}\\{char_name}.amdl), "
                f"or check 'Also write round-trip preview .glb'."
            )

        dst_cache = self._glb_dst_amdl_cache
        donor_bytes = self._glb_donor_bytes if donor_str else None
        gmdl_cache = self._gmdl_cache if (export_preview and gmdl_str) else None
        entries_snapshot = [(idx, dict(self.entries[idx])) for idx in indices]

        def _worker():
            ok_count = 0
            fail_count = 0
            first_glb = ""
            for done, (idx, entry) in enumerate(entries_snapshot, start=1):
                if self._cancel_event.is_set():
                    self._ui_queue.put(("cancelled", (ok_count, fail_count, len(entries_snapshot))))
                    return
                self._ui_queue.put(("item_start", (idx, done, len(entries_snapshot))))
                try:
                    res = convert_glb_source_entry(
                        entry,
                        dst_amdl_str,
                        out_dir_str,
                        donor_ani_bytes=donor_bytes,
                        fps=fps,
                        export_preview_glb=export_preview,
                        gmdl_path=gmdl_str if export_preview else None,
                        dst_amdl_cache=dst_cache,
                        gmdl_cache=gmdl_cache,
                    )
                    ok_count += 1
                    if not first_glb:
                        first_glb = res["previewGlb"] or res["sourceGlb"]
                    self._ui_queue.put(("item_ok_glb", (idx, done, len(entries_snapshot), res)))
                except Exception as exc:  # noqa: BLE001
                    fail_count += 1
                    self._ui_queue.put(("item_err", (idx, done, len(entries_snapshot), str(exc))))
            self._ui_queue.put(("done", (ok_count, fail_count, first_glb, auto_open)))

        self._worker_thread = threading.Thread(target=_worker, daemon=True)
        self._worker_thread.start()

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "scan_done":
                    direction, src, items = payload
                    self.progress.stop()
                    self.progress.configure(mode="determinate", value=0)
                    if direction != self.direction:
                        continue
                    self.entries = items
                    self.converted_outputs.clear()
                    self._populate_tree()
                    self.var_progress_text.set(f"Ready — {len(self.entries)} clip(s) discovered.")
                    self._log(f"[SCAN] Discovered {len(self.entries)} clip(s) from {src}")
                elif kind == "item_start":
                    idx, done, total = payload
                    self._update_row_status(idx, "Working...")
                    self.var_progress_text.set(f"Processing {done - 1} / {total}...")
                elif kind == "item_ok_ani":
                    idx, done, total, res = payload
                    self.converted_outputs[idx] = res["glb"]
                    self.last_converted_glb = res["glb"]
                    tag = "OK (skinned)" if res["skinned"] else "OK"
                    if res.get("ani"):
                        tag += " + .ani"
                    self._update_row_status(idx, tag)
                    self.progress.configure(value=done)
                    self.var_progress_text.set(f"Converting {done} / {total}...")
                    self._log(
                        f"  [OK] {self.entries[idx]['displayName']} -> {Path(res['glb']).name} "
                        f"({res['frames']}f, {res['channels']} ch, {res['mode']})"
                    )
                elif kind == "item_ok_glb":
                    idx, done, total, res = payload
                    self.converted_outputs[idx] = res["previewGlb"] or res["sourceGlb"]
                    self.last_converted_glb = self.converted_outputs[idx]
                    tag = f"OK ({res['animatedParts']}a+{res['constantParts']}c)"
                    if res["previewGlb"]:
                        tag += " + .glb"
                    self._update_row_status(idx, tag)
                    self.progress.configure(value=done)
                    self.var_progress_text.set(f"Compiling {done} / {total}...")
                    unmatched_note = ""
                    if res["unmatchedAnimatedNodes"]:
                        unmatched_note = (
                            f", unmatched animated nodes={len(res['unmatchedAnimatedNodes'])}"
                        )
                    self._log(
                        f"  [OK] {self.entries[idx]['displayName']} -> {Path(res['ani']).name} "
                        f"({res['frames']}f, {res['animatedParts']} anim, "
                        f"{res['constantParts']} const, {res['headerSource']}{unmatched_note})"
                    )
                elif kind == "item_err":
                    idx, done, total, err = payload
                    self._update_row_status(idx, f"Error: {err[:48]}")
                    self.progress.configure(value=done)
                    self.var_progress_text.set(f"Processing {done} / {total}...")
                    self._log(f"  [FAIL] {self.entries[idx]['displayName']}: {err}")
                elif kind == "cancelled":
                    ok_c, fail_c, total = payload
                    self._set_busy(False)
                    self.var_progress_text.set(f"Cancelled ({ok_c} OK, {fail_c} failed of {total}).")
                    self._log(f"[CANCELLED] Completed {ok_c}, failed {fail_c} before cancel.")
                elif kind == "done":
                    ok_c, fail_c, first_glb, auto_open = payload
                    self._set_busy(False)
                    self.var_progress_text.set(f"Done — {ok_c} succeeded, {fail_c} failed.")
                    self._log(f"[DONE] {ok_c} succeeded, {fail_c} failed.")
                    if auto_open and first_glb:
                        self._open_glb_in_noesis(first_glb)
        except queue.Empty:
            pass
        self.root.after(60, self._poll_queue)

    def _update_row_status(self, idx: int, status: str) -> None:
        if 0 <= idx < len(self.entries):
            self.entries[idx]["_status"] = status
        iid = self.entry_to_row_id.get(idx)
        if iid and self.tree.exists(iid):
            vals = list(self.tree.item(iid, "values"))
            if len(vals) >= 5:
                vals[4] = status
                self.tree.item(iid, values=vals)

    # ---- Noesis preview hooks ----------------------------------------------

    def _open_glb_in_noesis(self, glb_path: str) -> None:
        from tkinter import messagebox
        exe = self.var_noesis.get().strip()
        ok, msg = validate_noesis_executable(exe)
        if not ok:
            if messagebox.askyesno(
                APP_TITLE,
                f"{msg}\n\nOpen Rich Whitehouse's official Noesis download page?",
            ):
                webbrowser.open(NOESIS_DOWNLOAD_URL)
            return
        try:
            launch_in_noesis(exe, glb_path)
            self._log(f"[NOESIS] Launched: {Path(exe).name} \"{glb_path}\"")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(APP_TITLE, f"Failed to launch Noesis:\n{exc}")

    def _resolve_preview_glb_for_row(self, idx: int) -> str:
        if idx in self.converted_outputs:
            return self.converted_outputs[idx]
        if 0 <= idx < len(self.entries) and self.entries[idx].get("isGlb"):
            src = self.entries[idx].get("sourcePath", "")
            if src and Path(src).is_file():
                return src
        return ""

    def _preview_selected_in_noesis(self) -> None:
        from tkinter import messagebox
        sel = self.tree.selection()
        target_glb = ""
        for iid in sel:
            idx = self.row_to_entry_idx.get(iid)
            if idx is not None:
                cand = self._resolve_preview_glb_for_row(idx)
                if cand:
                    target_glb = cand
                    break
        if not target_glb:
            target_glb = self.last_converted_glb
        if not target_glb and self.direction == "glb_to_ani" and self.entries:
            target_glb = self._resolve_preview_glb_for_row(0)
        if not target_glb:
            messagebox.showinfo(
                APP_TITLE,
                "Convert a clip (or select a .glb row) first, then click 'Preview in Noesis'.",
            )
            return
        self._open_glb_in_noesis(target_glb)

    def _on_tree_double_click(self, _event) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        idx = self.row_to_entry_idx.get(sel[0])
        if idx is None:
            return
        target = self._resolve_preview_glb_for_row(idx)
        if target:
            self._open_glb_in_noesis(target)

    def _on_close(self) -> None:
        self._cancel_event.set()
        self._persist_settings()
        self.root.destroy()


def run_self_test() -> int:
    """Headless import & API smoke test for verifying the compiled standalone `.exe`."""
    import tkinter  # noqa: F401
    from tkinter import ttk  # noqa: F401

    required_ani = (
        "parse_amdl_skeleton",
        "parse_ps4_or_demo_ani",
        "parse_glb_animation",
        "convert_ani_to_target_amdl",
        "convert_glb_to_pc_ani",
        "convert_ps4_ani_to_glb",
        "export_converted_ani_preview_glb",
        "export_skinned_ani_glb",
    )
    for attr in required_ani:
        if not callable(getattr(A, attr, None)):
            raise RuntimeError(f"ani_cross_build missing {attr}")
    for attr in ("parse_gmdl", "export_gltf", "validate_gltf_structure"):
        if not callable(getattr(G, attr, None)):
            raise RuntimeError(f"gmdl_to_gltf missing {attr}")
    # Quick codec sanity round-trip
    q = [0.0, 0.38268343, 0.0, 0.92387953]
    if A.quat_angle_deg(A.unpack_quat48(A.pack_quat48(q)), q) >= 0.05:
        raise RuntimeError("Quat_48 self-test failed")
    try:
        if sys.stdout is not None:
            print(f"SELF-TEST OK: FFXV_Ani_Converter {APP_VERSION}")
    except OSError:
        pass
    return 0


def main(argv=None) -> int:
    """Launch the standalone Tkinter GUI (or handle --version / --self-test)."""
    if argv is None:
        argv = sys.argv[1:]
    if "--self-test" in argv:
        return run_self_test()
    if "--version" in argv:
        try:
            if sys.stdout is not None:
                print(f"FFXV_Ani_Converter {APP_VERSION}")
        except OSError:
            pass
        return 0
    import tkinter as tk

    root = tk.Tk()
    StandaloneAniGuiApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
