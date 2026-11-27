"""Direction B asset conversion package (Waves 1-3).

Wave 1: BTEX / GMTL / GMDL / AMDL / KDI parsing + glTF 2.0 export.
Wave 2: ANI / PKA / CCB / ACD / ANMGPH animation & camera parsers,
        SAB / MAB audio extraction, MSGBIN dialogue export, and
        cross-engine character prefab generation (Godot 4 / Unity 6-7 /
        UE 5.8).
Wave 3: world / terrain / collision / navmesh parsers (HEB, FOLGBIN,
        CLSN, NAV_*), Bonamik cloth-hair physics (BNM / BNMWND),
        Scaleform UI containers (SWFB + LISTB), weather presets (WTH2 /
        WTH2B), VFX containers, and auxiliary world/model binaries
        (CMDL / TPD / UDS).

Python stdlib only (zlib, struct, json, math). Every parser tracks the byte
ranges it consumes; anything a template does not describe is preserved as an
OpaqueRegion (offset + length + raw bytes) so unknown bytes are never silently
dropped (core decision #4). All exports carry the licensed-content
guardrails (license_guardrails.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class OpaqueRegion:
    """A byte range not described by the binary template, preserved verbatim."""

    offset: int
    length: int
    data: bytes = field(repr=False)

    def to_json(self) -> dict:
        return {
            "offset": self.offset,
            "length": self.length,
            "data_hex": self.data.hex(),
        }


class CoverageTracker:
    """Accumulates consumed [start, end) ranges and finds the gaps."""

    def __init__(self) -> None:
        self._ranges: list[tuple[int, int]] = []

    def add(self, start: int, length: int) -> None:
        if length <= 0:
            return
        self._ranges.append((start, start + length))

    def opaque_regions(self, data: bytes, max_data: int = 64) -> list[OpaqueRegion]:
        """Variant that slices the real bytes (needed since we hold the buffer)."""
        regions: list[OpaqueRegion] = []
        cursor = 0
        file_size = len(data)
        for start, end in sorted(self._ranges):
            start = max(start, 0)
            end = min(end, file_size)
            if start > cursor:
                regions.append(OpaqueRegion(
                    cursor, start - cursor, data[cursor:start][:max_data]))
            cursor = max(cursor, end)
        if cursor < file_size:
            regions.append(OpaqueRegion(
                cursor, file_size - cursor, data[cursor:][:max_data]))
        return regions


def align_up(value: int, alignment: int) -> int:
    if alignment <= 0:
        return value
    rem = value % alignment
    return value if rem == 0 else value + (alignment - rem)


__all__ = ["OpaqueRegion", "CoverageTracker", "align_up"]
