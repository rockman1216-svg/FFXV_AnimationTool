"""Licensed-content guardrails for Direction B asset exports.

Every exported file carries a structured license_metadata block (glTF
asset.extras / JSON sidecar) and a LICENSE_WARNING.txt alongside the outputs,
clearly stating the assets originate from Square Enix's Final Fantasy XV and
require legal ownership; they cannot be redistributed commercially.
"""

from __future__ import annotations

import json
from pathlib import Path

LICENSOR = "Square Enix"
SOURCE_GAME = "Final Fantasy XV"
WARNING_FILENAME = "LICENSE_WARNING.txt"

WARNING_TEXT = f"""LICENSE WARNING -- FINAL FANTASY XV ASSETS
================================================

The assets exported alongside this file originate from {LICENSOR}'s
{SOURCE_GAME} (including the Luminous Engine .btex / .gmdl.gfxbin / .gmtl
.gfxbin / .amdl / .kdi source formats they were converted from).

  * You MUST legally own a copy of {SOURCE_GAME} to use these assets.
  * These assets CANNOT be redistributed commercially.
  * {LICENSOR} retains all rights; this export is for personal, non-commercial
    use (modding, study, fan projects) only, consistent with the terms of
    your copy of the game.

This warning is attached automatically by FFXVLE's licensed-content
guardrails (tools/assets/license_guardrails.py) and must not be removed
from any distribution of the exported files.
"""


def license_metadata() -> dict:
    """The structured license block attached to every export."""
    return {
        "licensor": LICENSOR,
        "source_game": SOURCE_GAME,
        "requires_legal_ownership": True,
        "commercial_redistribution_allowed": False,
        "usage": "personal, non-commercial (modding/study/fan projects)",
        "warning_file": WARNING_FILENAME,
    }


def attach_license(gltf: dict) -> dict:
    """Attach license metadata to a glTF document's asset.extras (in place)."""
    asset = gltf.setdefault("asset", {})
    extras = asset.setdefault("extras", {})
    if isinstance(extras, dict):
        extras["license_metadata"] = license_metadata()
    return gltf


def write_license_warning(out_dir) -> str:
    """Write LICENSE_WARNING.txt next to the exported files. Returns path."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / WARNING_FILENAME
    target.write_text(WARNING_TEXT, encoding="utf-8")
    return str(target)


def write_license_sidecar(out_dir, stem: str, metadata: dict | None = None) -> str:
    """Write a <stem>.license.json sidecar with the structured metadata."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / (
        "".join(ch if (ch.isalnum() or ch in "_-.") else "_"
                for ch in stem) + ".license.json")
    target.write_text(json.dumps(
        metadata or license_metadata(), indent=2, sort_keys=True),
        encoding="utf-8")
    return str(target)
