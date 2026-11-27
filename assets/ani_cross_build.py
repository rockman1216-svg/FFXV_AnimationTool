"""Cross-build `.ani` / `.amdl` converter (Episode Duscae & Platinum Demo PS4 -> Retail PC / `.glb`).

Everything here was derived from the on-disk bytes of ``FFXVLEBasis\\nh00_port``
(Episode Duscae PS4 v0.63/.amdl + v0.61/.ani inside ``.pka`` packs, retail PC
v0.67/.amdl + v0.67/.ani) and ``FFXVLEBasis\\nh16_port`` (Platinum Demo PS4
v0.63/.amdl + v0.66/.ani, retail PC v0.67/.amdl + v0.67/.ani), cross-checked
against the engine itself (``_readonly\\retail\\ffxv_s_pseudocode.c``):

* ``LmSimplePlaybackCache::UpdateCacheTime`` -- the per-frame key loop
* ``LmSimplePlaybackCache::SeedCacheForTimeZero`` -- ``seedFrame`` pre-frame-0 init
* ``LmAnimation::Load`` -- ``frameCount = int(duration * fps + 0.001) + 1``
* ``LmSCachedPartInfo::UpdateKeyTime``        -- the 4-bit "next key" nibble
* ``LmAnimCoreTypes::LmPackedQuat<48,short,3,1>::Unpack48`` -- rotation codec
* ``GetInterpolatedResultFromCache<...PackedKeyType<4>...>`` -- vector codec
* ``LmSkeletalAnimUtils::CompositeSkeletalPoseImpl`` -- ``LmPoseData`` bind pose
  vs ``LmSkeletalAnimInfo`` model-space/inverse-bind transforms

Verified facts this module relies on (see
``reports/nh16_platinum_to_pc_ani_lsd_audit.md`` for the full audit):

* ``LmSSingleAnimFrame`` layout::

      u8 numKeys[3];
      u8 onOffBits[((numKeys[1] << 8) + numKeys[2]) & 0xFFF];
      u8 currentKeyTimeBytes[((K & 1) + (K >> 1))];   // 4 bits per key, high first
      u8 align_pad;                                    // file offset aligned to 2 (0xFF)
      PackedKey packedKeys[K];                         // 6 bytes each here

  ``K = 16 * numKeys[0] + (numKeys[1] >> 4)`` and the *low nibble* of
  ``numKeys[1]`` is the high nibble of the onOffBits count.

* ``onOffBits`` is an alternating run/gap tiling of the clip's "cache parts"
  (the parts of one raw type, restarting with a run token for every raw type).
  Gap parts keep their previous key; they produce no key in the stream.

* Cache parts = ``mask[0] - mask[1]`` ordered by AMDL raw type then part bit,
  where ``mask[0]`` = animated + constant parts, ``mask[1]`` = constant parts
  stored in the ``constantData`` block (``[6B values][u16 raw-local indices]``),
  ``mask[2]`` = all keyable parts (including ``Scale_XSI_GS_Data`` on facial clips).
  One ``unpackConstants[]`` float (``decompressRangeScalar``) exists per cache
  type, followed by one per constant raw type, 8-byte aligned with ``0xFF``.

* ``currentKeyTimeBytes`` nibble = chunk-relative frame index of that part's
  next key (the chunk key frame at index 15 points into the next chunk; the final
  frame's nibbles equal ``frameCount % 16``).  Per ``SeedCacheForTimeZero`` and
  ``UpdateCacheTime``, ``seedFrame`` holds the frame-0 initial pose (nibbles 0),
  each key in ``frames[f]`` (``f < frameCount - 1``) stores the target pose at
  ``target_f = base + nibble``, and ``frames[frameCount - 1]`` repeats the final
  pose.  Frame 0, every chunk boundary ``15, 31, ...``, and the final frame are
  always full keyframes containing every cache part.

* ``Quat_48`` (``LmPackedQuat<48,short,3,1>``): 3 x u16; each word's top bit is
  an index-skip flag, the low 15 bits are ``v * (2.0 / 32767.0) - 1.0`` (values
  in ``[4799..27968]`` for the three smallest components); the omitted (largest)
  component is ``sign * sqrt(1 - a*a - b*b - c*c)`` and ``w`` is always returned
  >= 0.

* ``Vector3_48`` / ``Vector3_48_NoScale``: 3 x s16 scaled by
  ``decompressRangeScalar`` (no bias).  ``.ani`` translation keys are absolute
  local pose vectors in ``LmPoseData`` space (replacing bind translation).

* The PD and PC skeleton hierarchies are identical by name; PC inserts bones
  (header/face order differs), so key slots must be remapped by bone name.
  In ``LmPoseData`` (the true local bind pose for ``.ani`` playback), all 667
  common bones have exact identity ``(0, 0, 0, 1)`` bind rotations and identical
  local bind translations to ``8.4e-6 m`` (``SkeletalAnimInfo`` holds model-space
  rotations and inverse bind matrices, not local bind transforms).

Python stdlib only.  Nothing in ``animation_parsers.py`` / ``skeleton_parsers.py``
is modified: the legacy ``parse_ani`` assumes frame 0 starts right after the
header, which is false for every retail clip in scope (it reads the chunk
pointer array as a frame), so verification uses the parser in this module.
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import re
import struct
import sys
from pathlib import Path

if __package__ in (None, ""):      # allow `python tools/assets/ani_cross_build.py`
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "assets"

__all__ = [
    "AniCrossBuildError",
    "BUILD_PROFILES",
    "CHANNEL_NAMES",
    "RAW_TYPE_NAMES",
    "detect_amdl_build_profile",
    "detect_ani_build_profile",
    "is_pka_bytes",
    "extract_pka_anis",
    "inspect_ani_file",
    "inspect_glb_file",
    "parse_amdl_skeleton",
    "parse_ps4_or_demo_ani",
    "parse_glb_animation",
    "build_bone_remap",
    "convert_ani_to_target_amdl",
    "convert_glb_to_pc_ani",
    "convert_ps4_ani_to_glb",
    "export_amdl_bindpose_glb",
    "export_converted_ani_preview_glb",
    "export_skinned_ani_glb",
    "unpack_quat48",
    "pack_quat48",
    "unpack_vec3_48",
    "pack_vec3_48",
    "main",
]


class AniCrossBuildError(ValueError):
    """Raised when a `.ani` / `.amdl` byte stream cannot be interpreted."""


BUILD_PROFILES = ("auto", "episode_duscae", "platinum_demo", "retail_pc")


CHANNEL_NAMES = (
    "Sync_Rotation_Data", "Root_Rotation_Data", "Skeletal_Rotation_Data",
    "Rotation_Data", "Sync_Translation_Data", "Root_Translation_Data",
    "Skeletal_Translation_Data", "Scale_XSI_GS_Data", "Float_Data")

# LmERawType (amdl.bt / PS4 amdl.bt)
RAW_TYPE_NAMES = {
    0: "Quaternion", 1: "UncompressedVector3", 2: "Vector3_Range0",
    3: "Vector3_Range1", 4: "Vector3_Range2", 5: "Vector3_NoScale"}

# LmEPackedKeyType (ani.bt) -> bytes per packed key
PACKED_KEY_SIZES = {
    0: 5, 1: 6, 2: 6, 3: 16, 4: 6, 5: 6, 6: 16, 7: 16}
PACKED_KEY_TYPES = {
    0: "Quat_40", 1: "Quat_48", 2: "Quat_48_Deprecated", 3: "Quat_128",
    4: "Vector3_48", 5: "Vector3_48_NoScale", 6: "Vector3_128",
    7: "Vector3_128_NoScale"}
DEFAULT_PACKED_TYPE = {
    "Quaternion": 2, "UncompressedVector3": 7, "Vector3_Range0": 4,
    "Vector3_Range1": 4, "Vector3_Range2": 4, "Vector3_NoScale": 5}

# LmPackedQuat<48,short,3,1>::Unpack48 constants (cRangeSize48 = 2.0, cRangeOffset = 1.0)
# Verified across 1,435,906 real FFXV keys (EPD/PD/Retail PC): all 15-bit words sit in
# [4799..27968], matching [-1/sqrt(2), +1/sqrt(2)] quantised onto [-1.0, +1.0], and matching
# both retail engine InterpolateAllQuaternionCacheKeys<1,2> and Noesis64.exe to 0.04 deg.
QUAT48_SCALE = 2.0 / 32767.0
QUAT48_OFFSET = 1.0

# Vector3_48 range quantisation: the encoder maps max|component| to 31207 counts
RANGE_QUANT = 31207.0

PC_ANI_VERSION = 0.67


def _u32(b: bytes, o: int) -> int:
    return struct.unpack_from("<I", b, o)[0]


def _align(value: int, alignment: int) -> int:
    if alignment <= 1:
        return value
    rem = value % alignment
    return value if rem == 0 else value + (alignment - rem)


def _bits(block: list, limit: int | None = None) -> list:
    """Set-bit indices of a list of u64 words (part masks)."""
    out = []
    for i, word in enumerate(block):
        j = 0
        while word:
            if word & 1:
                idx = 64 * i + j
                if limit is not None and idx >= limit:
                    return out
                out.append(idx)
            word >>= 1
            j += 1
    return out


# ---------------------------------------------------------------------------
# .amdl skeleton reader (Windows v0.67 + PlayStation4 v0.63)
# ---------------------------------------------------------------------------

def _find_channel_table(b: bytes, pose_start: int) -> int:
    """Locate the 9 x 24-byte LmSDataChannelInfo table.

    The templates align it to an absolute multiple of 120 (Windows) or 280
    (PlayStation4), but PS4 v0.63 files (Episode Duscae & Platinum Demo) use
    neither, so the table is found by validating the channel fields against the
    bone-name table that follows it.  Supports large skeletons such as Retail PC
    ``nh00.amdl`` (1,967 animated / 2,442 named bones, 5,903 total parts).
    """
    for cand in range(pose_start + 48, min(len(b), pose_start + 48 + 8192), 8):
        if cand + 236 > len(b):
            return -1
        ok = True
        for i in range(9):
            entries, data_off, _info, mask_bit = struct.unpack_from(
                "<IIQI", b, cand + 24 * i)
            if entries > 65535 or data_off > (1 << 24) or mask_bit > 65535:
                ok = False
                break
        if not ok:
            continue
        names_off, names_count, layers, total = struct.unpack_from(
            "<QIII", b, cand + 216)
        if not (0 < names_count <= 32768 and 0 < total <= 65535 and layers <= 256):
            continue
        names_abs = pose_start + names_off
        if names_abs + 48 * names_count > len(b):
            continue
        head = b[names_abs:names_abs + 48 * min(names_count, 8)]
        if all(32 <= ch < 127 or ch == 0 for ch in head):
            return cand
    return -1


def _read_sai_pc(b: bytes, pa: int) -> dict:
    """Windows LmSkeletalAnimInfo: two u32 counts, four u16 starts, flat tables."""
    bone_count, bone_count_full = struct.unpack_from("<II", b, pa)
    bind_only, after_bonamik, kd_start, dummy = struct.unpack_from("<HHHH", b, pa + 8)
    p = pa + 16
    child_offsets = list(struct.unpack_from(f"<{bone_count}h", b, p))
    p += 2 * bone_count
    child_indices = list(struct.unpack_from(f"<{bone_count}h", b, p))
    p += 2 * bone_count
    parents = list(struct.unpack_from(f"<{bone_count_full}h", b, p))
    p += 2 * bone_count_full
    child_info_full = list(struct.unpack_from(f"<{bone_count_full}h", b, p))
    p += 2 * bone_count_full
    child_indices_full = list(struct.unpack_from(f"<{bone_count_full}h", b, p))
    p += 2 * bone_count_full
    bone_ids = list(struct.unpack_from(f"<{bone_count_full}I", b, p))
    p = _align(p + 4 * bone_count_full, 16)
    rotations = [list(struct.unpack_from("<4f", b, p + 16 * i)) for i in range(bone_count_full)]
    p += 16 * bone_count_full
    translations = [list(struct.unpack_from("<4f", b, p + 16 * i)) for i in range(bone_count_full)]
    p += 16 * bone_count_full
    matrices = [list(struct.unpack_from("<16f", b, p + 64 * i)) for i in range(bind_only)]
    p += 64 * bind_only
    return {
        "layout": "pc", "boneCount": bone_count,
        "boneCountFullSkeleton": bone_count_full, "boneCountBindOnly": bind_only,
        "afterBonamikStartIndex": after_bonamik, "kdBonesStartIndex": kd_start,
        "parentIndices": parents, "childIndexOffsets": child_offsets,
        "childIndices": child_indices, "childInfoOffsetFull": child_info_full,
        "childIndicesFull": child_indices_full, "boneIds": bone_ids,
        "rotations": rotations,
        "modelSpaceTranslations": [t[:3] for t in translations],
        "matrices": matrices, "end": p,
    }


def _read_sai_ps4(b: bytes, pa: int) -> dict:
    """PS4 v0.63 LmSkeletalAnimInfo.

    ``u32 boneCount; i16 parentIndices[bc]; i16 childInfoOffset[bc]`` (byte
    offsets relative to the table block, -1 = leaf) ``; u16 child runs`` (bit 15
    marks the last child of a run) ``; align16; u32 boneIds[bc]``; ``align16;
    float4x4 bind matrices[bc]`` (translation in the last row); ``float4 bind
    rotations[bc]``.  The next custom-data node starts exactly at ``end``.
    """
    bone_count, = struct.unpack_from("<I", b, pa)
    parents = list(struct.unpack_from(f"<{bone_count}h", b, pa + 4))
    table = pa + 4 + 2 * bone_count
    child_offsets = list(struct.unpack_from(f"<{bone_count}h", b, table))
    runs_end = pa + 4 + max(v for v in child_offsets if v >= 0)
    runs = list(struct.unpack_from(f"<{(runs_end - table) // 2}H", b, table))
    p = _align(runs_end, 16)
    bone_ids = list(struct.unpack_from(f"<{bone_count}I", b, p))
    p = _align(p + 4 * bone_count, 16)
    matrices = [list(struct.unpack_from("<16f", b, p + 64 * i)) for i in range(bone_count)]
    p += 64 * bone_count
    rotations = [list(struct.unpack_from("<4f", b, p + 16 * i)) for i in range(bone_count)]
    p += 16 * bone_count
    children: dict[int, list[int]] = {}
    for i in range(bone_count):
        if child_offsets[i] < 0:
            continue
        start = (child_offsets[i] - child_offsets[0]) // 2
        j = i + 1
        while j < bone_count and child_offsets[j] < 0:
            j += 1
        end = (child_offsets[j] - child_offsets[0]) // 2 if j < bone_count else len(runs)
        children[i] = [v & 0x7FFF for v in runs[start:end]]
    return {
        "layout": "ps4", "boneCount": bone_count,
        "boneCountFullSkeleton": bone_count, "boneCountBindOnly": bone_count,
        "afterBonamikStartIndex": 0, "kdBonesStartIndex": 0,
        "parentIndices": parents, "childIndexOffsets": child_offsets,
        "children": children, "boneIds": bone_ids, "rotations": rotations,
        "matrices": matrices, "end": p,
    }


def detect_amdl_build_profile(raw_bytes: bytes) -> dict:
    """Auto-detect ``episode_duscae``, ``platinum_demo``, or ``retail_pc`` from `.amdl` bytes.

    Verified binary signatures:
    * Retail PC: ``version >= 0.665`` (0.67) and Windows ``LmSkeletalAnimInfo`` layout.
    * Episode Duscae (PS4): ``version < 0.665`` (0.63) with PS4 ``SkeletalAnimInfo``
      layout and ``instanceDataTypesCount >= 5`` or custom user data type ``0x104``
      (``OBSOLETE_Sasquatch_ModelData``).
    * Platinum Demo (PS4): ``version < 0.665`` (0.63) with PS4 ``SkeletalAnimInfo``
      layout, ``instanceDataTypesCount == 4``, and no ``0x104`` custom user data.
    """
    b = raw_bytes
    if len(b) < 64:
        raise AniCrossBuildError("truncated .amdl (< 64 bytes)")
    file_size, version, bind_pose_offset, custom_count = struct.unpack_from("<IfII", b, 0)
    (custom_offset, _default_inst, _transitions, _default_trans,
     _trans_count, instance_types, _total_inst) = struct.unpack_from("<QQQQIII", b, 16)
    ver = round(version, 4)
    cud_types: list[int] = []
    platform = "pc" if ver >= 0.665 else "ps4"
    if custom_offset and custom_offset + 16 * custom_count <= len(b):
        for i in range(custom_count):
            offset, dtype = struct.unpack_from("<QI", b, custom_offset + 16 * i)
            cud_types.append(dtype)
            if dtype == 0:
                pa = custom_offset + offset
                if pa + 6 <= len(b):
                    _bc, second = struct.unpack_from("<IH", b, pa)
                    is_ps4 = (second == 0xFFFF and struct.unpack_from("<h", b, pa + 4)[0] == -1)
                    platform = "ps4" if is_ps4 else "pc"
    if platform == "pc" or ver >= 0.665:
        profile = "retail_pc"
    elif instance_types >= 5 or 0x104 in cud_types or ver < 0.625:
        profile = "episode_duscae"
    else:
        profile = "platinum_demo"
    return {
        "profile": profile,
        "platform": platform,
        "version": ver,
        "fileSize": file_size,
        "bindPoseOffset": bind_pose_offset,
        "instanceDataTypesCount": instance_types,
        "customUserDataTypes": [hex(t) for t in cud_types],
    }


def parse_amdl_skeleton(raw_bytes: bytes, platform: str | None = None, *,
                        build_profile: str = "auto") -> dict:
    """Parse an `.amdl` into a build-independent skeleton description.

    ``platform`` ("pc" / "ps4") and ``build_profile`` ("episode_duscae" /
    "platinum_demo" / "retail_pc") are auto-detected from the header and
    ``SkeletalAnimInfo`` signature when omitted.  Handles Retail PC v0.67
    (including multi-tier skeletons where ``boneCountFullSkeleton > boneCount``,
    such as ``nh00.amdl``), Platinum Demo PS4 v0.63, and Episode Duscae PS4 v0.63.
    """
    if build_profile not in BUILD_PROFILES:
        raise AniCrossBuildError("unknown build_profile %r" % (build_profile,))
    b = raw_bytes
    if len(b) < 128:
        raise AniCrossBuildError("truncated .amdl (< 128 bytes)")
    detected_meta = detect_amdl_build_profile(b)
    if platform is None and build_profile != "auto":
        platform = "pc" if build_profile == "retail_pc" else "ps4"
    file_size, version, bind_pose_offset, custom_count = struct.unpack_from("<IfII", b, 0)
    (custom_offset, default_instance, transitions, default_transition,
     transition_count, instance_types, _total_instance) = struct.unpack_from(
        "<QQQQIII", b, 16)
    pos = 60
    instance_offsets = list(struct.unpack_from(f"<{instance_types}i", b, pos)) if instance_types else []
    pos += 4 * instance_types + 4          # activeInstances
    pose_start = pos + (-pos) % 56
    # (poseSize, rawTypesCount, rawDataInfoOffset, partsSizeBlocks) plausibility
    # scan; the PS4 field block sits 16 bytes after the Windows position.
    for delta in range(0, 68, 4):
        if pose_start + delta + 16 > len(b):
            break
        vals = struct.unpack_from("<4I", b, pose_start + delta)
        if 0 < vals[0] <= len(b) and vals[1] <= 16 and 0 < vals[3] <= 1024 and \
                (vals[2] <= len(b) or vals[2] == 0xFFFFFFFF):
            pose_start += delta
            break
    pose_size, raw_types_count, raw_info_off, parts_blocks = struct.unpack_from("<IIII", b, pose_start)
    post_processes, _reserved = struct.unpack_from("<Ii", b, pose_start + 40)
    chan_start = _find_channel_table(b, pose_start)
    if chan_start < 0:
        raise AniCrossBuildError(".amdl channel table not found")
    channels = []
    for i, name in enumerate(CHANNEL_NAMES):
        entries, data_off, info_off, mask_bit = struct.unpack_from("<IIQI", b, chan_start + 24 * i)
        channels.append({"name": name, "entries": entries, "dataOffset": data_off,
                         "infoOffset": info_off, "partStart": mask_bit})
    names_rel, names_count, parts_layers, total_parts = struct.unpack_from("<QIII", b, chan_start + 216)
    names_abs = pose_start + names_rel
    names = []
    for i in range(names_count):
        slot = names_abs + 48 * i
        end = b.find(b"\x00", slot, slot + 48)
        names.append(b[slot:(end if end >= 0 else slot + 48)].decode("utf-8", "replace"))
    # custom user data index nodes (16 bytes each: u64 offset, u32 type, 4 pad)
    cud = []
    for i in range(custom_count):
        offset, dtype = struct.unpack_from("<QI", b, custom_offset + 16 * i)
        item = {"index": i, "type": dtype, "offset": offset,
                "payloadAbs": custom_offset + offset}
        if dtype >= 0x20000:      # DependencyLink: u64 hash + uri
            end = b.find(b"\x00", custom_offset + offset + 8)
            item["uri"] = b[custom_offset + offset + 8:
                           (end if end > 0 else custom_offset + offset + 64)].decode("utf-8", "replace")
        cud.append(item)
    sai = None
    for item in cud:
        if item["type"] != 0:     # eSkeletalAnimInfo
            continue
        pa = item["payloadAbs"]
        detected = platform
        if detected is None:
            _bc, second = struct.unpack_from("<IH", b, pa)
            detected = "ps4" if (second == 0xFFFF and struct.unpack_from("<h", b, pa + 4)[0] == -1) else "pc"
        sai = _read_sai_ps4(b, pa) if detected == "ps4" else _read_sai_pc(b, pa)
        sai["platform"] = detected
        item["skeletalAnimInfo"] = sai
        break
    if sai is None:
        raise AniCrossBuildError(".amdl has no SkeletalAnimInfo custom user data")
    platform = sai["platform"]
    resolved_profile = detected_meta["profile"] if build_profile == "auto" else build_profile
    bone_count = sai["boneCount"]
    full_bone_count = sai["boneCountFullSkeleton"]
    if platform == "pc":
        bone_names = names[:bone_count]
    else:
        # the PS4 name table is per part: 0 = sync rotation, 1 = root bone, 2.. = bones 1..
        bone_names = [names[1 + i] if 1 + i < len(names) else "bone%d" % i
                      for i in range(bone_count)]
    o = chan_start + 236
    part_indices = []
    for ch in channels:
        n = ch["entries"]
        part_indices.append(list(struct.unpack_from(f"<{n}H", b, o)) if n else [])
        o += 2 * n
    parts_ids = list(struct.unpack_from(f"<{parts_layers}I", b, o)) if parts_layers else []
    o = _align(o + 4 * parts_layers, 8)
    layers = []
    for _ in range(parts_layers):
        layers.append(list(struct.unpack_from(f"<{parts_blocks}Q", b, o)))
        o += 8 * parts_blocks
    raw_types = []
    raw_info_abs = pose_start + raw_info_off
    first = 0
    for i in range(raw_types_count):
        lm_type, entries = struct.unpack_from("<II", b, raw_info_abs + 8 * i)
        raw_name = RAW_TYPE_NAMES.get(lm_type, "type_%d" % lm_type)
        raw_types.append({"index": i, "lmType": lm_type, "name": raw_name,
                          "entries": entries, "firstPart": first,
                          "packedType": DEFAULT_PACKED_TYPE.get(raw_name, 1)})
        first += entries
    # LmPoseData holds the true local bind pose that .ani keyframes operate in
    # (world-aligned local translations + identity rotations; verified against
    # LmSkeletalAnimUtils::CompositeSkeletalPoseImpl and inv(SAI.matrices) to 0 m).
    # SkeletalAnimInfo instead stores model-space orientations and inverse bind
    # matrices.  Minimal synthetic .amdl fixtures omit LmPoseData (bindPoseOffset==0),
    # in which case we fall back to SkeletalAnimInfo.
    pose_header = _align(raw_info_abs + 8 * raw_types_count, 16)
    pose_data_start = pose_header + 16
    has_lm_pose_data = (
        bind_pose_offset > 0
        and pose_header == bind_pose_offset
        and total_parts > 0
        and pose_data_start + 16 * total_parts <= len(b)
    )
    lm_pose_vals = (
        [list(struct.unpack_from("<4f", b, pose_data_start + 16 * i))
         for i in range(total_parts)]
        if has_lm_pose_data else None
    )
    tmp_skel = {"channels": channels}
    bones = []
    for i in range(bone_count):
        matrix = sai["matrices"][i] if i < len(sai["matrices"]) else None
        ms_rot = sai["rotations"][i] if i < len(sai["rotations"]) else [0.0, 0.0, 0.0, 1.0]
        if lm_pose_vals is not None:
            r_bit = part_bit_for(tmp_skel, "root_rot" if i == 0 else "skel_rot", i)
            t_bit = part_bit_for(tmp_skel, "root_trans" if i == 0 else "skel_trans", i)
            s_bit = part_bit_for(tmp_skel, "scale", i)
            rot = list(lm_pose_vals[r_bit]) if r_bit is not None else [0.0, 0.0, 0.0, 1.0]
            trans = list(lm_pose_vals[t_bit][:3]) if t_bit is not None else [0.0, 0.0, 0.0]
            scale = list(lm_pose_vals[s_bit][:3]) if s_bit is not None else [1.0, 1.0, 1.0]
        else:
            rot = list(ms_rot)
            trans = list(matrix[12:15]) if matrix else [0.0, 0.0, 0.0]
            scale = [1.0, 1.0, 1.0]
        bones.append({"index": i, "name": bone_names[i],
                      "parent": sai["parentIndices"][i] if i < len(sai["parentIndices"]) else -1,
                      "rotation": rot,
                      "translation": trans,
                      "scale": scale,
                      "modelSpaceRotation": list(ms_rot),
                      "inverseBindMatrix": matrix,
                      "matrix": matrix})
    # Retail PC skeletons with after-Bonamik / KineDriver bones (e.g. nh00.amdl:
    # boneCount=1967, boneCountFullSkeleton=2100) store indices [boneCount..full-1]
    # directly as parent-local skin-space rotation + translation in SAI (verified
    # to 0.0000 m / 0.0000 deg against inv(SAI.matrices) across all 133 bones).
    extra_bones = []
    if platform == "pc" and full_bone_count > bone_count:
        ms_trans = sai.get("modelSpaceTranslations") or []
        for i in range(bone_count, full_bone_count):
            bname = names[i] if i < len(names) else "bone%d" % i
            parent = sai["parentIndices"][i] if i < len(sai["parentIndices"]) else -1
            rot_local = list(sai["rotations"][i]) if i < len(sai["rotations"]) else [0.0, 0.0, 0.0, 1.0]
            trans_local = list(ms_trans[i]) if i < len(ms_trans) else [0.0, 0.0, 0.0]
            matrix = sai["matrices"][i] if i < len(sai["matrices"]) else None
            extra_bones.append({
                "index": i,
                "name": bname,
                "parent": parent,
                "rotation": quat_normalize(rot_local),
                "translation": trans_local,
                "scale": [1.0, 1.0, 1.0],
                "modelSpaceRotation": quat_normalize(rot_local),
                "inverseBindMatrix": matrix,
                "matrix": matrix,
                "alreadySkinSpace": True,
            })
    skeleton = {
        "format": "amdl", "platform": platform, "buildProfile": resolved_profile,
        "version": round(version, 4),
        "fileSize": file_size, "bindPoseOffset": bind_pose_offset,
        "hasLmPoseData": has_lm_pose_data,
        "bindPoseSource": "LmPoseData" if has_lm_pose_data else "SkeletalAnimInfo",
        "customUserDataOffset": custom_offset, "transitionsOffset": transitions,
        "transitionCount": transition_count,
        "instanceDataTypesCount": instance_types,
        "instanceDataOffsets": instance_offsets, "poseStart": pose_start,
        "poseSize": pose_size, "postProcessesCount": post_processes,
        "channelStart": chan_start, "channels": channels,
        "partIndices": part_indices, "partsIds": parts_ids, "layers": layers,
        "boneCount": bone_count, "fullBoneCount": full_bone_count,
        "boneNames": bone_names, "bones": bones, "extraBones": extra_bones,
        "names": names, "namesCount": names_count, "partsLayersCount": parts_layers,
        "partsSizeBlocks": parts_blocks, "totalParts": total_parts,
        "rawTypes": raw_types, "skeletalAnimInfo": sai, "customUserData": cud,
    }
    skeleton["partKeys"] = {bit: _part_key(channels, bit) for bit in range(total_parts)}
    return skeleton


def _part_key(channels: list, bit: int):
    """``(kind, boneIndex)`` for a part bit, or ``None`` when out of range."""
    for ch in channels:
        start = ch["partStart"]
        if start <= bit < start + ch["entries"]:
            entry = bit - start
            name = ch["name"]
            if name == "Sync_Rotation_Data":
                return ("sync_rot", 0)
            if name == "Root_Rotation_Data":
                return ("root_rot", 0)
            if name == "Skeletal_Rotation_Data":
                return ("skel_rot", entry + 1)
            if name == "Rotation_Data":
                return ("rotation", entry)
            if name == "Sync_Translation_Data":
                return ("sync_trans", 0)
            if name == "Root_Translation_Data":
                return ("root_trans", 0)
            if name == "Skeletal_Translation_Data":
                return ("skel_trans", entry + 1)
            if name == "Scale_XSI_GS_Data":
                return ("scale", entry)
            return ("float", entry)
    return None


def part_bit_for(skel: dict, kind: str, bone_index: int) -> int | None:
    """Part bit for ``(kind, boneIndex)`` in ``skel`` (inverse of ``_part_key``)."""
    for ch in skel["channels"]:
        if not ch["entries"]:
            continue
        name = ch["name"]
        if kind == "sync_rot" and name == "Sync_Rotation_Data":
            return ch["partStart"]
        if kind == "root_rot" and name == "Root_Rotation_Data":
            return ch["partStart"]
        if kind == "skel_rot" and name == "Skeletal_Rotation_Data" and 1 <= bone_index <= ch["entries"]:
            return ch["partStart"] + bone_index - 1
        if kind == "sync_trans" and name == "Sync_Translation_Data":
            return ch["partStart"]
        if kind == "root_trans" and name == "Root_Translation_Data":
            return ch["partStart"]
        if kind == "skel_trans" and name == "Skeletal_Translation_Data" and 1 <= bone_index <= ch["entries"]:
            return ch["partStart"] + bone_index - 1
        if kind == "scale" and name == "Scale_XSI_GS_Data" and bone_index < ch["entries"]:
            return ch["partStart"] + bone_index
    return None


# ---------------------------------------------------------------------------
# .ani & .pka parser (Episode Duscae v0.61 + Platinum Demo v0.66 + Retail PC v0.67)
# ---------------------------------------------------------------------------

def detect_ani_build_profile(raw_bytes: bytes) -> dict:
    """Auto-detect ``episode_duscae``, ``platinum_demo``, or ``retail_pc`` from `.ani` bytes.

    Verified binary signatures:
    * Episode Duscae (PS4): ``version <= 0.635`` (0.61) and non-zero
      ``animationFrameChunkInformationPointerArrayOffset`` (``offsets[2]``).
    * Platinum Demo (PS4): ``0.635 < version < 0.665`` (0.66).
    * Retail PC: ``version >= 0.665`` (0.67).
    """
    hdr = _parse_ani_header(raw_bytes)
    ver = hdr["version"]
    has_fci = bool(hdr["offsets"]["frameChunkInfo"])
    if ver <= 0.635:
        profile = "episode_duscae"
    elif ver < 0.665:
        profile = "platinum_demo"
    else:
        profile = "retail_pc"
    return {
        "profile": profile,
        "version": ver,
        "durationSeconds": round(hdr["durationSeconds"], 6),
        "keyframeFPS": hdr["keyframeFPS"],
        "frameCount": hdr["frameCount"],
        "chunkCount": hdr["chunkCount"],
        "id": hdr["id"],
        "idHex": "0x%08x" % (hdr["id"] & 0xFFFFFFFF),
        "cacheTypesCount": hdr["cacheTypesCount"],
        "partsSizeBlocksCount": hdr["partsSizeBlocksCount"],
        "hasFrameChunkInfo": has_fci,
        "hasConstants": bool(hdr["offsets"]["constantData"]),
        "triggerCount": hdr["triggerCount"],
        "customUserDataCount": hdr["customUserDataCount"],
    }


def is_pka_bytes(raw_bytes: bytes) -> bool:
    """Return True if ``raw_bytes`` has a valid ``LmResourcePackage`` (.pka) header."""
    if len(raw_bytes) < 48:
        return False
    users_off, _guid, size, rtype, rid_cnt, _ov_cnt, item_cnt = struct.unpack_from(
        "<QIIIIII", raw_bytes, 0)
    if rtype != 1 or item_cnt == 0 or item_cnt > 100000:
        return False
    if size != len(raw_bytes) or users_off > len(raw_bytes):
        return False
    table_end = 32 + 4 * item_cnt + 4 * rid_cnt + 4 + 4 * item_cnt
    if table_end > len(raw_bytes):
        return False
    first_off = struct.unpack_from("<I", raw_bytes, 32)[0]
    return table_end <= first_off < len(raw_bytes)


def extract_pka_anis(raw_bytes: bytes, *, pack_name: str = "pack") -> list:
    """Extract all embedded ``.ani`` blobs from an FFXV ``.pka`` animation pack."""
    if not is_pka_bytes(raw_bytes):
        raise AniCrossBuildError("invalid .pka animation package header")
    _users_off, guid, _size, _rtype, rid_cnt, _ov_cnt, item_cnt = struct.unpack_from(
        "<QIIIIII", raw_bytes, 0)
    offsets = list(struct.unpack_from(f"<{item_cnt}I", raw_bytes, 32))
    hash_pos = 32 + 4 * item_cnt + 4 * rid_cnt + 4
    hashes = list(struct.unpack_from(f"<{item_cnt}I", raw_bytes, hash_pos))
    items = []
    for i in range(item_cnt):
        start = offsets[i]
        end = offsets[i + 1] if i + 1 < item_cnt else len(raw_bytes)
        if not (0 < start < end <= len(raw_bytes)):
            raise AniCrossBuildError("invalid .pka item[%d] bounds %d..%d" % (i, start, end))
        blob = raw_bytes[start:end]
        meta = detect_ani_build_profile(blob)
        items.append({
            "index": i,
            "packGuid": guid,
            "hash": hashes[i],
            "hashHex": "0x%08x" % hashes[i],
            "name": "%s_%04d_%08x" % (pack_name, i, hashes[i]),
            "bytes": blob,
            "meta": meta,
        })
    return items


def inspect_ani_file(path) -> list:
    """Inspect a loose ``.ani`` file or a ``.pka`` pack without full frame decoding."""
    p = Path(path)
    raw = p.read_bytes()
    if p.suffix.lower() == ".pka" or is_pka_bytes(raw):
        entries = extract_pka_anis(raw, pack_name=p.stem)
        return [{
            "sourcePath": str(p),
            "isPka": True,
            "pkaIndex": item["index"],
            "clipName": item["name"],
            "displayName": "%s :: [%04d] %s" % (p.name, item["index"], item["hashHex"]),
            "bytesLen": len(item["bytes"]),
            **item["meta"],
        } for item in entries]
    meta = detect_ani_build_profile(raw)
    return [{
        "sourcePath": str(p),
        "isPka": False,
        "pkaIndex": None,
        "clipName": p.stem,
        "displayName": p.name,
        "bytesLen": len(raw),
        **meta,
    }]


def _parse_ani_header(b: bytes) -> dict:
    if len(b) < 96:
        raise AniCrossBuildError("truncated .ani (< 96 bytes)")
    (duration, anim_id, properties, keyframe_fps, version, cache_types,
     parts_blocks, users, play) = struct.unpack_from("<fiIIfIIhh", b, 0)
    offsets = struct.unpack_from("<7Q", b, 32)
    custom_count, trigger_count = struct.unpack_from("<II", b, 88)
    mask_start = 96 + 8 * trigger_count
    if mask_start + 24 * parts_blocks > len(b):
        raise AniCrossBuildError(".ani part mask table out of bounds")
    masks = [list(struct.unpack_from(f"<{parts_blocks}Q", b, mask_start + 8 * parts_blocks * k))
             for k in range(3)]
    # Match LmAnimation::Load & SeekToFrame verbatim:
    # finalFrame = (int)(duration * keyframeFPS + 0.001f); frameCount = finalFrame + 1.
    final_frame = int(duration * keyframe_fps + 0.001) if duration > 0.0 else 0
    frame_count = final_frame + 1
    chunk_count = (frame_count // 16) + 1
    return {
        "durationSeconds": duration, "id": anim_id, "properties": properties,
        "looping": bool(properties & 1), "absoluteMode": bool(properties & 2),
        "keyframeFPS": keyframe_fps, "version": round(version, 4),
        "cacheTypesCount": cache_types, "partsSizeBlocksCount": parts_blocks,
        "usersCount": users, "playCount": play,
        "offsets": {
            "constantData": offsets[0], "chunkPointerArray": offsets[1],
            "frameChunkInfo": offsets[2], "frameData": offsets[3],
            "seedFrame": offsets[4], "unpackConstants": offsets[5],
            "customUserDataIndex": offsets[6]},
        "customUserDataCount": custom_count, "triggerCount": trigger_count,
        "triggerStart": 96, "maskStart": mask_start,
        "headerEnd": mask_start + 24 * parts_blocks, "masks": masks,
        "chunkCount": chunk_count,
        "frameCount": frame_count,
    }


def _parse_frame(b: bytes, p: int) -> dict:
    """One ``LmSSingleAnimFrame`` (see the module docstring for the layout)."""
    if p + 2 > len(b):
        raise AniCrossBuildError("truncated frame at %d" % p)
    if b[p] == 0 and b[p + 1] == 0:
        return {"offset": p, "empty": True, "numKeys": [0, 0, 0], "keyCount": 0,
                "onOffBits": [], "timeBytes": b"", "nibbles": [], "padding": b"",
                "packedKeys": [], "end": p + 2}
    if p + 3 > len(b):
        raise AniCrossBuildError("truncated frame at %d" % p)
    nk = b[p:p + 3]
    key_count = (nk[1] >> 4) + 16 * nk[0]
    step_count = ((nk[1] << 8) + nk[2]) & 0xFFF
    t0 = p + 3
    if t0 + step_count > len(b):
        raise AniCrossBuildError("frame %d onOffBits out of bounds" % p)
    steps = list(b[t0:t0 + step_count])
    time_len = (key_count & 1) + (key_count >> 1)
    tb0 = t0 + step_count
    time_bytes = b[tb0:tb0 + time_len]
    keys0 = tb0 + time_len
    keys0 += keys0 & 1                      # 010 template: Align(2) before the keys
    end = keys0 + 6 * key_count
    if end > len(b):
        raise AniCrossBuildError("frame %d overruns the file" % p)
    nibbles = []
    for byte in time_bytes:
        nibbles.append(byte >> 4)
        nibbles.append(byte & 0x0F)
    return {
        "offset": p, "empty": False, "numKeys": list(nk), "keyCount": key_count,
        "onOffBits": steps, "timeBytes": time_bytes,
        "nibbles": nibbles[:key_count], "padding": b[tb0 + time_len:keys0],
        "packedKeys": [struct.unpack_from("<3H", b, keys0 + 6 * i)
                       for i in range(key_count)],
        "end": end,
    }


def _cache_types(header: dict, skel: dict) -> list:
    """Split ``mask[0] - mask[1]`` into per-raw-type cache part lists.

    Order is AMDL raw type order, then part bit.  ``unpackConstants[k]`` is the
    range scalar for cache type ``k`` (0.0 for quaternion types).
    """
    masks = [set(_bits(m)) for m in header["masks"]]
    animated, constant = masks[0], masks[1]
    groups: dict[int, list] = {}
    for bit in sorted(animated - constant):
        for rt in skel["rawTypes"]:
            if rt["firstPart"] <= bit < rt["firstPart"] + rt["entries"]:
                groups.setdefault(rt["index"], []).append(bit)
                break
    unpack = header.get("unpackConstants") or []
    types = []
    for k, raw_index in enumerate(sorted(groups)):
        rt = skel["rawTypes"][raw_index]
        types.append({
            "cacheIndex": k, "rawIndex": raw_index, "lmType": rt["lmType"],
            "name": rt["name"], "packedType": rt["packedType"],
            "parts": groups[raw_index],
            "range": unpack[k] if k < len(unpack) else 0.0,
        })
    return types


def _decode_frame_keys(frame: dict, cache_types: list) -> list:
    """Engine key loop from ``LmSimplePlaybackCache::UpdateCacheTime``.

    ``onOffBits`` alternate run/gap over the cache parts; a gap keeps the part's
    previous key and consumes no key.  Each raw type restarts with a run token.
    Returns ``[(partBit, cacheTypeIndex, nibble, packedKey), ...]``.
    """
    out = []
    if frame["empty"]:
        return out
    counts = [len(t["parts"]) for t in cache_types]
    if not counts:
        return out
    key_count = frame["keyCount"]
    tokens, nibbles, keys = frame["onOffBits"], frame["nibbles"], frame["packedKeys"]
    cursor = token = key = type_index = 0
    type_base = 0
    type_end = counts[0]

    def _next_type():
        nonlocal type_index, type_base, type_end
        type_base = type_end
        type_index += 1
        if type_index < len(cache_types):
            type_end += counts[type_index]
        return type_index >= len(cache_types)

    while True:
        if token >= len(tokens):
            raise AniCrossBuildError("frame %d: onOffBits underrun" % frame["offset"])
        run = tokens[token]
        token += 1
        if key + run > key_count or cursor + run > type_end:
            raise AniCrossBuildError("frame %d: key overrun" % frame["offset"])
        for part in cache_types[type_index]["parts"][cursor - type_base:
                                                    cursor - type_base + run]:
            out.append((part, type_index, nibbles[key], keys[key]))
            key += 1
        cursor += run
        if cursor >= type_end:
            if _next_type():
                break
            continue
        if token >= len(tokens):
            raise AniCrossBuildError("frame %d: onOffBits underrun (gap)" % frame["offset"])
        cursor += tokens[token]
        token += 1
        if cursor >= type_end:
            if _next_type():
                break
    if key != key_count or token != len(tokens):
        raise AniCrossBuildError(
            "frame %d: consumed %d/%d keys and %d/%d onOffBits"
            % (frame["offset"], key, key_count, token, len(tokens)))
    return out


def parse_ps4_or_demo_ani(raw_bytes: bytes, amdl: dict | bytes | None = None, *,
                          build_profile: str = "auto") -> dict:
    """Parse an Episode Duscae (v0.61), Platinum Demo (v0.66), or Retail PC (v0.67) ``.ani`` clip.

    The 96-byte header, three part masks, chunk-pointer array, unpack constants,
    constant data block, and ``LmSSingleAnimFrame`` bit-stream grammar are shared
    across all three builds; Episode Duscae v0.61 additionally includes a non-zero
    ``frameChunkInfo`` reverse-seek table between ``chunkPointerArray`` and
    ``unpackConstants``.  ``amdl`` (a parsed skeleton or its bytes) is only needed
    to decode keys.
    """
    if build_profile not in BUILD_PROFILES:
        raise AniCrossBuildError("unknown build_profile %r" % (build_profile,))
    b = raw_bytes
    header = _parse_ani_header(b)
    detected_profile = detect_ani_build_profile(b)["profile"]
    resolved_profile = detected_profile if build_profile == "auto" else build_profile
    if isinstance(amdl, (bytes, bytearray)):
        amdl = parse_amdl_skeleton(bytes(amdl), build_profile=build_profile)
    offs = header["offsets"]
    triggers = []
    for i in range(header["triggerCount"]):
        frame, type_and_mirror, track_type, custom_index = struct.unpack_from(
            "<HHHh", b, header["triggerStart"] + 8 * i)
        triggers.append({"triggerFrame": frame, "typeAndMirror": type_and_mirror,
                         "trackType": track_type, "customDataIndex": custom_index})
    chunk_offsets = list(struct.unpack_from(f"<{header['chunkCount']}Q", b, offs["chunkPointerArray"])) \
        if offs["chunkPointerArray"] else []
    chunk_info_offsets = (
        list(struct.unpack_from(f"<{header['chunkCount']}Q", b, offs["frameChunkInfo"]))
        if offs["frameChunkInfo"] and offs["frameChunkInfo"] + 8 * header["chunkCount"] <= len(b)
        else []
    )
    unpack = list(struct.unpack_from(f"<{header['cacheTypesCount']}f", b, offs["unpackConstants"])) \
        if offs["unpackConstants"] else []
    header["unpackConstants"] = unpack
    custom_nodes = []
    for i in range(header["customUserDataCount"]):
        node = offs["customUserDataIndex"] + 16 * i
        offset, dtype = struct.unpack_from("<QI", b, node)
        custom_nodes.append({"offset": offset, "type": dtype,
                             "payloadAbs": offs["customUserDataIndex"] + offset})
    # constant raw type ranges follow the cache type ranges in unpackConstants[]
    # (trailing 0xFFFFFFFF pad word aligns customUserDataIndex to 8 bytes)
    constant_ranges = []
    p = offs["unpackConstants"] + 4 * header["cacheTypesCount"] if offs["unpackConstants"] else 0
    limit = offs["customUserDataIndex"] or offs["frameData"]
    while p and p + 4 <= limit:
        raw_u32, = struct.unpack_from("<I", b, p)
        if raw_u32 == 0xFFFFFFFF:
            break
        constant_ranges.append(struct.unpack_from("<f", b, p)[0])
        p += 4
    frames = []
    for chunk_offset in chunk_offsets:
        p = chunk_offset
        for _ in range(min(16, header["frameCount"] - len(frames))):
            frame = _parse_frame(b, p)
            frames.append(frame)
            p = frame["end"]
    seed = _parse_frame(b, offs["seedFrame"]) if offs["seedFrame"] else None
    cache_types = []
    if amdl is not None:
        cache_types = _cache_types(header, amdl)
        if len(cache_types) != header["cacheTypesCount"]:
            raise AniCrossBuildError(
                "clip declares %d cache types but its masks/AMDL yield %d"
                % (header["cacheTypesCount"], len(cache_types)))
        for frame in frames:
            frame["decoded"] = _decode_frame_keys(frame, cache_types)
        if seed is not None:
            seed["decoded"] = _decode_frame_keys(seed, cache_types)
    end_of_data = seed["end"] if seed else (frames[-1]["end"] if frames else 0)
    build_short = {"episode_duscae": "epd", "platinum_demo": "pd", "retail_pc": "pc"}[resolved_profile]
    header.update({
        "format": "ani",
        "build": build_short,
        "buildProfile": resolved_profile,
        "triggers": triggers,
        "customUserData": custom_nodes,
        "constantTypeRanges": constant_ranges,
        "chunkOffsets": chunk_offsets,
        "chunkInfoOffsets": chunk_info_offsets,
        "frames": frames,
        "seedFrame": seed,
        "cacheTypes": cache_types,
        "trailingBytes": b[end_of_data:].hex(),
        "fileSize": len(b),
        "_raw": b,
    })
    return header


# ---------------------------------------------------------------------------
# Packed-key codecs (LmPackedQuat<48> / LmPackedVector3<48>)
# ---------------------------------------------------------------------------

def _unpack_quat48_full(key) -> tuple:
    """``(quat, sign, omittedIndex)`` -- verbatim from the engine ``Unpack48``."""
    d0, d1, d2 = key
    b0, b1, b2 = d0 >> 15, d1 >> 15, d2 >> 15
    i0 = b0
    i1 = i0 + b1 + 1
    i2 = i1 + b2 + 1
    if i2 > 3:
        raise AniCrossBuildError("invalid Quat_48 index flags %r" % [b0, b1, b2])
    q = [0.0, 0.0, 0.0, 0.0]
    q[i0] = (d0 & 0x7FFF) * QUAT48_SCALE - QUAT48_OFFSET
    q[i1] = (d1 & 0x7FFF) * QUAT48_SCALE - QUAT48_OFFSET
    v2 = d2 & 0x7FFF
    q[i2] = v2 * QUAT48_SCALE - QUAT48_OFFSET
    omitted = ((i2 & 1) + 3) & 0x11 | ((1 - b0) << (1 - b1))
    sign = float((((omitted + 1) | (v2 >> 12)) >> 2) * 2) - 1.0
    q[omitted] = math.sqrt(max(0.0, 1.0 - (q[i2] ** 2 + q[i0] ** 2 + q[i1] ** 2))) * sign
    q[3] *= sign                       # the engine always returns w >= 0
    return q, sign, omitted


def unpack_quat48(key) -> list:
    """Decode a 6-byte ``LmPackedQuat<48,short,3,1>`` key to ``[x, y, z, w]``."""
    return _unpack_quat48_full(key)[0]


def _quant15(value: float) -> int:
    if not math.isfinite(value):
        return 16384
    return max(0, min(32767, int(round((value + QUAT48_OFFSET) / QUAT48_SCALE))))


def pack_quat48(q) -> tuple:
    """Encode ``[x, y, z, w]`` as a ``Quat_48`` (``LmPackedQuat<48,short,3,1>``) key.

    The encoder stores the three non-largest components quantised onto ``[-1, +1]``
    (their top bit is an index-skip flag) and, when ``w`` is not the largest
    component, the sign of the omitted component rides on bit 14 of the stored
    ``w`` word (``>= 16384`` => ``+1``, ``<= 16383`` => ``-1``).  The engine's
    decoder always returns ``w >= 0``, so a quaternion with ``w < 0`` is negated
    first (``q`` and ``-q`` are the same rotation).
    """
    q = quat_normalize([c if math.isfinite(c) else (1.0 if idx == 3 else 0.0)
                        for idx, c in enumerate(q)])
    if q[3] < 0.0:
        q = [-c for c in q]
    omitted = max(range(4), key=lambda i: abs(q[i]))
    idx = [i for i in range(4) if i != omitted]
    b0 = 1 if idx[0] == 1 else 0
    b1 = idx[1] - idx[0] - 1
    b2 = idx[2] - idx[1] - 1
    third = q[idx[2]]
    if omitted != 3:
        if q[omitted] >= 0.0:
            q_third = max(16384, _quant15(abs(third)))
        else:
            q_third = min(16383, _quant15(-abs(third)))
    else:
        q_third = _quant15(third)
    return ((b0 << 15) | _quant15(q[idx[0]]),
            (b1 << 15) | _quant15(q[idx[1]]),
            (b2 << 15) | q_third)


def unpack_vec3_48(key, decompress_range: float) -> list:
    """Decode a 6-byte ``LmPackedVector3<48,1>`` key (``value = s16 * range``)."""
    s0, s1, s2 = struct.unpack("<3h", struct.pack("<3H", *key))
    return [s0 * decompress_range, s1 * decompress_range, s2 * decompress_range]


def pack_vec3_48(value, decompress_range: float) -> tuple:
    """Encode ``[x, y, z]`` as a ``Vector3_48`` key for the given range scalar."""
    if not math.isfinite(decompress_range) or decompress_range <= 0.0:
        return (0, 0, 0)
    out = []
    for comp in value:
        c = comp if math.isfinite(comp) else 0.0
        q = int(round(c / decompress_range))
        out.append(max(-32768, min(32767, q)) & 0xFFFF)
    return tuple(out)


def value_range(components) -> float:
    """``decompressRangeScalar`` for a set of components.

    The retail encoder maps the largest ``|component|`` to 31207 counts
    (``32767 * 20/21``, i.e. it keeps ~5% headroom), which was verified to the
    count on every PD and retail clip in scope.  Returns 1.0 for all-zero data
    (the scale is irrelevant there, but a 0.0 range must never be written).
    """
    hi = max((abs(c) for c in components if math.isfinite(c)), default=0.0)
    return hi / RANGE_QUANT if hi > 0.0 else 1.0


def quat_mul(a, b) -> list:
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return [aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz]


def quat_conj(q) -> list:
    return [-q[0], -q[1], -q[2], q[3]]


def quat_normalize(q) -> list:
    n = math.sqrt(sum(c * c for c in q))
    return [c / n for c in q] if n > 0.0 else [0.0, 0.0, 0.0, 1.0]


def quat_angle_deg(a, b) -> float:
    """Shortest rotation angle between two quaternions (q == -q aware)."""
    dot = min(1.0, abs(sum(x * y for x, y in zip(a, b))))
    return math.degrees(2.0 * math.acos(dot))


def quat_rotate(q, v) -> list:
    """Rotate vector ``v`` by unit quaternion ``q``."""
    x, y, z, w = q
    vx, vy, vz = v
    # t = 2 * cross(q.xyz, v); v' = v + w * t + cross(q.xyz, t)
    tx = 2.0 * (y * vz - z * vy)
    ty = 2.0 * (z * vx - x * vz)
    tz = 2.0 * (x * vy - y * vx)
    return [vx + w * tx + y * tz - z * ty,
            vy + w * ty + z * tx - x * tz,
            vz + w * tz + x * ty - y * tx]


def quat_slerp(a, b, t: float) -> list:
    """Shortest-path spherical interpolation (preview only)."""
    dot = sum(x * y for x, y in zip(a, b))
    if dot < 0.0:
        b = [-c for c in b]
        dot = -dot
    if dot > 0.9995:
        return quat_normalize([x + (y - x) * t for x, y in zip(a, b)])
    theta = math.acos(min(1.0, dot))
    sin_theta = math.sin(theta)
    wa = math.sin((1.0 - t) * theta) / sin_theta
    wb = math.sin(t * theta) / sin_theta
    return quat_normalize([wa * x + wb * y for x, y in zip(a, b)])


# ---------------------------------------------------------------------------
# Skeleton / part remap
# ---------------------------------------------------------------------------

FACIAL_RE = re.compile(
    r"(?i)jaw|lip|mouth|chin|cheek|teeth|tongue|eye|brow|lid|nose|head|hair|"
    r"mayu|mabu|mimi|hana|kuchi|ago")


def _name_keys(names) -> list:
    """``[(name, occurrence), ...]`` so duplicate bone names still map 1:1."""
    seen: dict[str, int] = {}
    out = []
    for name in names:
        occurrence = seen.get(name, 0)
        seen[name] = occurrence + 1
        out.append((name, occurrence))
    return out


def _world_bind_rotations(skel: dict) -> list:
    """World-space bind rotations ``Q_bind[i] = Q_bind[parent] * q_bind[i]``."""
    n = skel["boneCount"]
    world: list = [None] * n

    def _solve(i: int):
        if world[i] is not None:
            return world[i]
        bone = skel["bones"][i]
        p = bone["parent"]
        lr = quat_normalize(bone["rotation"])
        world[i] = lr if p < 0 else quat_normalize(quat_mul(_solve(p), lr))
        return world[i]

    for i in range(n):
        _solve(i)
    return world


def build_bone_remap(src_amdl: dict, dst_amdl: dict) -> dict:
    """Map the source skeleton's bones and animation parts onto the target.

    Both arguments are :func:`parse_amdl_skeleton` results.  Bones match by name
    (with an occurrence suffix for duplicates); animation parts match through the
    bone they belong to and their channel kind, so slot order differences between
    builds are handled.

    ``restCompensation`` holds the exact two-sided basis change that transfers
    source local pose keyframes (which replace bind transforms in ``LmPoseData``)
    into the target skeleton's rest frame while preserving 3D world-space
    deformation ``Q_anim[i] * inv(Q_bind[i])`` on every bone and child bone::

        Delta[i]    = conj(Q_src_bind[i]) * Q_dst_bind[i]
        q_dst_local = conj(Delta[parent]) * q_src_local * Delta[i]
        t_dst_local = R(conj(Delta[parent])) * t_src_local + (t_bind_dst - R(conj(Delta[parent])) * t_bind_src)

    When both builds share identical ``LmPoseData`` local bind rotations (as on
    real ``nh16``, where all 667 common bones are identity ``(0, 0, 0, 1)``),
    ``Delta[i] == Delta[parent] == identity`` and no key modification is needed.
    """
    src_keys = _name_keys(src_amdl["boneNames"])
    dst_keys = _name_keys(dst_amdl["boneNames"])
    dst_pos = {key: i for i, key in enumerate(dst_keys)}
    src_world_bind = _world_bind_rotations(src_amdl)
    dst_world_bind = _world_bind_rotations(dst_amdl)
    bone_map: dict[int, int] = {}
    unmapped_src: list[str] = []
    moved: list[dict] = []
    same_index: list[str] = []
    rest: dict[int, dict] = {}
    parent_changes = []
    for src_index, key in enumerate(src_keys):
        dst_index = dst_pos.get(key)
        if dst_index is None:
            unmapped_src.append(key[0])
            continue
        bone_map[src_index] = dst_index
        if src_index == dst_index:
            same_index.append(key[0])
        else:
            moved.append({"name": key[0], "src": src_index, "dst": dst_index})
        src_bone = src_amdl["bones"][src_index]
        dst_bone = dst_amdl["bones"][dst_index]
        src_parent = src_bone["parent"]
        dst_parent = dst_bone["parent"]
        # World-space basis deltas: Delta[i] = conj(Q_src_bind[i]) * Q_dst_bind[i]
        bone_delta = quat_normalize(quat_mul(quat_conj(src_world_bind[src_index]),
                                             dst_world_bind[dst_index]))
        src_p_wb = src_world_bind[src_parent] if src_parent >= 0 else [0.0, 0.0, 0.0, 1.0]
        dst_p_wb = dst_world_bind[dst_parent] if dst_parent >= 0 else [0.0, 0.0, 0.0, 1.0]
        parent_delta = quat_normalize(quat_mul(quat_conj(src_p_wb), dst_p_wb))
        q_comp = quat_normalize(quat_mul(quat_conj(dst_bone["rotation"]),
                                         src_bone["rotation"]))
        rot_delta_deg = max(
            quat_angle_deg(q_comp, [0.0, 0.0, 0.0, 1.0]),
            quat_angle_deg(bone_delta, [0.0, 0.0, 0.0, 1.0]),
            quat_angle_deg(parent_delta, [0.0, 0.0, 0.0, 1.0]),
        )
        t_src_in_dst = quat_rotate(quat_conj(parent_delta), src_bone["translation"])
        t_delta = [b - a for a, b in zip(t_src_in_dst, dst_bone["translation"])]
        raw_t_delta = [a - b for a, b in zip(src_bone["translation"], dst_bone["translation"])]
        rest[src_index] = {
            "rotation": q_comp,
            "boneBasisDelta": bone_delta,
            "parentBasisDelta": parent_delta,
            "rotationDeltaDeg": rot_delta_deg,
            "translationDelta": t_delta,
            "translationDeltaLen": math.sqrt(sum(c * c for c in raw_t_delta)),
        }
        src_pname = src_amdl["boneNames"][src_parent] if src_parent >= 0 else None
        dst_pname = dst_amdl["boneNames"][dst_parent] if dst_parent >= 0 else None
        if src_pname != dst_pname:
            parent_changes.append({"name": key[0], "srcParent": src_pname,
                                   "dstParent": dst_pname})
    unmapped_dst = [key[0] for key in dst_keys if key not in set(src_keys)]
    part_map: dict[int, int] = {}
    dropped_parts: list[dict] = []
    for bit in range(src_amdl["totalParts"]):
        key = src_amdl["partKeys"].get(bit)
        if key is None:
            continue
        kind, bone_index = key
        if kind in ("float", "rotation"):
            continue        # never animated by the clips in scope
        dst_bone = bone_map.get(bone_index)
        if dst_bone is None:
            dropped_parts.append({"srcPart": bit, "kind": kind,
                                  "bone": src_amdl["boneNames"][bone_index],
                                  "reason": "bone missing on target"})
            continue
        dst_bit = part_bit_for(dst_amdl, kind, dst_bone)
        if dst_bit is None:
            dropped_parts.append({"srcPart": bit, "kind": kind,
                                  "bone": src_amdl["boneNames"][bone_index],
                                  "reason": "target skeleton has no matching channel"})
            continue
        part_map[bit] = dst_bit
    deltas = sorted(((v["rotationDeltaDeg"], k) for k, v in rest.items()), reverse=True)
    jaw_lip = {}
    for src_index, info in rest.items():
        name = src_amdl["boneNames"][src_index]
        if re.search(r"(?i)jaw|lip|mouth|chin|kuchi|ago", name):
            jaw_lip[name] = round(info["rotationDeltaDeg"], 6)
    prefix = 0
    while prefix < min(len(src_keys), len(dst_keys)) and src_keys[prefix] == dst_keys[prefix]:
        prefix += 1
    return {
        "format": "ffxvle-ani-bone-remap-v1",
        "srcBoneCount": len(src_keys), "dstBoneCount": len(dst_keys),
        "mappedBones": len(bone_map), "unmappedSrc": unmapped_src,
        "unmappedDst": unmapped_dst, "sameIndex": same_index,
        "movedBones": moved, "identicalOrderPrefix": prefix,
        "parentChanges": parent_changes, "boneMap": bone_map,
        "partMap": part_map, "droppedParts": dropped_parts,
        "restCompensation": rest,
        "maxRestRotationDeltaDeg": deltas[0][0] if deltas else 0.0,
        "restRotationDeltasOver1e4Deg": sum(1 for d, _ in deltas if d > 1e-4),
        "topRestRotationDeltas": [
            {"name": src_amdl["boneNames"][k], "deg": round(d, 6)} for d, k in deltas[:12]],
        "maxRestTranslationDelta": max((v["translationDeltaLen"] for v in rest.values()),
                                       default=0.0),
        "jawLipRestDeltas": jaw_lip,
        "facialBoneCount": sum(1 for n in src_amdl["boneNames"] if FACIAL_RE.search(n)),
    }


def _decode_constant_parts(ani: dict, skel: dict) -> list:
    """Decode ``mask[1]`` (constant) parts from the constant-data block.

    File layout (verified on PD ``c01``/``c04``/``c05``/``nh16b_c03``): for every
    constant raw type in raw-type order, ``count`` packed values (6 bytes each),
    then for every type again ``count`` u16 indices (part index within the raw
    type).  Ranges come from ``unpackConstants[cacheTypesCount + k]``.
    """
    bits = sorted(set(_bits(ani["masks"][1])))
    if not bits:
        return []
    b = ani["_raw"]
    groups: dict[int, list] = {}
    for bit in bits:
        for rt in skel["rawTypes"]:
            if rt["firstPart"] <= bit < rt["firstPart"] + rt["entries"]:
                groups.setdefault(rt["index"], []).append(bit)
                break
    order = sorted(groups)
    ranges = ani.get("constantTypeRanges") or []
    start = ani["offsets"]["constantData"]
    if not start:
        start = ani["offsets"]["customUserDataIndex"] + 16 * ani["customUserDataCount"]
    p = start
    values = {}
    for k, raw_index in enumerate(order):
        rt = skel["rawTypes"][raw_index]
        rng = ranges[k] if k < len(ranges) else 0.0
        for bit in groups[raw_index]:
            if p + 6 > len(b):
                raise AniCrossBuildError("constant data overruns the file")
            key = struct.unpack_from("<3H", b, p)
            p += 6
            value = unpack_quat48(key) if rt["lmType"] == 0 else unpack_vec3_48(key, rng)
            values[bit] = {"kind": "quat" if rt["lmType"] == 0 else "vec3",
                           "value": value, "key": list(key), "range": rng,
                           "rawType": raw_index, "lmType": rt["lmType"]}
    for k, raw_index in enumerate(order):
        rt = skel["rawTypes"][raw_index]
        for bit in groups[raw_index]:
            if p + 2 > len(b):
                raise AniCrossBuildError("constant part index table overruns the file")
            index = struct.unpack_from("<H", b, p)[0]
            p += 2
            if index != bit - rt["firstPart"]:
                raise AniCrossBuildError(
                    "constant part index mismatch at part %d (%d != %d)"
                    % (bit, index, bit - rt["firstPart"]))
    return [values[bit] for bit in bits]


# ---------------------------------------------------------------------------
# Converter
# ---------------------------------------------------------------------------

def _compensate(value, part_kind: str, bone: int, rest: dict, mode: str):
    """Rebase a source local pose value onto the target bind pose (two-sided basis change)."""
    if part_kind == "scale":
        return value
    info = rest.get(bone)
    if info is None or mode == "remap_only":
        return value
    if mode == "auto" and info["rotationDeltaDeg"] <= 1e-4 and \
            info["translationDeltaLen"] <= 1e-4:
        return value
    parent_inv = quat_conj(info["parentBasisDelta"])
    if part_kind in ("sync_rot", "root_rot", "skel_rot"):
        return quat_normalize(quat_mul(quat_mul(parent_inv, value), info["boneBasisDelta"]))
    rotated = quat_rotate(parent_inv, value)
    return [a + b for a, b in zip(rotated, info["translationDelta"])]


def _raw_type_of_part(skel: dict, bit: int):
    for rt in skel["rawTypes"]:
        if rt["firstPart"] <= bit < rt["firstPart"] + rt["entries"]:
            return rt
    return None


def _donor_trailing_policy(donor_bytes: bytes | None) -> tuple[bool, int]:
    """Detect whether a retail PC donor clip uses 16-byte trailing padding (PKA style)."""
    if not donor_bytes or len(donor_bytes) < 96:
        return False, 0xFF
    try:
        hdr = _parse_ani_header(donor_bytes)
        seed_off = hdr["offsets"]["seedFrame"]
        if not seed_off:
            return False, 0xFF
        seed = _parse_frame(donor_bytes, seed_off)
        tail = donor_bytes[seed["end"]:]
        if tail and len(donor_bytes) % 16 == 0 and len(tail) <= 15:
            return True, tail[0]
    except (AniCrossBuildError, struct.error, IndexError):
        pass
    return False, 0xFF


def convert_ani_to_target_amdl(src_ani_bytes: bytes, src_amdl_bytes, dst_amdl_bytes,
                               *, donor_pc_ani_bytes: bytes | None = None,
                               retarget_mode: str = "auto",
                               preserve_constants: bool = True) -> tuple:
    """Retarget a Platinum Demo (or retail) `.ani` onto the target `.amdl`.

    ``retarget_mode``:

    * ``"auto"``      -- remap bones/parts by name and apply the bind-pose
                         compensation only where the two builds' ``LmPoseData``
                         rest rotations differ by more than 1e-4 deg / rest
                         translations by more than 1e-4 m,
    * ``"full"``      -- always apply the compensation,
    * ``"remap_only"``-- remap only (bit-identical key values; used to prove the
                         codec round-trips the retail encoder).

    When ``preserve_constants`` is True (default), ``mask[1]`` constant parts are
    written natively in the retail PC ``constantData`` block with their constant
    ``unpackConstants`` ranges (matching real retail PC ``.ani`` files) instead
    of being folded into keyframes.  Frame 0, every 16-frame chunk boundary
    (15, 31, ...), and the final frame are always full keyframes; the final frame's
    time nibbles equal ``frameCount % 16`` and ``seedFrame`` preserves the source
    clip's initial seed keys.  Returns ``(ani_bytes, report)``.
    """
    if retarget_mode not in ("auto", "full", "remap_only"):
        raise AniCrossBuildError("unknown retarget_mode %r" % retarget_mode)
    src_skel = src_amdl_bytes if isinstance(src_amdl_bytes, dict) else parse_amdl_skeleton(src_amdl_bytes)
    dst_skel = dst_amdl_bytes if isinstance(dst_amdl_bytes, dict) else parse_amdl_skeleton(dst_amdl_bytes)
    ani = parse_ps4_or_demo_ani(src_ani_bytes, src_skel)
    remap = build_bone_remap(src_skel, dst_skel)
    part_map = {int(k): int(v) for k, v in remap["partMap"].items()}
    rest = remap["restCompensation"]
    frame_count = ani["frameCount"]
    key_frames = {0} | set(range(15, frame_count, 16)) | {frame_count - 1}
    # ---- gather the source keys per part -------------------------------------
    src_keys: dict[int, dict] = {}
    for f, frame in enumerate(ani["frames"]):
        for part, cache_index, nibble, key in frame.get("decoded", []):
            src_keys.setdefault(part, {"cacheIndex": cache_index, "keys": {}})["keys"][f] = key
    src_seed_keys: dict[int, tuple] = {}
    if ani["seedFrame"] is not None:
        for part, cache_index, nibble, key in ani["seedFrame"].get("decoded", []):
            src_seed_keys[part] = (cache_index, key)
    dropped = list(remap["droppedParts"])
    target: dict[int, dict] = {}
    target_seed: dict[int, list] = {}
    unmapped_parts = []
    for part, info in src_keys.items():
        dst_part = part_map.get(part)
        if dst_part is None:
            unmapped_parts.append(part)
            continue
        cache = ani["cacheTypes"][info["cacheIndex"]]
        is_quat = cache["lmType"] == 0
        part_kind, bone = src_skel["partKeys"][part]
        values = {}
        for f, key in info["keys"].items():
            raw = unpack_quat48(key) if is_quat else unpack_vec3_48(key, cache["range"])
            values[f] = _compensate(raw, part_kind, bone, rest, retarget_mode)
        target[dst_part] = {"kind": "quat" if is_quat else "vec3", "values": values}
        if part in src_seed_keys:
            s_ci, s_key = src_seed_keys[part]
            s_cache = ani["cacheTypes"][s_ci]
            s_raw = unpack_quat48(s_key) if is_quat else unpack_vec3_48(s_key, s_cache["range"])
            target_seed[dst_part] = _compensate(s_raw, part_kind, bone, rest, retarget_mode)
    # ---- map constant parts (mask[1]) ---------------------------------------
    const_bits = sorted(set(_bits(ani["masks"][1])))
    constants = _decode_constant_parts(ani, src_skel)
    target_constants: dict[int, dict] = {}
    folded_constants = 0
    for bit, const in zip(const_bits, constants):
        dst_part = part_map.get(bit)
        if dst_part is None:
            unmapped_parts.append(bit)
            continue
        part_kind, bone = src_skel["partKeys"][bit]
        value = _compensate(const["value"], part_kind, bone, rest, retarget_mode)
        if preserve_constants and dst_part not in target:
            target_constants[dst_part] = {"kind": const["kind"], "value": value}
        else:
            entry = target.setdefault(dst_part, {"kind": const["kind"], "values": {}})
            for f in key_frames:
                entry["values"].setdefault(f, value)
            target_seed.setdefault(dst_part, value)
            folded_constants += 1
    if (src_keys or const_bits) and not (target or target_constants):
        raise AniCrossBuildError("no animatable part survived the remap")
    # ---- target cache types + constant types + shared per-rawType ranges ----
    groups: dict[int, list] = {}
    for dst_part in sorted(target):
        rt = _raw_type_of_part(dst_skel, dst_part)
        if rt is None:
            raise AniCrossBuildError("target part %d has no raw type" % dst_part)
        groups.setdefault(rt["index"], []).append(dst_part)
    const_groups: dict[int, list] = {}
    for dst_part in sorted(target_constants):
        rt = _raw_type_of_part(dst_skel, dst_part)
        if rt is None:
            raise AniCrossBuildError("target constant part %d has no raw type" % dst_part)
        const_groups.setdefault(rt["index"], []).append(dst_part)
    # Compute one decompressRangeScalar per target rawType across animated,
    # seedFrame, and constant values (matches retail PC where cache & constant
    # entries of the same rawType share identical range scalars).
    raw_type_ranges: dict[int, float] = {}
    for raw_index in sorted(set(groups) | set(const_groups)):
        rt = dst_skel["rawTypes"][raw_index]
        if rt["lmType"] == 0:
            raw_type_ranges[raw_index] = 0.0
            continue
        comps = []
        for p in groups.get(raw_index, ()):
            for value in target[p]["values"].values():
                comps.extend(value)
            if p in target_seed:
                comps.extend(target_seed[p])
        for p in const_groups.get(raw_index, ()):
            comps.extend(target_constants[p]["value"])
        raw_type_ranges[raw_index] = value_range(comps)
    dst_types = []
    for k, raw_index in enumerate(sorted(groups)):
        rt = dst_skel["rawTypes"][raw_index]
        dst_types.append({"cacheIndex": k, "rawIndex": raw_index,
                          "lmType": rt["lmType"], "name": rt["name"],
                          "packedType": rt["packedType"],
                          "parts": groups[raw_index],
                          "range": raw_type_ranges[raw_index]})
    dst_const_types = []
    for k, raw_index in enumerate(sorted(const_groups)):
        rt = dst_skel["rawTypes"][raw_index]
        dst_const_types.append({"constIndex": k, "rawIndex": raw_index,
                                "lmType": rt["lmType"], "name": rt["name"],
                                "packedType": rt["packedType"],
                                "parts": const_groups[raw_index],
                                "range": raw_type_ranges[raw_index]})
    # ---- part masks ---------------------------------------------------------
    non_scale_keyable = sum(rt["entries"] for rt in dst_skel["rawTypes"] if rt["lmType"] != 5)
    src_non_scale = sum(rt["entries"] for rt in src_skel["rawTypes"] if rt["lmType"] != 5)
    has_scale = (
        any(_raw_type_of_part(dst_skel, p)["lmType"] == 5
            for p in list(target) + list(target_constants))
        or any(bit >= src_non_scale for bit in _bits(ani["masks"][2]))
    )
    keyable = dst_skel["totalParts"] if has_scale else non_scale_keyable
    max_bit = max([keyable - 1] + list(target) + list(target_constants) if keyable > 0 else [0])
    pbc = max(1, (max_bit // 64) + 1)
    masks = [[0] * pbc for _ in range(3)]
    for entry in dst_types:
        for part in entry["parts"]:
            masks[0][part >> 6] |= 1 << (part & 63)
    for entry in dst_const_types:
        for part in entry["parts"]:
            masks[0][part >> 6] |= 1 << (part & 63)
            masks[1][part >> 6] |= 1 << (part & 63)
    for bit in range(keyable):
        masks[2][bit >> 6] |= 1 << (bit & 63)
    # ---- frames -------------------------------------------------------------
    frame_blobs = []
    for f in range(frame_count):
        if not dst_types:
            frame_blobs.append(b"\x00\x00")
            continue
        keyed = {part for part, info in target.items() if f in info["values"]}
        if f in key_frames:
            keyed = set(target)
        if not keyed:
            frame_blobs.append(b"\x00\x00")
            continue
        tokens, keys, nibbles = _build_frame_stream(dst_types, target, keyed, f,
                                                    frame_count)
        frame_blobs.append(_pack_frame(keys, nibbles, tokens))
    # ---- constantData payload -----------------------------------------------
    const_bytes = bytearray()
    if dst_const_types:
        for entry in dst_const_types:
            for part in entry["parts"]:
                info = target_constants[part]
                key = pack_quat48(info["value"]) if info["kind"] == "quat" else \
                    pack_vec3_48(info["value"], entry["range"])
                const_bytes += struct.pack("<3H", *key)
        for entry in dst_const_types:
            first_part = dst_skel["rawTypes"][entry["rawIndex"]]["firstPart"]
            for part in entry["parts"]:
                const_bytes += struct.pack("<H", part - first_part)
    # ---- file assembly ------------------------------------------------------
    n_trig = ani["triggerCount"]
    trigger_bytes = src_ani_bytes[96:96 + 8 * n_trig] if n_trig else b""
    n_cud = ani["customUserDataCount"]
    cud_end = ani["offsets"]["constantData"] or ani["offsets"]["frameData"]
    cud_bytes = src_ani_bytes[ani["offsets"]["customUserDataIndex"]:cud_end] if n_cud else b""
    chunk_count = ani["chunkCount"]
    if len(frame_blobs) != frame_count:
        raise AniCrossBuildError("frame count changed while compiling")
    mask_start = 96 + len(trigger_bytes)
    chunk_array = mask_start + 24 * pbc
    unpack_off = chunk_array + 8 * chunk_count
    unpack_floats = (
        [0.0 if t["lmType"] == 0 else t["range"] for t in dst_types]
        + [0.0 if t["lmType"] == 0 else t["range"] for t in dst_const_types]
    )
    cud_idx = _align(unpack_off + 4 * len(unpack_floats), 8)
    if const_bytes:
        const_data_off = cud_idx + len(cud_bytes)
        frame_data = const_data_off + len(const_bytes)
        frame_data += frame_data & 1
    else:
        const_data_off = 0
        frame_data = cud_idx + len(cud_bytes) + (len(cud_bytes) & 1)
    chunk_offsets = []
    cursor = frame_data
    for index, blob in enumerate(frame_blobs):
        if index % 16 == 0:
            chunk_offsets.append(cursor)
        cursor += len(blob)
    seed_off = cursor
    if len(chunk_offsets) == chunk_count - 1 and frame_count % 16 == 0:
        chunk_offsets.append(seed_off)
    if len(chunk_offsets) != chunk_count:
        raise AniCrossBuildError(
            "chunk count mismatch: %d offsets for %d chunks"
            % (len(chunk_offsets), chunk_count))
    seed = _seed_frame(dst_types, target, target_seed) if dst_types else b"\x00\x00"
    pad16, pad_byte = _donor_trailing_policy(donor_pc_ani_bytes)
    end = _align(seed_off + len(seed), 16) if pad16 else (seed_off + len(seed))
    version = PC_ANI_VERSION
    if donor_pc_ani_bytes:
        version = round(struct.unpack_from("<f", donor_pc_ani_bytes, 16)[0], 4)
    out = bytearray()
    out += struct.pack("<fiIIfIIhh", ani["durationSeconds"], ani["id"],
                       ani["properties"], ani["keyframeFPS"], version,
                       len(dst_types), pbc, ani["usersCount"], ani["playCount"])
    out += struct.pack("<7Q", const_data_off, chunk_array, 0, frame_data, seed_off,
                       unpack_off, cud_idx)
    out += struct.pack("<II", n_cud, n_trig)
    out += trigger_bytes
    for block in masks:
        out += struct.pack(f"<{pbc}Q", *block)
    out += struct.pack(f"<{chunk_count}Q", *chunk_offsets)
    if unpack_floats:
        out += struct.pack(f"<{len(unpack_floats)}f", *unpack_floats)
    if cud_idx > len(out):
        out += b"\xff" * (cud_idx - len(out))
    out += cud_bytes
    if const_bytes:
        out += const_bytes
    if frame_data > len(out):
        out += b"\x00" * (frame_data - len(out))
    for blob in frame_blobs:
        out += blob
    out += seed
    if end > len(out):
        out += bytes((pad_byte,)) * (end - len(out))
    if len(out) != end:
        raise AniCrossBuildError("internal size mismatch while assembling the clip")
    verification = _verify_converted(bytes(out), dst_skel, target, target_constants)
    report = {
        "format": "ffxvle-ani-cross-build-v1",
        "retargetMode": retarget_mode,
        "source": {
            "version": ani["version"], "build": ani["build"],
            "durationSeconds": round(ani["durationSeconds"], 6),
            "keyframeFPS": ani["keyframeFPS"], "properties": ani["properties"],
            "frameCount": frame_count, "chunkCount": ani["chunkCount"],
            "cacheTypes": [[t["name"], len(t["parts"]), t["range"]]
                           for t in ani["cacheTypes"]],
            "maskCounts": [len(set(_bits(m))) for m in ani["masks"]],
            "triggerCount": n_trig, "customUserDataCount": n_cud,
            "bytes": len(src_ani_bytes),
        },
        "target": {"amdlVersion": dst_skel["version"],
                   "boneCount": dst_skel["boneCount"],
                   "partsSizeBlocks": pbc,
                   "outputVersion": version,
                   "outputCacheTypes": [[t["name"], len(t["parts"]), t["range"]]
                                        for t in dst_types],
                   "outputConstantTypes": [[t["name"], len(t["parts"]), t["range"]]
                                           for t in dst_const_types]},
        "remapSummary": {
            "srcBoneCount": remap["srcBoneCount"],
            "dstBoneCount": remap["dstBoneCount"],
            "mappedBones": remap["mappedBones"],
            "identicalOrderPrefix": remap["identicalOrderPrefix"],
            "movedBones": len(remap["movedBones"]),
            "unmappedSrc": remap["unmappedSrc"],
            "unmappedDst": remap["unmappedDst"],
            "parentChangeCount": len(remap["parentChanges"]),
            "maxRestRotationDeltaDeg": remap["maxRestRotationDeltaDeg"],
            "restRotationDeltasOver1e4Deg": remap["restRotationDeltasOver1e4Deg"],
            "maxRestTranslationDelta": remap["maxRestTranslationDelta"],
            "topRestRotationDeltas": remap["topRestRotationDeltas"],
            "jawLipRestDeltas": remap["jawLipRestDeltas"],
            "facialBoneCount": remap["facialBoneCount"],
        },
        "conversion": {
            "preservedConstantParts": len(target_constants),
            "foldedConstantParts": folded_constants,
            "droppedParts": dropped,
            "unmappedSourceParts": unmapped_parts,
            "targetPartCount": len(target) + len(target_constants),
            "targetCachePartCount": len(target),
            "outputBytes": len(out),
        },
        "verification": verification,
    }
    return bytes(out), report


def _nibble_for(values: dict, f: int, frame_count: int) -> int:
    """Chunk-relative frame of this part's next key (``frameCount % 16`` on the final frame)."""
    if f == frame_count - 1:
        return frame_count % 16
    later = [g for g in values if g > f]
    if not later:
        return frame_count % 16
    base = (f + 1) if f % 16 == 15 else (f - f % 16)
    return max(0, min(15, min(later) - base))


def _emit_token_len(tokens: list, length: int) -> None:
    """Append a run or gap length to ``onOffBits``, splitting chunks > 255 with 0-gaps."""
    if length <= 255:
        tokens.append(length)
        return
    rem = length
    while rem > 255:
        tokens.append(255)
        tokens.append(0)
        rem -= 255
    tokens.append(rem)


def _build_frame_stream(dst_types: list, target: dict, keyed: set, f: int,
                        frame_count: int) -> tuple:
    """Alternating run/gap onOffBits + keys/nibbles for one frame."""
    tokens, keys, nibbles = [], [], []
    for entry in dst_types:
        parts = entry["parts"]
        count = len(parts)
        i = 0
        while i < count:
            j = i
            while j < count and parts[j] in keyed:
                j += 1
            _emit_token_len(tokens, j - i)
            for part in parts[i:j]:
                values = target[part]["values"]
                nibbles.append(_nibble_for(values, f, frame_count))
                if target[part]["kind"] == "quat":
                    keys.append(pack_quat48(values[f]))
                else:
                    keys.append(pack_vec3_48(values[f], entry["range"]))
            if j >= count:
                break
            k = j
            while k < count and parts[k] not in keyed:
                k += 1
            _emit_token_len(tokens, k - j)
            i = k
    return tokens, keys, nibbles


def _pack_frame(keys: list, nibbles: list, tokens: list) -> bytes:
    key_count, step_count = len(keys), len(tokens)
    if key_count > 4095 or step_count > 4095:
        raise AniCrossBuildError("frame exceeds the 12-bit key / onOffBits limits")
    blob = bytearray((key_count >> 4,
                      ((key_count & 0x0F) << 4) | ((step_count >> 8) & 0x0F),
                      step_count & 0xFF))
    blob += bytes(tokens)
    times = bytearray((key_count & 1) + (key_count >> 1))
    for i, nibble in enumerate(nibbles):
        if i & 1:
            times[i >> 1] |= nibble & 0x0F
        else:
            times[i >> 1] |= (nibble & 0x0F) << 4
    blob += times
    if len(blob) & 1:
        blob += b"\xff"
    for key in keys:
        blob += struct.pack("<3H", *key)
    return bytes(blob)


def _seed_frame(dst_types: list, target: dict, target_seed: dict | None = None) -> bytes:
    keys, nibbles, tokens = [], [], []
    target_seed = target_seed or {}
    for entry in dst_types:
        _emit_token_len(tokens, len(entry["parts"]))
        for part in entry["parts"]:
            if part in target_seed:
                val = target_seed[part]
            else:
                values = target[part]["values"]
                val = values[min(values)]
            nibbles.append(0)
            if target[part]["kind"] == "quat":
                keys.append(pack_quat48(val))
            else:
                keys.append(pack_vec3_48(val, entry["range"]))
    return _pack_frame(keys, nibbles, tokens)


def _verify_converted(out_bytes: bytes, dst_skel: dict, expected: dict,
                      expected_constants: dict | None = None,
                      expected_seed: dict | None = None) -> dict:
    """Re-parse the compiled clip: tiling, time references, seedFrame, constants and value fidelity."""
    expected_constants = expected_constants or {}
    parsed = parse_ps4_or_demo_ani(out_bytes, dst_skel)
    frames = parsed["frames"]
    keyed: dict[int, list] = {}
    for f, frame in enumerate(frames):
        for part, cache_index, nibble, key in frame["decoded"]:
            keyed.setdefault(part, []).append(f)
    checked = violations = 0
    last = len(frames) - 1
    expected_last_nib = len(frames) % 16
    for f, frame in enumerate(frames):
        if f == last:
            for _part, _ci, nibble, _key in frame["decoded"]:
                checked += 1
                if nibble != expected_last_nib:
                    violations += 1
            continue
        for part, cache_index, nibble, key in frame["decoded"]:
            later = [g for g in keyed.get(part, []) if g > f]
            base = (f + 1) if f % 16 == 15 else (f - f % 16)
            checked += 1
            if not later or later[0] != base + nibble:
                violations += 1
    missing = 0
    for f in sorted({0} | set(range(15, len(frames), 16)) | {last}):
        present = {part for part, *_ in frames[f]["decoded"]}
        missing += len(set(expected) - present)
    max_quat_err = 0.0
    max_vec_err = 0.0
    compared = 0
    for f, frame in enumerate(frames):
        for part, cache_index, nibble, key in frame["decoded"]:
            info = expected.get(part)
            if info is None or f not in info["values"]:
                continue
            want = info["values"][f]
            if info["kind"] == "quat":
                max_quat_err = max(max_quat_err, quat_angle_deg(unpack_quat48(key), want))
            else:
                got = unpack_vec3_48(key, parsed["cacheTypes"][cache_index]["range"])
                max_vec_err = max(max_vec_err, max(abs(a - b) for a, b in zip(got, want)))
            compared += 1
    if expected_seed and parsed["seedFrame"] is not None:
        seed_present = set()
        for part, cache_index, nibble, key in parsed["seedFrame"]["decoded"]:
            seed_present.add(part)
            want = expected_seed.get(part)
            info = expected.get(part)
            if want is None or info is None:
                continue
            if info["kind"] == "quat":
                max_quat_err = max(max_quat_err, quat_angle_deg(unpack_quat48(key), want))
            else:
                got = unpack_vec3_48(key, parsed["cacheTypes"][cache_index]["range"])
                max_vec_err = max(max_vec_err, max(abs(a - b) for a, b in zip(got, want)))
            compared += 1
        missing += len(set(expected_seed) - seed_present)
    const_bits = sorted(set(_bits(parsed["masks"][1])))
    decoded_consts = _decode_constant_parts(parsed, dst_skel)
    const_mismatch = len(const_bits) != len(expected_constants)
    for bit, dec in zip(const_bits, decoded_consts):
        want_info = expected_constants.get(bit)
        if want_info is None:
            const_mismatch = True
            continue
        want = want_info["value"]
        if want_info["kind"] == "quat":
            max_quat_err = max(max_quat_err, quat_angle_deg(dec["value"], want))
        else:
            max_vec_err = max(max_vec_err, max(abs(a - b) for a, b in zip(dec["value"], want)))
        compared += 1
    trailing = bytes.fromhex(parsed["trailingBytes"])
    trailing_ok = len(trailing) <= 15 and all(byte in (0x00, 0xFF) for byte in trailing)
    return {
        "parse": "ok", "frames": len(frames),
        "cacheTypes": [[t["name"], len(t["parts"])] for t in parsed["cacheTypes"]],
        "constantParts": len(const_bits),
        "timeReferences": checked, "timeViolations": violations,
        "partsMissingFromKeyFrames": missing,
        "valuesCompared": compared,
        "maxQuatErrorDeg": max_quat_err, "maxVecError": max_vec_err,
        "trailingPaddingBytes": len(trailing),
        "ok": (violations == 0 and missing == 0 and not const_mismatch and trailing_ok),
    }


# ---------------------------------------------------------------------------
# glTF preview export (Blender / UE inspection before EARC repacking)
# ---------------------------------------------------------------------------

def _lerp(a, b, t):
    return [x + (y - x) * t for x, y in zip(a, b)]


def _sample_track(values: dict, frame_count: int, kind: str) -> list:
    """Per-frame samples: hold before the first key, interpolate, hold after."""
    frames = sorted(values)
    out = [None] * frame_count
    first = values[frames[0]]
    for f in range(0, min(frames[0], frame_count)):
        out[f] = list(first)
    for i, f in enumerate(frames):
        nxt = frames[i + 1] if i + 1 < len(frames) else f
        span = max(1, nxt - f)
        for g in range(f, min(nxt, frame_count)):
            t = (g - f) / span
            if nxt == f:
                out[g] = list(values[f])
            elif kind == "quat":
                out[g] = quat_slerp(values[f], values[nxt], t)
            else:
                out[g] = _lerp(values[f], values[nxt], t)
    for f in range(frames[-1], frame_count):
        out[f] = list(values[frames[-1]])
    return out


def _add_view(chunks: list, views: list, blob: bytes) -> int:
    offset = sum(len(c) for c in chunks)
    pad = (-offset) % 4
    if pad:
        chunks.append(b"\x00" * pad)
        offset += pad
    views.append({"buffer": 0, "byteOffset": offset, "byteLength": len(blob)})
    chunks.append(blob)
    return len(views) - 1


def _ms_basis_quats(skel: dict) -> list | None:
    """Return normalized ``modelSpaceRotation`` per bone when ``LmPoseData`` is present.

    In ``LmSkeletalAnimUtils::CompositeSkeletalPoseImpl``, ``.ani`` keyframes
    operate in ``LmPoseData`` identity-rotation space and each bone's world
    orientation is post-multiplied by ``SkeletalAnimInfo.modelSpaceBoneRotations[i]``
    so that ``M_bind_world[i] * inv(SAI.bindPoseTransformations[i]) == I``.
    Converting exported glTF nodes & animation tracks into this skin basis via::

        q_glb[i] = conj(ms[parent]) * q_lmp[i] * ms[i]
        t_glb[i] = R(conj(ms[parent])) * t_lmp[i]

    guarantees exact world positions AND exact 3D world skinning orientations
    (``M_bind_world * IBM_gmdl == I`` on all 669 bones, including 180-deg flipped
    roll/calf helper bones) in glTF 2.0, Noesis, and Blender.
    """
    if not skel.get("hasLmPoseData"):
        return None
    return [quat_normalize(b["modelSpaceRotation"]) for b in skel["bones"]]


def _to_glb_local_rot(q_lmp, bone_index: int, skel: dict, ms: list | None) -> list:
    if ms is None:
        return quat_normalize(q_lmp)
    p = skel["bones"][bone_index]["parent"]
    ms_p = ms[p] if p >= 0 else [0.0, 0.0, 0.0, 1.0]
    return quat_normalize(quat_mul(quat_mul(quat_conj(ms_p), q_lmp), ms[bone_index]))


def _to_glb_local_trans(t_lmp, bone_index: int, skel: dict, ms: list | None) -> list:
    if ms is None:
        return list(t_lmp)
    p = skel["bones"][bone_index]["parent"]
    if p < 0:
        return list(t_lmp)
    return quat_rotate(quat_conj(ms[p]), t_lmp)


def _enforce_quat_continuity(quats: list) -> list:
    """Flip consecutive quaternions so adjacent samples stay in the same hemisphere."""
    if not quats:
        return quats
    out = [list(quats[0])]
    for q in quats[1:]:
        prev = out[-1]
        dot = sum(a * b for a, b in zip(prev, q))
        out.append([-c for c in q] if dot < 0.0 else list(q))
    return out


def _all_skeleton_bones(skel: dict) -> list:
    """Animated bones (0..boneCount-1) followed by full-skeleton extra bones if present."""
    extra = skel.get("extraBones") or []
    return skel["bones"] + extra if extra else skel["bones"]


def _build_skeleton_nodes(skel: dict) -> list:
    all_bones = _all_skeleton_bones(skel)
    children: dict[int, list[int]] = {}
    for bone in all_bones:
        if bone["parent"] >= 0:
            children.setdefault(bone["parent"], []).append(bone["index"])
    ms = _ms_basis_quats(skel)
    nodes = []
    for bone in all_bones:
        bi = bone["index"]
        scale = bone.get("scale") or [1.0, 1.0, 1.0]
        if bone.get("alreadySkinSpace"):
            trans = list(bone["translation"])
            rot = quat_normalize(bone["rotation"])
        else:
            trans = _to_glb_local_trans(bone["translation"], bi, skel, ms)
            rot = _to_glb_local_rot(bone["rotation"], bi, skel, ms)
        node = {"name": bone["name"],
                "translation": [round(v, 7) for v in trans],
                "rotation": [round(v, 9) for v in rot],
                "scale": [round(v, 7) for v in scale]}
        if bi in children:
            node["children"] = sorted(children[bi])
        nodes.append(node)
    return nodes


def _extract_ani_glb_channels(ani: dict, skel: dict, chunks: list, views: list,
                              accessors: list) -> tuple[list, list]:
    """Sample all ``.ani`` tracks (including ``mask[1]`` constants) into glTF channels."""
    fps = ani["keyframeFPS"] or 30
    frame_count = ani["frameCount"]
    ms = _ms_basis_quats(skel)
    rot_tracks: dict[int, dict] = {}
    trans_tracks: dict[int, dict] = {}
    scale_tracks: dict[int, dict] = {}
    const_bits = sorted(set(_bits(ani["masks"][1])))
    for bit, const in zip(const_bits, _decode_constant_parts(ani, skel)):
        kind, bone = skel["partKeys"][bit]
        if kind in ("root_rot", "skel_rot"):
            rot_tracks.setdefault(bone, {})[0] = list(const["value"])
        elif kind in ("root_trans", "skel_trans"):
            trans_tracks.setdefault(bone, {})[0] = list(const["value"])
        elif kind == "scale":
            scale_tracks.setdefault(bone, {})[0] = list(const["value"])
    seed = ani.get("seedFrame")
    use_engine_timeline = bool(seed is not None and seed.get("decoded"))
    if use_engine_timeline:
        # Match LmSimplePlaybackCache::SeedCacheForTimeZero & UpdateCacheTime verbatim:
        # seedFrame holds frame 0 (t=0); each key in frames[f] (f < last) stores the
        # target pose at target_f = base + nibble; frames[last] holds the final pose.
        for part, cache_index, _nibble, key in seed["decoded"]:
            kind, bone = skel["partKeys"][part]
            if kind in ("root_rot", "skel_rot"):
                rot_tracks.setdefault(bone, {})[0] = unpack_quat48(key)
            elif kind in ("root_trans", "skel_trans"):
                trans_tracks.setdefault(bone, {})[0] = unpack_vec3_48(
                    key, ani["cacheTypes"][cache_index]["range"])
            elif kind == "scale":
                scale_tracks.setdefault(bone, {})[0] = unpack_vec3_48(
                    key, ani["cacheTypes"][cache_index]["range"])
        last_f = frame_count - 1
        for f, frame in enumerate(ani["frames"]):
            base = (f + 1) if (f % 16 == 15) else (f - (f % 16))
            for part, cache_index, nibble, key in frame["decoded"]:
                kind, bone = skel["partKeys"][part]
                if f < last_f:
                    target_f = min(last_f, base + nibble)
                    if kind in ("root_rot", "skel_rot"):
                        rot_tracks.setdefault(bone, {})[target_f] = unpack_quat48(key)
                    elif kind in ("root_trans", "skel_trans"):
                        trans_tracks.setdefault(bone, {})[target_f] = unpack_vec3_48(
                            key, ani["cacheTypes"][cache_index]["range"])
                    elif kind == "scale":
                        scale_tracks.setdefault(bone, {})[target_f] = unpack_vec3_48(
                            key, ani["cacheTypes"][cache_index]["range"])
                else:
                    if kind in ("root_rot", "skel_rot"):
                        rot_tracks.setdefault(bone, {}).setdefault(last_f, unpack_quat48(key))
                    elif kind in ("root_trans", "skel_trans"):
                        trans_tracks.setdefault(bone, {}).setdefault(
                            last_f, unpack_vec3_48(key, ani["cacheTypes"][cache_index]["range"]))
                    elif kind == "scale":
                        scale_tracks.setdefault(bone, {}).setdefault(
                            last_f, unpack_vec3_48(key, ani["cacheTypes"][cache_index]["range"]))
    else:
        for f, frame in enumerate(ani["frames"]):
            for part, cache_index, nibble, key in frame["decoded"]:
                kind, bone = skel["partKeys"][part]
                if kind in ("root_rot", "skel_rot"):
                    rot_tracks.setdefault(bone, {})[f] = unpack_quat48(key)
                elif kind in ("root_trans", "skel_trans"):
                    trans_tracks.setdefault(bone, {})[f] = unpack_vec3_48(
                        key, ani["cacheTypes"][cache_index]["range"])
                elif kind == "scale":
                    scale_tracks.setdefault(bone, {})[f] = unpack_vec3_48(
                        key, ani["cacheTypes"][cache_index]["range"])
    times = [round(f / fps, 6) for f in range(frame_count)]
    times_view = _add_view(chunks, views, struct.pack(f"<{len(times)}f", *times))
    accessors.append({"bufferView": times_view, "componentType": 5126,
                      "count": len(times), "type": "SCALAR",
                      "min": [times[0]], "max": [times[-1]]})
    time_accessor = len(accessors) - 1
    samplers, channels = [], []
    for bone, values in sorted(rot_tracks.items()):
        sampled = _sample_track(values, frame_count, "quat")
        converted = _enforce_quat_continuity(
            [_to_glb_local_rot(q, bone, skel, ms) for q in sampled])
        flat = [c for q in converted for c in q]
        view = _add_view(chunks, views, struct.pack(f"<{len(flat)}f", *flat))
        accessors.append({"bufferView": view, "componentType": 5126,
                          "count": frame_count, "type": "VEC4"})
        samplers.append({"input": time_accessor, "output": len(accessors) - 1,
                         "interpolation": "LINEAR"})
        channels.append({"sampler": len(samplers) - 1,
                         "target": {"node": bone, "path": "rotation"}})
    for bone, values in sorted(trans_tracks.items()):
        sampled = _sample_track(values, frame_count, "vec3")
        converted = [_to_glb_local_trans(v, bone, skel, ms) for v in sampled]
        flat = [c for v in converted for c in v]
        view = _add_view(chunks, views, struct.pack(f"<{len(flat)}f", *flat))
        accessors.append({"bufferView": view, "componentType": 5126,
                          "count": frame_count, "type": "VEC3"})
        samplers.append({"input": time_accessor, "output": len(accessors) - 1,
                         "interpolation": "LINEAR"})
        channels.append({"sampler": len(samplers) - 1,
                         "target": {"node": bone, "path": "translation"}})
    for bone, values in sorted(scale_tracks.items()):
        flat = [c for v in _sample_track(values, frame_count, "vec3") for c in v]
        view = _add_view(chunks, views, struct.pack(f"<{len(flat)}f", *flat))
        accessors.append({"bufferView": view, "componentType": 5126,
                          "count": frame_count, "type": "VEC3"})
        samplers.append({"input": time_accessor, "output": len(accessors) - 1,
                         "interpolation": "LINEAR"})
        channels.append({"sampler": len(samplers) - 1,
                         "target": {"node": bone, "path": "scale"}})
    return samplers, channels


def export_amdl_bindpose_glb(amdl_bytes, out_glb, *,
                             amdl: dict | None = None) -> dict:
    """Export an `.amdl` static bind pose (0 animation tracks) as a ``.glb``."""
    from . import license_guardrails
    from .gmdl_to_gltf import export_gltf, validate_gltf_structure

    skel = amdl if amdl is not None else parse_amdl_skeleton(amdl_bytes)
    nodes = _build_skeleton_nodes(skel)
    bin_bytes = b"\x00\x00\x00\x00"
    gltf = {
        "asset": {"version": "2.0",
                  "generator": "FFXVLE ani_cross_build (tools/assets/ani_cross_build.py)"},
        "scene": 0,
        "scenes": [{"nodes": [b["index"] for b in skel["bones"] if b["parent"] < 0]}],
        "nodes": nodes,
        "buffers": [{"byteLength": len(bin_bytes)}],
        "extras": {"ffxv_source": {"format": "amdl-bindpose", "skeleton": "amdl",
                                   "bindPoseSource": skel.get("bindPoseSource", "LmPoseData"),
                                   "skinBasis": "modelSpaceBoneRotations" if skel.get("hasLmPoseData") else "local",
                                   "boneCount": skel["boneCount"]}},
    }
    license_guardrails.attach_license(gltf)
    problems = validate_gltf_structure(gltf, bin_bytes)
    if problems:
        raise AniCrossBuildError("glTF validation failed: " + "; ".join(problems[:5]))
    written = export_gltf(gltf, bin_bytes, Path(out_glb).parent, Path(out_glb).stem, fmt="glb")
    return {"glb": str(out_glb), "bones": len(nodes), "channels": 0,
            "frames": 0, "validation": "ok", **written["outputs"]}


def export_converted_ani_preview_glb(converted_ani_bytes: bytes, dst_amdl_bytes,
                                     out_glb, *, name: str | None = None,
                                     dst_amdl: dict | None = None) -> dict:
    """Export a converted (or native) clip bound to the target `.amdl` as a ``.glb``.

    Skeleton-only (no meshes): bone nodes and animation tracks are converted from
    ``LmPoseData`` space into ``SkeletalAnimInfo.modelSpaceBoneRotations`` skin
    space (matching ``LmSkeletalAnimUtils::CompositeSkeletalPoseImpl``) so that
    ``M_bind_world * IBM_gmdl == I`` on all bones and pairing the ``.glb`` onto
    ``nh16_000.gmdl.gfxbin`` in Noesis / Blender deforms cleanly without limb
    twisting or pinching.
    """
    from . import license_guardrails
    from .gmdl_to_gltf import export_gltf, validate_gltf_structure

    skel = dst_amdl if dst_amdl is not None else parse_amdl_skeleton(dst_amdl_bytes)
    ani = parse_ps4_or_demo_ani(converted_ani_bytes, skel)
    fps = ani["keyframeFPS"] or 30
    frame_count = ani["frameCount"]
    clip_name = name or Path(str(out_glb)).stem
    nodes = _build_skeleton_nodes(skel)
    chunks: list[bytes] = []
    views: list[dict] = []
    accessors: list[dict] = []
    samplers, channels = _extract_ani_glb_channels(ani, skel, chunks, views, accessors)
    bin_bytes = b"".join(chunks) or b"\x00\x00\x00\x00"
    gltf = {
        "asset": {"version": "2.0",
                  "generator": "FFXVLE ani_cross_build (tools/assets/ani_cross_build.py)"},
        "scene": 0,
        "scenes": [{"nodes": [b["index"] for b in skel["bones"] if b["parent"] < 0]}],
        "nodes": nodes,
        "buffers": [{"byteLength": len(bin_bytes)}],
        "extras": {"ffxv_source": {"format": "ani-retargeted", "skeleton": "amdl",
                                   "bindPoseSource": skel.get("bindPoseSource", "LmPoseData"),
                                   "skinBasis": "modelSpaceBoneRotations" if skel.get("hasLmPoseData") else "local",
                                   "boneCount": skel["boneCount"]}},
    }
    if channels:
        gltf["animations"] = [{
            "name": clip_name, "channels": channels, "samplers": samplers,
            "extras": {"ffxv_ani": {
                "durationSeconds": round(ani["durationSeconds"], 6),
                "keyframeFPS": fps, "frameCount": frame_count,
                "version": ani["version"], "id": ani["id"],
                "absoluteMode": ani["absoluteMode"],
                "cacheTypes": [[t["name"], len(t["parts"]), t["range"]]
                               for t in ani["cacheTypes"]]}}}]
        gltf["accessors"] = accessors
        gltf["bufferViews"] = views
    license_guardrails.attach_license(gltf)
    problems = validate_gltf_structure(gltf, bin_bytes)
    if problems:
        raise AniCrossBuildError("glTF validation failed: " + "; ".join(problems[:5]))
    written = export_gltf(gltf, bin_bytes, Path(out_glb).parent, Path(out_glb).stem, fmt="glb")
    return {"glb": str(out_glb), "bones": len(nodes), "channels": len(channels),
            "frames": frame_count, "validation": "ok", **written["outputs"]}


def export_skinned_ani_glb(converted_ani_bytes: bytes, dst_amdl_bytes,
                           gmdl_bytes: bytes, gpubin_bytes: bytes,
                           out_glb, *, name: str | None = None,
                           dst_amdl: dict | None = None,
                           lod0_only: bool = True,
                           parsed_gmdl: dict | None = None) -> dict:
    """Export a self-contained skinned ``.glb`` (``.gmdl`` mesh + ``.amdl`` skin + ``.ani``).

    Maps each ``gmdl["bones"]`` entry by name onto the ``.amdl`` skeleton node
    indices (including full-skeleton after-Bonamik bones ``boneCount..full-1``
    when present, e.g. Retail PC ``nh00.amdl`` hair/cloth bones), embeds
    ``SkeletalAnimInfo.bindPoseTransformations`` directly as column-major glTF
    ``inverseBindMatrices``, unpacks ``POSITION``/``NORMAL``/``TEXCOORD_0``/
    ``JOINTS_0..1``/``WEIGHTS_0..1`` from ``.gpubin``, and attaches the
    ``SAI``-skin-space animation tracks.  When ``lod0_only`` is True (default)
    and the ``.gmdl`` contains LOD0 meshes (``lodNear == 0.0``), lower LODs are
    omitted so meshes do not stack on top of each other in Noesis/Blender.
    """
    from . import license_guardrails
    from .gmdl_to_gltf import export_gltf, parse_gmdl, validate_gltf_structure

    skel = dst_amdl if dst_amdl is not None else parse_amdl_skeleton(dst_amdl_bytes)
    ani = parse_ps4_or_demo_ani(converted_ani_bytes, skel)
    gmdl = parsed_gmdl if parsed_gmdl is not None else parse_gmdl(gmdl_bytes)
    fps = ani["keyframeFPS"] or 30
    frame_count = ani["frameCount"]
    clip_name = name or Path(str(out_glb)).stem

    all_bones = _all_skeleton_bones(skel)
    bone_by_name = {b["name"]: b["index"] for b in all_bones}
    joint_nodes = []
    bone_id_to_slot: dict[int, int] = {}
    for slot, gb in enumerate(gmdl["bones"]):
        idx = bone_by_name.get(gb["name"])
        if idx is None:
            raise AniCrossBuildError("gmdl bone %r missing from target .amdl" % (gb["name"],))
        joint_nodes.append(idx)
        lod_idx = gb.get("lodIndex", 0xFFFFFFFF)
        bone_id = slot if lod_idx == 0xFFFFFFFF else (lod_idx >> 16)
        bone_id_to_slot[bone_id] = slot

    nodes = _build_skeleton_nodes(skel)
    chunks: list[bytes] = []
    views: list[dict] = []
    accessors: list[dict] = []

    # Inverse bind matrices: FFXV row-major row-vector 4x4 (translation in [12:15])
    # is memory-identical to glTF 2.0 column-major column-vector MAT4.
    ibm_blob = bytearray()
    for pci in joint_nodes:
        mat = all_bones[pci]["inverseBindMatrix"]
        if mat is None:
            mat = [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0,
                   0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0]
        ibm_blob += struct.pack("<16f", *mat)
    ibm_view = _add_view(chunks, views, bytes(ibm_blob))
    accessors.append({"bufferView": ibm_view, "componentType": 5126,
                      "count": len(joint_nodes), "type": "MAT4"})
    ibm_accessor = len(accessors) - 1

    # Distinct neutral PBR materials for visual inspection of skin vs clothing vs hair.
    materials = [
        {"name": "skin", "doubleSided": True,
         "pbrMetallicRoughness": {"baseColorFactor": [0.85, 0.68, 0.56, 1.0],
                                  "metallicFactor": 0.0, "roughnessFactor": 0.85}},
        {"name": "cloth", "doubleSided": True,
         "pbrMetallicRoughness": {"baseColorFactor": [0.22, 0.23, 0.26, 1.0],
                                  "metallicFactor": 0.05, "roughnessFactor": 0.9}},
        {"name": "hair", "doubleSided": True,
         "pbrMetallicRoughness": {"baseColorFactor": [0.14, 0.14, 0.16, 1.0],
                                  "metallicFactor": 0.0, "roughnessFactor": 0.75}},
    ]

    all_meshes = [(obj, m) for obj in gmdl["meshObjects"] for m in obj["meshes"]]
    has_lod0 = any(m.get("lodNear", 0.0) == 0.0 for _obj, m in all_meshes)

    meshes_out = []
    mesh_node_indices = []
    for obj, m in all_meshes:
        if lod0_only and has_lod0 and m.get("lodNear", 0.0) > 0.0:
            continue
        vc = m["vertexCount"]
        if vc == 0 or m["faceIndicesCount"] == 0:
            continue
        st0 = m["vertexStreams"][0]
        elems0 = {e["semantic"]: e for e in st0["elements"]}
        v0_off = m["vertexBufferOffset"] + st0["startOffset"]
        stride0 = st0["stride"]
        pos_off = elems0["POSITION0"]["offset"]
        bi0_off = elems0.get("BLENDINDICES0", {}).get("offset")
        bi1_off = elems0.get("BLENDINDICES1", {}).get("offset")
        bw0_off = elems0.get("BLENDWEIGHT0", {}).get("offset")
        bw1_off = elems0.get("BLENDWEIGHT1", {}).get("offset")
        has_second_weights = (bi1_off is not None and bw1_off is not None)

        pos_buf = bytearray(12 * vc)
        j0_buf = bytearray(8 * vc)
        w0_buf = bytearray(16 * vc)
        j1_buf = bytearray(8 * vc) if has_second_weights else None
        w1_buf = bytearray(16 * vc) if has_second_weights else None
        pmin = [float("inf"), float("inf"), float("inf")]
        pmax = [float("-inf"), float("-inf"), float("-inf")]

        for vi in range(vc):
            base = v0_off + vi * stride0
            px, py, pz = struct.unpack_from("<3f", gpubin_bytes, base + pos_off)
            struct.pack_into("<3f", pos_buf, 12 * vi, px, py, pz)
            if px < pmin[0]: pmin[0] = px
            if py < pmin[1]: pmin[1] = py
            if pz < pmin[2]: pmin[2] = pz
            if px > pmax[0]: pmax[0] = px
            if py > pmax[1]: pmax[1] = py
            if pz > pmax[2]: pmax[2] = pz
            if bi0_off is not None and bw0_off is not None:
                raw_bi0 = struct.unpack_from("<4H", gpubin_bytes, base + bi0_off)
                bw0 = struct.unpack_from("<4B", gpubin_bytes, base + bw0_off)
                bi0 = tuple(bone_id_to_slot.get(j, 0) if w > 0 else 0
                            for j, w in zip(raw_bi0, bw0))
                if has_second_weights:
                    raw_bi1 = struct.unpack_from("<4H", gpubin_bytes, base + bi1_off)
                    bw1 = struct.unpack_from("<4B", gpubin_bytes, base + bw1_off)
                    bi1 = tuple(bone_id_to_slot.get(j, 0) if w > 0 else 0
                                for j, w in zip(raw_bi1, bw1))
                    total_w = float(sum(bw0) + sum(bw1))
                    inv_w = (1.0 / total_w) if total_w > 0.0 else 0.0
                    wf0 = [w * inv_w for w in bw0]
                    wf1 = [w * inv_w for w in bw1]
                    if total_w == 0.0:
                        wf0 = [1.0, 0.0, 0.0, 0.0]
                    struct.pack_into("<4H", j0_buf, 8 * vi, *bi0)
                    struct.pack_into("<4f", w0_buf, 16 * vi, *wf0)
                    struct.pack_into("<4H", j1_buf, 8 * vi, *bi1)
                    struct.pack_into("<4f", w1_buf, 16 * vi, *wf1)
                else:
                    total_w = float(sum(bw0))
                    inv_w = (1.0 / total_w) if total_w > 0.0 else 0.0
                    wf0 = [w * inv_w for w in bw0] if total_w > 0.0 else [1.0, 0.0, 0.0, 0.0]
                    struct.pack_into("<4H", j0_buf, 8 * vi, *bi0)
                    struct.pack_into("<4f", w0_buf, 16 * vi, *wf0)

        attrs = {}
        pv = _add_view(chunks, views, bytes(pos_buf))
        views[pv]["target"] = 34962
        accessors.append({"bufferView": pv, "componentType": 5126,
                          "count": vc, "type": "VEC3",
                          "min": [round(v, 6) for v in pmin],
                          "max": [round(v, 6) for v in pmax]})
        attrs["POSITION"] = len(accessors) - 1

        # Optional NORMAL0 (0x0E = XYZW8_SintN) and TEXCOORD0 (0x1A = XY16_Float)
        if len(m["vertexStreams"]) > 1:
            st1 = m["vertexStreams"][1]
            elems1 = {e["semantic"]: e for e in st1["elements"]}
            v1_off = m["vertexBufferOffset"] + st1["startOffset"]
            stride1 = st1["stride"]
            n_elem = elems1.get("NORMAL0")
            if n_elem and n_elem["format"] == 0x0E:
                norm_buf = bytearray(12 * vc)
                noff = n_elem["offset"]
                for vi in range(vc):
                    nx, ny, nz, _nw = struct.unpack_from("<4b", gpubin_bytes,
                                                         v1_off + vi * stride1 + noff)
                    nl = math.sqrt(nx * nx + ny * ny + nz * nz)
                    if nl > 0.0:
                        struct.pack_into("<3f", norm_buf, 12 * vi,
                                         nx / nl, ny / nl, nz / nl)
                    else:
                        struct.pack_into("<3f", norm_buf, 12 * vi, 0.0, 1.0, 0.0)
                nv = _add_view(chunks, views, bytes(norm_buf))
                views[nv]["target"] = 34962
                accessors.append({"bufferView": nv, "componentType": 5126,
                                  "count": vc, "type": "VEC3"})
                attrs["NORMAL"] = len(accessors) - 1
            uv_elem = elems1.get("TEXCOORD0")
            if uv_elem and uv_elem["format"] == 0x1A:
                uv_buf = bytearray(8 * vc)
                uoff = uv_elem["offset"]
                for vi in range(vc):
                    u, v = struct.unpack_from("<2e", gpubin_bytes,
                                              v1_off + vi * stride1 + uoff)
                    if not math.isfinite(u): u = 0.0
                    if not math.isfinite(v): v = 0.0
                    struct.pack_into("<2f", uv_buf, 8 * vi, u, v)
                uvv = _add_view(chunks, views, bytes(uv_buf))
                views[uvv]["target"] = 34962
                accessors.append({"bufferView": uvv, "componentType": 5126,
                                  "count": vc, "type": "VEC2"})
                attrs["TEXCOORD_0"] = len(accessors) - 1

        if bi0_off is not None and bw0_off is not None:
            j0v = _add_view(chunks, views, bytes(j0_buf))
            views[j0v]["target"] = 34962
            accessors.append({"bufferView": j0v, "componentType": 5123,
                              "count": vc, "type": "VEC4"})
            attrs["JOINTS_0"] = len(accessors) - 1
            w0v = _add_view(chunks, views, bytes(w0_buf))
            views[w0v]["target"] = 34962
            accessors.append({"bufferView": w0v, "componentType": 5126,
                              "count": vc, "type": "VEC4"})
            attrs["WEIGHTS_0"] = len(accessors) - 1
            if has_second_weights:
                j1v = _add_view(chunks, views, bytes(j1_buf))
                views[j1v]["target"] = 34962
                accessors.append({"bufferView": j1v, "componentType": 5123,
                                  "count": vc, "type": "VEC4"})
                attrs["JOINTS_1"] = len(accessors) - 1
                w1v = _add_view(chunks, views, bytes(w1_buf))
                views[w1v]["target"] = 34962
                accessors.append({"bufferView": w1v, "componentType": 5126,
                                  "count": vc, "type": "VEC4"})
                attrs["WEIGHTS_1"] = len(accessors) - 1

        icnt = m["faceIndicesCount"]
        idx_comp = 5123 if m["faceIndexType"] == 0 else 5125
        idx_size = 2 if idx_comp == 5123 else 4
        idx_blob = gpubin_bytes[m["faceIndexBufferOffset"]:
                                m["faceIndexBufferOffset"] + icnt * idx_size]
        iv = _add_view(chunks, views, idx_blob)
        views[iv]["target"] = 34963
        accessors.append({"bufferView": iv, "componentType": idx_comp,
                          "count": icnt, "type": "SCALAR"})
        idx_acc = len(accessors) - 1

        mname = m["name"] or obj["name"]
        mat_idx = 0 if any(k in mname.lower() for k in ("body", "face", "eye", "mouth")) else (
            2 if "hair" in mname.lower() else 1)
        mesh_idx = len(meshes_out)
        meshes_out.append({
            "name": mname,
            "primitives": [{"attributes": attrs, "indices": idx_acc,
                            "mode": 4, "material": mat_idx}],
        })
        mesh_node_indices.append(len(nodes))
        nodes.append({"name": mname, "mesh": mesh_idx, "skin": 0})

    samplers, channels = _extract_ani_glb_channels(ani, skel, chunks, views, accessors)
    root_bones = [b["index"] for b in all_bones if b["parent"] < 0]
    bin_bytes = b"".join(chunks) or b"\x00\x00\x00\x00"
    gltf = {
        "asset": {"version": "2.0",
                  "generator": "FFXVLE ani_cross_build (tools/assets/ani_cross_build.py)"},
        "scene": 0,
        "scenes": [{"nodes": root_bones + mesh_node_indices}],
        "nodes": nodes,
        "meshes": meshes_out,
        "materials": materials,
        "skins": [{"name": f"{gmdl.get('name') or 'ffxv'}_skin",
                   "skeleton": root_bones[0] if root_bones else 0,
                   "joints": joint_nodes,
                   "inverseBindMatrices": ibm_accessor}],
        "accessors": accessors,
        "bufferViews": views,
        "buffers": [{"byteLength": len(bin_bytes)}],
        "extras": {"ffxv_source": {"format": "ani-retargeted-skinned",
                                   "model": gmdl.get("name"),
                                   "bindPoseSource": skel.get("bindPoseSource", "LmPoseData"),
                                   "skinBasis": "modelSpaceBoneRotations" if skel.get("hasLmPoseData") else "local",
                                   "boneCount": len(all_bones),
                                   "animatedBoneCount": skel["boneCount"],
                                   "weightedJointCount": len(joint_nodes),
                                   "meshCount": len(meshes_out)}},
    }
    if channels:
        gltf["animations"] = [{
            "name": clip_name, "channels": channels, "samplers": samplers,
            "extras": {"ffxv_ani": {
                "durationSeconds": round(ani["durationSeconds"], 6),
                "keyframeFPS": fps, "frameCount": frame_count,
                "version": ani["version"], "id": ani["id"],
                "absoluteMode": ani["absoluteMode"],
                "cacheTypes": [[t["name"], len(t["parts"]), t["range"]]
                               for t in ani["cacheTypes"]]}}}]
    license_guardrails.attach_license(gltf)
    problems = validate_gltf_structure(gltf, bin_bytes)
    if problems:
        raise AniCrossBuildError("glTF validation failed: " + "; ".join(problems[:5]))
    written = export_gltf(gltf, bin_bytes, Path(out_glb).parent, Path(out_glb).stem, fmt="glb")
    return {"glb": str(out_glb), "bones": len(all_bones), "joints": len(joint_nodes),
            "meshes": len(meshes_out), "channels": len(channels),
            "frames": frame_count, "validation": "ok", **written["outputs"]}


def _resolve_companion_gpubin(gmdl_path: Path, gpubin_path=None) -> Path:
    """Resolve the companion ``.gpubin`` for a ``.gmdl.gfxbin`` (or ``.gmdl``)."""
    if gpubin_path is not None:
        p = Path(gpubin_path)
        if not p.is_file():
            raise AniCrossBuildError("gpubin file not found: %s" % p)
        return p
    name = gmdl_path.name
    candidates = []
    if name.lower().endswith(".gmdl.gfxbin"):
        candidates.append(gmdl_path.with_name(name[:-len(".gmdl.gfxbin")] + ".gpubin"))
    candidates.append(gmdl_path.with_suffix(".gpubin"))
    for cand in candidates:
        if cand.is_file():
            return cand
    raise AniCrossBuildError(
        "companion .gpubin not found next to %s (tried: %s)"
        % (gmdl_path.name, ", ".join(c.name for c in candidates)))


def convert_ps4_ani_to_glb(
    ani_path,
    src_amdl_path,
    out_glb_path,
    *,
    target_amdl_path=None,
    gmdl_path=None,
    gpubin_path=None,
    build_profile: str = "auto",
    also_export_pc_ani: bool = False,
    out_ani_path=None,
    donor_pc_ani_path=None,
    retarget_mode: str = "auto",
    ani_bytes: bytes | None = None,
    clip_name: str | None = None,
    src_amdl_cache: dict | None = None,
    dst_amdl_cache: dict | None = None,
    gmdl_cache: tuple | None = None,
    lod0_only: bool = True,
) -> dict:
    """High-level converter: Episode Duscae / Platinum Demo / Retail PC `.ani` -> `.glb`.

    Supports three workflows automatically:
    1. **Native `.glb` preview** (``target_amdl_path=None``): decodes the source
       ``.ani`` directly onto ``src_amdl_path`` and exports a validator-clean ``.glb``.
    2. **Retargeted PC `.glb` (+ optional Retail PC `.ani`)** (``target_amdl_path``
       provided): retargets the animation onto the target skeleton in full 3D world
       orientation + position, writes a Retail PC ``.ani`` when
       ``also_export_pc_ani=True``, and exports the retargeted ``.glb``.
    3. **Self-contained Skinned `.glb`** (``gmdl_path`` provided): locates the
       companion ``.gpubin`` automatically (or uses ``gpubin_path``) and embeds the
       full skinned character mesh + skeleton + animation so Noesis opens directly
       into an animated character preview.
    """
    if build_profile not in BUILD_PROFILES:
        raise AniCrossBuildError("unknown build_profile %r" % (build_profile,))
    out_glb = Path(out_glb_path)
    out_glb.parent.mkdir(parents=True, exist_ok=True)
    raw_ani = ani_bytes if ani_bytes is not None else Path(ani_path).read_bytes()
    ani_meta = detect_ani_build_profile(raw_ani)
    resolved_profile = ani_meta["profile"] if build_profile == "auto" else build_profile
    src_skel = (
        src_amdl_cache if src_amdl_cache is not None
        else parse_amdl_skeleton(Path(src_amdl_path).read_bytes(), build_profile=build_profile)
    )
    resolved_clip_name = clip_name or out_glb.stem
    retarget_report = None
    exported_ani_path = None
    if target_amdl_path is not None or dst_amdl_cache is not None:
        dst_skel = (
            dst_amdl_cache if dst_amdl_cache is not None
            else parse_amdl_skeleton(Path(target_amdl_path).read_bytes())
        )
        donor_bytes = Path(donor_pc_ani_path).read_bytes() if donor_pc_ani_path else None
        active_ani_bytes, retarget_report = convert_ani_to_target_amdl(
            raw_ani, src_skel, dst_skel,
            donor_pc_ani_bytes=donor_bytes,
            retarget_mode=retarget_mode,
        )
        if not retarget_report["verification"]["ok"]:
            raise AniCrossBuildError(
                "retarget verification failed: %r" % (retarget_report["verification"],))
        if also_export_pc_ani:
            ani_out = Path(out_ani_path) if out_ani_path else out_glb.with_suffix(".ani")
            ani_out.parent.mkdir(parents=True, exist_ok=True)
            ani_out.write_bytes(active_ani_bytes)
            exported_ani_path = str(ani_out)
        active_skel = dst_skel
        mode = "retargeted"
    else:
        active_ani_bytes = raw_ani
        active_skel = src_skel
        mode = "native"

    skinned = False
    if gmdl_path is not None or gmdl_cache is not None:
        if gmdl_cache is not None:
            parsed_gmdl, gpubin_bytes = gmdl_cache
            gmdl_bytes = b""
        else:
            gp = Path(gmdl_path)
            gmdl_bytes = gp.read_bytes()
            gpubin_bytes = _resolve_companion_gpubin(gp, gpubin_path).read_bytes()
            parsed_gmdl = None
        glb_res = export_skinned_ani_glb(
            active_ani_bytes, None, gmdl_bytes, gpubin_bytes, out_glb,
            name=resolved_clip_name, dst_amdl=active_skel,
            lod0_only=lod0_only, parsed_gmdl=parsed_gmdl,
        )
        skinned = True
    else:
        glb_res = export_converted_ani_preview_glb(
            active_ani_bytes, None, out_glb,
            name=resolved_clip_name, dst_amdl=active_skel,
        )

    return {
        "glb": str(out_glb),
        "ani": exported_ani_path,
        "mode": mode,
        "skinned": skinned,
        "buildProfile": resolved_profile,
        "sourceAniVersion": ani_meta["version"],
        "sourceAmdlVersion": src_skel["version"],
        "sourceAmdlProfile": src_skel.get("buildProfile", resolved_profile),
        "frames": glb_res["frames"],
        "bones": glb_res["bones"],
        "channels": glb_res["channels"],
        "meshes": glb_res.get("meshes", 0),
        "joints": glb_res.get("joints", 0),
        "validation": glb_res["validation"],
        "license_warning": glb_res.get("license_warning"),
        "license_sidecar": glb_res.get("license_sidecar"),
        "retargetReport": retarget_report,
    }


# ---------------------------------------------------------------------------
# glTF 2.0 `.glb` -> Retail PC v0.67 `.ani` compiler (clean-room, stdlib only)
# ---------------------------------------------------------------------------

_GLB_COMP_INFO = {
    5120: ("b", 1, True, 127.0),     # BYTE
    5121: ("B", 1, False, 255.0),    # UNSIGNED_BYTE
    5122: ("h", 2, True, 32767.0),   # SHORT
    5123: ("H", 2, False, 65535.0),  # UNSIGNED_SHORT
    5125: ("I", 4, False, 4294967295.0),  # UNSIGNED_INT
    5126: ("f", 4, True, 1.0),       # FLOAT
}

_GLB_TYPE_NCOMP = {
    "SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4,
    "MAT2": 4, "MAT3": 9, "MAT4": 16,
}


def _load_glb_chunks(raw_bytes: bytes) -> tuple[dict, bytes]:
    """Parse a binary glTF 2.0 (`.glb`) container into ``(gltf_dict, bin_bytes)``."""
    if len(raw_bytes) < 20:
        raise AniCrossBuildError("truncated .glb (< 20 bytes)")
    magic, version, total_len = struct.unpack_from("<4sII", raw_bytes, 0)
    if magic != b"glTF":
        raise AniCrossBuildError("invalid .glb magic %r (expected b'glTF')" % (magic,))
    if version != 2:
        raise AniCrossBuildError("unsupported glTF version %d (expected 2)" % version)
    if total_len > len(raw_bytes):
        raise AniCrossBuildError("truncated .glb: header declares %d bytes, got %d"
                                 % (total_len, len(raw_bytes)))
    gltf = None
    bin_bytes = b""
    pos = 12
    while pos + 8 <= total_len:
        chunk_len, chunk_type = struct.unpack_from("<II", raw_bytes, pos)
        pos += 8
        if pos + chunk_len > total_len:
            raise AniCrossBuildError("truncated .glb chunk at offset %d" % (pos - 8))
        payload = raw_bytes[pos:pos + chunk_len]
        pos += chunk_len
        if chunk_type == 0x4E4F534A:        # JSON
            try:
                gltf = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise AniCrossBuildError("invalid .glb JSON chunk: %s" % exc) from exc
        elif chunk_type == 0x004E4942:      # BIN
            bin_bytes = payload
    if gltf is None:
        raise AniCrossBuildError(".glb missing required JSON chunk")
    if not bin_bytes:
        buffers = gltf.get("buffers") or []
        if buffers and isinstance(buffers[0].get("uri"), str):
            uri = buffers[0]["uri"]
            if uri.startswith("data:") and "," in uri:
                try:
                    bin_bytes = base64.b64decode(uri.split(",", 1)[1])
                except ValueError as exc:
                    raise AniCrossBuildError("invalid embedded base64 buffer: %s" % exc) from exc
    return gltf, bin_bytes


def _glb_read_accessor(gltf: dict, bin_bytes: bytes, accessor_index: int) -> list:
    """Decode any glTF 2.0 accessor (handling byteStride, normalized ints, and sparse)."""
    accessors = gltf.get("accessors") or []
    if not (0 <= accessor_index < len(accessors)):
        raise AniCrossBuildError("accessor index %d out of range" % accessor_index)
    acc = accessors[accessor_index]
    comp_type = acc["componentType"]
    if comp_type not in _GLB_COMP_INFO:
        raise AniCrossBuildError("unsupported glTF componentType %r" % (comp_type,))
    fmt_c, comp_size, signed, norm_div = _GLB_COMP_INFO[comp_type]
    acc_type = acc["type"]
    if acc_type not in _GLB_TYPE_NCOMP:
        raise AniCrossBuildError("unsupported glTF accessor type %r" % (acc_type,))
    ncomp = _GLB_TYPE_NCOMP[acc_type]
    count = int(acc["count"])
    normalized = bool(acc.get("normalized", False)) and comp_type != 5126

    def _norm(val):
        if not normalized:
            return float(val) if comp_type == 5126 else val
        f = val / norm_div
        return max(-1.0, f) if signed else f

    if "bufferView" in acc:
        views = gltf.get("bufferViews") or []
        bv_idx = acc["bufferView"]
        if not (0 <= bv_idx < len(views)):
            raise AniCrossBuildError("bufferView index %d out of range" % bv_idx)
        bv = views[bv_idx]
        base_off = int(bv.get("byteOffset", 0)) + int(acc.get("byteOffset", 0))
        elem_size = comp_size * ncomp
        stride = int(bv.get("byteStride", 0)) or elem_size
        if stride < elem_size:
            raise AniCrossBuildError("invalid bufferView byteStride %d < %d" % (stride, elem_size))
        needed = base_off + (stride * (count - 1) + elem_size if count > 0 else 0)
        if needed > len(bin_bytes):
            raise AniCrossBuildError(
                "accessor %d overruns BIN buffer (%d > %d)" % (accessor_index, needed, len(bin_bytes)))
        if stride == elem_size:
            raw = struct.unpack_from(f"<{count * ncomp}{fmt_c}", bin_bytes, base_off)
            if ncomp == 1:
                out = [_norm(v) for v in raw] if normalized else list(raw)
            else:
                if normalized:
                    out = [[_norm(raw[i * ncomp + c]) for c in range(ncomp)] for i in range(count)]
                else:
                    out = [list(raw[i * ncomp:(i + 1) * ncomp]) for i in range(count)]
        else:
            out = []
            for i in range(count):
                vals = struct.unpack_from(f"<{ncomp}{fmt_c}", bin_bytes, base_off + i * stride)
                if ncomp == 1:
                    out.append(_norm(vals[0]) if normalized else vals[0])
                else:
                    out.append([_norm(v) for v in vals] if normalized else list(vals))
    else:
        zero = 0.0 if (comp_type == 5126 or normalized) else 0
        out = [zero] * count if ncomp == 1 else [[zero] * ncomp for _ in range(count)]

    sparse = acc.get("sparse")
    if sparse:
        scount = int(sparse["count"])
        s_idx_info = sparse["indices"]
        s_val_info = sparse["values"]
        views = gltf.get("bufferViews") or []
        idx_bv = views[s_idx_info["bufferView"]]
        idx_off = int(idx_bv.get("byteOffset", 0)) + int(s_idx_info.get("byteOffset", 0))
        idx_fmt = _GLB_COMP_INFO[s_idx_info["componentType"]][0]
        s_indices = struct.unpack_from(f"<{scount}{idx_fmt}", bin_bytes, idx_off)
        val_bv = views[s_val_info["bufferView"]]
        val_off = int(val_bv.get("byteOffset", 0)) + int(s_val_info.get("byteOffset", 0))
        s_vals = struct.unpack_from(f"<{scount * ncomp}{fmt_c}", bin_bytes, val_off)
        for k, dst_i in enumerate(s_indices):
            if 0 <= dst_i < count:
                if ncomp == 1:
                    out[dst_i] = _norm(s_vals[k]) if normalized else s_vals[k]
                else:
                    seg = s_vals[k * ncomp:(k + 1) * ncomp]
                    out[dst_i] = [_norm(v) for v in seg] if normalized else list(seg)
    return out


def _mat3_to_quat(m00: float, m01: float, m02: float,
                  m10: float, m11: float, m12: float,
                  m20: float, m21: float, m22: float) -> list:
    """Convert a 3x3 proper rotation matrix (row-major args) into unit ``[x, y, z, w]``."""
    trace = m00 + m11 + m22
    if trace > 0.0:
        s = math.sqrt(trace + 1.0) * 2.0
        w = 0.25 * s
        x = (m21 - m12) / s
        y = (m02 - m20) / s
        z = (m10 - m01) / s
    elif m00 > m11 and m00 > m22:
        s = math.sqrt(max(1e-12, 1.0 + m00 - m11 - m22)) * 2.0
        w = (m21 - m12) / s
        x = 0.25 * s
        y = (m01 + m10) / s
        z = (m02 + m20) / s
    elif m11 > m22:
        s = math.sqrt(max(1e-12, 1.0 + m11 - m00 - m22)) * 2.0
        w = (m02 - m20) / s
        x = (m01 + m10) / s
        y = 0.25 * s
        z = (m12 + m21) / s
    else:
        s = math.sqrt(max(1e-12, 1.0 + m22 - m00 - m11)) * 2.0
        w = (m10 - m01) / s
        x = (m02 + m20) / s
        y = (m12 + m21) / s
        z = 0.25 * s
    return quat_normalize([x, y, z, w])


def _decompose_glb_matrix(m: list) -> tuple[list, list, list]:
    """Decompose a glTF 2.0 column-major 4x4 matrix into ``(translation, rotation, scale)``."""
    t = [float(m[12]), float(m[13]), float(m[14])]
    c0 = [float(m[0]), float(m[1]), float(m[2])]
    c1 = [float(m[4]), float(m[5]), float(m[6])]
    c2 = [float(m[8]), float(m[9]), float(m[10])]
    sx = math.sqrt(c0[0] * c0[0] + c0[1] * c0[1] + c0[2] * c0[2])
    sy = math.sqrt(c1[0] * c1[0] + c1[1] * c1[1] + c1[2] * c1[2])
    sz = math.sqrt(c2[0] * c2[0] + c2[1] * c2[1] + c2[2] * c2[2])
    det = (c0[0] * (c1[1] * c2[2] - c1[2] * c2[1])
           - c0[1] * (c1[0] * c2[2] - c1[2] * c2[0])
           + c0[2] * (c1[0] * c2[1] - c1[1] * c2[0]))
    if det < 0.0:
        sx = -sx
    r0 = [v / sx for v in c0] if abs(sx) > 1e-12 else [1.0, 0.0, 0.0]
    r1 = [v / sy for v in c1] if abs(sy) > 1e-12 else [0.0, 1.0, 0.0]
    r2 = [v / sz for v in c2] if abs(sz) > 1e-12 else [0.0, 0.0, 1.0]
    q = _mat3_to_quat(r0[0], r1[0], r2[0],
                      r0[1], r1[1], r2[1],
                      r0[2], r1[2], r2[2])
    return t, q, [sx, sy, sz]


def _resample_glb_channel(times: list, values: list, path: str,
                          interpolation: str, frame_count: int, fps: float) -> list:
    """Resample one glTF animation sampler onto a uniform ``0..frame_count-1`` grid."""
    interp = (interpolation or "LINEAR").upper()
    if interp not in ("LINEAR", "STEP", "CUBICSPLINE"):
        raise AniCrossBuildError("unsupported glTF interpolation %r" % (interpolation,))
    n_keys = len(times)
    if n_keys == 0:
        raise AniCrossBuildError("glTF animation sampler has 0 keyframes")
    is_cubic = (interp == "CUBICSPLINE")
    expected_vals = 3 * n_keys if is_cubic else n_keys
    if len(values) < expected_vals:
        raise AniCrossBuildError(
            "glTF sampler output length %d < expected %d (%s)"
            % (len(values), expected_vals, interp))
    is_rot = (path == "rotation")

    def _key_val(k: int) -> list:
        v = values[3 * k + 1] if is_cubic else values[k]
        return quat_normalize(v) if is_rot else [float(c) for c in v]

    if n_keys == 1:
        const_v = _key_val(0)
        return [list(const_v) for _ in range(frame_count)]

    out: list[list] = []
    idx = 0
    last_key = n_keys - 1
    t_first = float(times[0])
    t_last = float(times[last_key])
    for f in range(frame_count):
        t = f / fps
        if t <= t_first + 1e-7:
            out.append(_key_val(0))
            continue
        if t >= t_last - 1e-7:
            out.append(_key_val(last_key))
            continue
        while idx + 1 < last_key and float(times[idx + 1]) <= t:
            idx += 1
        t0 = float(times[idx])
        t1 = float(times[idx + 1])
        dt = t1 - t0
        if dt <= 1e-12 or t <= t0 + 1e-7:
            out.append(_key_val(idx))
            continue
        if t >= t1 - 1e-7:
            out.append(_key_val(idx + 1))
            continue
        alpha = (t - t0) / dt
        if interp == "STEP":
            out.append(_key_val(idx))
        elif interp == "LINEAR":
            v0 = _key_val(idx)
            v1 = _key_val(idx + 1)
            out.append(quat_slerp(v0, v1, alpha) if is_rot else _lerp(v0, v1, alpha))
        else:  # CUBICSPLINE
            s = alpha
            s2 = s * s
            s3 = s2 * s
            h00 = 2.0 * s3 - 3.0 * s2 + 1.0
            h10 = s3 - 2.0 * s2 + s
            h01 = -2.0 * s3 + 3.0 * s2
            h11 = s3 - s2
            v0 = values[3 * idx + 1]
            b0 = values[3 * idx + 2]
            a1 = values[3 * (idx + 1)]
            v1 = values[3 * (idx + 1) + 1]
            if is_rot:
                # Ensure Hermite endpoints live on the same hemisphere when tangents permit
                dot_v = sum(x * y for x, y in zip(v0, v1))
                if dot_v < 0.0:
                    v1 = [-c for c in v1]
                    a1 = [-c for c in a1]
            res = [
                h00 * v0[c] + dt * h10 * b0[c] + h01 * v1[c] + dt * h11 * a1[c]
                for c in range(len(v0))
            ]
            out.append(quat_normalize(res) if is_rot else res)
    if is_rot:
        out = _enforce_quat_continuity(out)
    return out


def inspect_glb_file(path, *, fps: float = 30.0) -> list:
    """Inspect a ``.glb`` file's animations without resampling all track values."""
    p = Path(path)
    raw = p.read_bytes()
    gltf, bin_bytes = _load_glb_chunks(raw)
    nodes = gltf.get("nodes") or []
    anims = gltf.get("animations") or []
    if not anims:
        raise AniCrossBuildError("%s contains no glTF animations" % p.name)
    out = []
    for ai, anim in enumerate(anims):
        samplers = anim.get("samplers") or []
        channels = [
            ch for ch in (anim.get("channels") or [])
            if ch.get("target", {}).get("path") in ("rotation", "translation", "scale")
            and "node" in ch.get("target", {})
        ]
        max_t = 0.0
        seen_inputs: set[int] = set()
        for ch in channels:
            s_idx = ch["sampler"]
            if 0 <= s_idx < len(samplers):
                in_acc = samplers[s_idx]["input"]
                if in_acc in seen_inputs:
                    continue
                seen_inputs.add(in_acc)
                acc_meta = (gltf.get("accessors") or [])[in_acc]
                if "max" in acc_meta and acc_meta["max"]:
                    max_t = max(max_t, float(acc_meta["max"][0]))
                else:
                    ts = _glb_read_accessor(gltf, bin_bytes, in_acc)
                    if ts:
                        max_t = max(max_t, float(max(ts)))
        duration = max(0.0, max_t)
        frame_count = (int(duration * fps + 0.001) + 1) if duration > 0.0 else 1
        anim_name = anim.get("name") or (p.stem if len(anims) == 1 else "%s_%02d" % (p.stem, ai))
        clip_name = p.stem if len(anims) == 1 else "%s_%02d_%s" % (p.stem, ai, anim_name)
        disp = p.name if len(anims) == 1 else "%s :: [%02d] %s" % (p.name, ai, anim_name)
        out.append({
            "sourcePath": str(p),
            "isPka": False,
            "isGlb": True,
            "animationIndex": ai,
            "animationName": anim_name,
            "clipName": clip_name,
            "displayName": disp,
            "profile": "glb",
            "version": 2.0,
            "frameCount": frame_count,
            "durationSeconds": round(duration, 6),
            "keyframeFPS": int(round(fps)),
            "nodeCount": len(nodes),
            "channelCount": len(channels),
            "hasSkin": bool(gltf.get("skins")),
            "hasMesh": bool(gltf.get("meshes")),
            "bytesLen": len(raw),
        })
    return out


def parse_glb_animation(glb_source, *, animation_index: int = 0,
                        fps: float = 30.0) -> dict:
    """Parse a binary glTF 2.0 (`.glb`) animation and resample onto a uniform FFXV frame grid.

    Stdlib only.  Reads node hierarchy, node names, rest TRS (including ``matrix``
    decomposition), and ``rotation`` / ``translation`` / ``scale`` animation
    channels with ``LINEAR``, ``STEP``, and ``CUBICSPLINE`` interpolation.
    Enforces strict quaternion hemisphere continuity (``dot(q_prev, q_curr) >= 0``)
    across every resampled rotation track.
    """
    if fps <= 0.0:
        raise AniCrossBuildError("fps must be > 0, got %r" % (fps,))
    if isinstance(glb_source, (bytes, bytearray)):
        raw_bytes = bytes(glb_source)
        default_name = "clip"
    else:
        p = Path(glb_source)
        raw_bytes = p.read_bytes()
        default_name = p.stem
    gltf, bin_bytes = _load_glb_chunks(raw_bytes)
    raw_nodes = gltf.get("nodes") or []
    if not raw_nodes:
        raise AniCrossBuildError(".glb contains no nodes")
    n_nodes = len(raw_nodes)
    parents = [-1] * n_nodes
    children_map: dict[int, list[int]] = {}
    for idx, node in enumerate(raw_nodes):
        ch_list = list(node.get("children") or [])
        if ch_list:
            children_map[idx] = ch_list
        for c in ch_list:
            if 0 <= c < n_nodes:
                parents[c] = idx
    nodes = []
    for idx, node in enumerate(raw_nodes):
        if "matrix" in node:
            t, q, s = _decompose_glb_matrix(node["matrix"])
        else:
            t = [float(v) for v in node.get("translation", (0.0, 0.0, 0.0))]
            q = quat_normalize([float(v) for v in node.get("rotation", (0.0, 0.0, 0.0, 1.0))])
            s = [float(v) for v in node.get("scale", (1.0, 1.0, 1.0))]
        nodes.append({
            "index": idx,
            "name": node.get("name") or ("node_%d" % idx),
            "parent": parents[idx],
            "children": children_map.get(idx, []),
            "translation": t,
            "rotation": q,
            "scale": s,
        })

    anims = gltf.get("animations") or []
    if not anims:
        raise AniCrossBuildError(".glb contains no animations")
    if not (0 <= animation_index < len(anims)):
        raise AniCrossBuildError(
            "animation_index %d out of range (file has %d animations)"
            % (animation_index, len(anims)))
    anim = anims[animation_index]
    samplers = anim.get("samplers") or []
    channels = anim.get("channels") or []

    accessor_cache: dict[int, list] = {}

    def _acc(acc_idx: int) -> list:
        if acc_idx not in accessor_cache:
            accessor_cache[acc_idx] = _glb_read_accessor(gltf, bin_bytes, acc_idx)
        return accessor_cache[acc_idx]

    parsed_channels = []
    max_t = 0.0
    for ch in channels:
        target_info = ch.get("target") or {}
        path = target_info.get("path")
        if path not in ("rotation", "translation", "scale"):
            continue
        if "node" not in target_info:
            continue
        node_idx = int(target_info["node"])
        if not (0 <= node_idx < n_nodes):
            continue
        sampler = samplers[int(ch["sampler"])]
        times = _acc(int(sampler["input"]))
        values = _acc(int(sampler["output"]))
        interp = sampler.get("interpolation", "LINEAR")
        if times:
            max_t = max(max_t, float(max(times)))
        parsed_channels.append((node_idx, path, times, values, interp))

    duration = max(0.0, max_t)
    frame_count = (int(duration * fps + 0.001) + 1) if duration > 0.0 else 1
    tracks: dict[int, dict[str, list]] = {}
    for node_idx, path, times, values, interp in parsed_channels:
        sampled = _resample_glb_channel(times, values, path, interp, frame_count, fps)
        tracks.setdefault(node_idx, {})[path] = sampled

    return {
        "format": "glb-animation",
        "name": anim.get("name") or default_name,
        "animationIndex": animation_index,
        "animationCount": len(anims),
        "fps": float(fps),
        "durationSeconds": duration,
        "frameCount": frame_count,
        "nodes": nodes,
        "tracks": tracks,
        "channelCount": len(parsed_channels),
        "gltfExtras": gltf.get("extras") or {},
        "animExtras": anim.get("extras") or {},
    }


def _fnv1a_i32(text: str) -> int:
    """Deterministic signed 32-bit FNV-1a ID for donor-free `.ani` synthesis."""
    h = 0x811C9DC5
    for byte in text.encode("utf-8"):
        h = ((h ^ byte) * 0x01000193) & 0xFFFFFFFF
    if h == 0:
        h = 1
    return struct.unpack("<i", struct.pack("<I", h))[0]


def _glb_world_rest(nodes: list) -> tuple[list, list, list]:
    """Compute world-space ``(positions, rotations, scales)`` for glTF rest nodes."""
    n = len(nodes)
    wt: list = [None] * n
    wr: list = [None] * n
    ws: list = [None] * n

    def _solve(i: int) -> None:
        if wr[i] is not None:
            return
        nd = nodes[i]
        p = nd["parent"]
        lt, lr, ls = nd["translation"], nd["rotation"], nd["scale"]
        if p < 0:
            wt[i] = list(lt)
            wr[i] = quat_normalize(lr)
            ws[i] = list(ls)
        else:
            _solve(p)
            st = [ws[p][k] * lt[k] for k in range(3)]
            rt = quat_rotate(wr[p], st)
            wt[i] = [wt[p][k] + rt[k] for k in range(3)]
            wr[i] = quat_normalize(quat_mul(wr[p], lr))
            ws[i] = [ws[p][k] * ls[k] for k in range(3)]

    for i in range(n):
        _solve(i)
    return wt, wr, ws


def _glb_world_frame(nodes: list, tracks: dict, f: int,
                     needed: set[int]) -> tuple[dict, dict, dict]:
    """Compute world-space ``(pos, rot, scale)`` at frame ``f`` for nodes in ``needed``."""
    wt: dict[int, list] = {}
    wr: dict[int, list] = {}
    ws: dict[int, list] = {}

    def _solve(i: int) -> None:
        if i in wr:
            return
        nd = nodes[i]
        tr = tracks.get(i) or {}
        lt = tr["translation"][f] if "translation" in tr else nd["translation"]
        lr = tr["rotation"][f] if "rotation" in tr else nd["rotation"]
        ls = tr["scale"][f] if "scale" in tr else nd["scale"]
        p = nd["parent"]
        if p < 0:
            wt[i] = list(lt)
            wr[i] = quat_normalize(lr)
            ws[i] = list(ls)
        else:
            _solve(p)
            st = [ws[p][k] * lt[k] for k in range(3)]
            rt = quat_rotate(wr[p], st)
            wt[i] = [wt[p][k] + rt[k] for k in range(3)]
            wr[i] = quat_normalize(quat_mul(wr[p], lr))
            ws[i] = [ws[p][k] * ls[k] for k in range(3)]

    for i in needed:
        _solve(i)
    return wt, wr, ws


def convert_glb_to_pc_ani(
    glb_source,
    dst_amdl_source,
    *,
    donor_pc_ani_bytes: bytes | None = None,
    fps: float = 30.0,
    animation_index: int = 0,
    rot_epsilon_deg: float = 0.01,
    trans_epsilon: float = 1e-4,
    scale_epsilon: float = 1e-4,
    looping: bool | None = None,
    absolute_mode: bool | None = None,
    anim_id: int | None = None,
    use_constant_parts: bool = False,
) -> tuple[bytes, dict]:
    """Compile a glTF 2.0 ``.glb`` animation into a Retail PC ``v0.67`` ``.ani``.

    Maps ``.glb`` node names to target PC ``.amdl`` bone/part indices, rebases
    from glTF skin-space node transforms back into ``LmPoseData`` space (so
    both FFXV-exported ``.glb`` clips and re-authored Blender/DCC ``.glb``
    clips preserve exact 3D world-space orientation and position), classifies
    unchanged / static-posed / animated parts, and compiles + verifies a valid
    Retail PC ``v0.67`` ``.ani`` byte stream.

    By default (``use_constant_parts=False``), static non-bind tracks are
    encoded as sparse chunk-boundary keys in ``mask[0]`` rather than ``mask[1]``
    ``constantData`` so both Retail PC FFXV and Noesis (whose FF15 plugin
    ignores ``mask[1]``) render statically posed bones identically.  Pass
    ``use_constant_parts=True`` to pack static offsets into ``mask[1]``.

    Returns ``(ani_bytes, report)``.
    """
    glb = (glb_source if isinstance(glb_source, dict) and glb_source.get("format") == "glb-animation"
           else parse_glb_animation(glb_source, animation_index=animation_index, fps=fps))
    if isinstance(dst_amdl_source, dict):
        dst_skel = dst_amdl_source
    elif isinstance(dst_amdl_source, (bytes, bytearray)):
        dst_skel = parse_amdl_skeleton(bytes(dst_amdl_source))
    else:
        dst_skel = parse_amdl_skeleton(Path(dst_amdl_source).read_bytes())
    if isinstance(donor_pc_ani_bytes, (str, Path)):
        donor_pc_ani_bytes = Path(donor_pc_ani_bytes).read_bytes()

    nodes = glb["nodes"]
    tracks = glb["tracks"]
    frame_count = glb["frameCount"]
    keyframe_fps = max(1, int(round(glb["fps"])))
    duration_seconds = ((frame_count - 1) / float(keyframe_fps)) if frame_count > 1 else 0.0
    # Guard float32 rounding so LmAnimation::Load's `int(duration*fps + 0.001) + 1` matches exactly
    if frame_count > 1:
        f32_dur = struct.unpack("<f", struct.pack("<f", duration_seconds))[0]
        if int(f32_dur * keyframe_fps + 0.001) + 1 != frame_count:
            duration_seconds = (frame_count - 1 + 1e-4) / float(keyframe_fps)
    chunk_count = (frame_count // 16) + 1
    key_frames = {0} | set(range(15, frame_count, 16)) | {frame_count - 1}

    # ---- Map .glb nodes -> target PC .amdl animated bones by exact name -----
    dst_keys = _name_keys(dst_skel["boneNames"])
    dst_pos = {key: i for i, key in enumerate(dst_keys)}
    extra_names = {b["name"] for b in (dst_skel.get("extraBones") or [])}
    node_keys = _name_keys([nd["name"] for nd in nodes])

    bone_to_node: dict[int, int] = {}
    node_to_bone: dict[int, int] = {}
    unmatched_glb_nodes: list[str] = []
    ignored_extra_nodes: list[str] = []
    unmatched_animated_nodes: list[str] = []
    for ni, key in enumerate(node_keys):
        bi = dst_pos.get(key)
        if bi is None:
            if key[0] in extra_names:
                ignored_extra_nodes.append(key[0])
            else:
                unmatched_glb_nodes.append(key[0])
            if ni in tracks:
                unmatched_animated_nodes.append(key[0])
            continue
        bone_to_node[bi] = ni
        node_to_bone[ni] = bi

    # ---- Basis conversion: glTF rest pose -> PC AMDL LmPoseData space -------
    glb_wt_rest, glb_wr_rest, glb_ws_rest = _glb_world_rest(nodes)
    dst_q_lmp_bind = _world_bind_rotations(dst_skel)

    # B[bi] = conj(Q_glb_rest[ni]) * Q_lmp_bind[bi]
    basis_b: dict[int, list] = {}
    for bi, ni in bone_to_node.items():
        basis_b[bi] = quat_normalize(quat_mul(quat_conj(glb_wr_rest[ni]), dst_q_lmp_bind[bi]))

    # Determine which glTF nodes have animated ancestors (only needed for hierarchy mismatch)
    has_anim_anc = [False] * len(nodes)
    for ni in range(len(nodes)):
        cur = nodes[ni]["parent"]
        while cur >= 0:
            if cur in tracks:
                has_anim_anc[ni] = True
                break
            cur = nodes[cur]["parent"]

    def _is_unit_scale(s: list) -> bool:
        return all(abs(c - 1.0) <= 1e-4 for c in s)

    # Identify bones that require general world-FK solving (hierarchy mismatch or scaled wrapper)
    general_bones: list[int] = []
    direct_bones: list[int] = []
    for bi in sorted(bone_to_node):
        ni = bone_to_node[bi]
        p = dst_skel["bones"][bi]["parent"]
        gp = nodes[ni]["parent"]
        if p < 0:
            if gp < 0:
                direct_bones.append(bi)
            else:
                general_bones.append(bi)
        else:
            if p in bone_to_node and gp == bone_to_node[p] and _is_unit_scale(glb_ws_rest[gp]):
                direct_bones.append(bi)
            else:
                general_bones.append(bi)

    # Pre-solve world glTF frames only for general_bones if any exist & are animated
    gen_rot_lmp: dict[int, list] = {}
    gen_trans_lmp: dict[int, list] = {}
    active_general = [
        bi for bi in general_bones
        if (bone_to_node[bi] in tracks or has_anim_anc[bone_to_node[bi]])
    ]
    if active_general:
        needed_nodes: set[int] = set()
        for bi in active_general:
            needed_nodes.add(bone_to_node[bi])
            p = dst_skel["bones"][bi]["parent"]
            if p >= 0 and p in bone_to_node:
                needed_nodes.add(bone_to_node[p])
        # Track world LmPoseData rotations top-down for active general bones
        for bi in active_general:
            gen_rot_lmp[bi] = []
            gen_trans_lmp[bi] = []
        for f in range(frame_count):
            wt_f, wr_f, _ws_f = _glb_world_frame(nodes, tracks, f, needed_nodes)
            # Compute target world LmPoseData rotation for mapped nodes
            q_lmp_world_f: dict[int, list] = {}

            def _world_lmp_rot(b_idx: int) -> list:
                if b_idx in q_lmp_world_f:
                    return q_lmp_world_f[b_idx]
                if b_idx in bone_to_node and bone_to_node[b_idx] in wr_f:
                    res = quat_normalize(quat_mul(wr_f[bone_to_node[b_idx]], basis_b[b_idx]))
                else:
                    par = dst_skel["bones"][b_idx]["parent"]
                    lr = quat_normalize(dst_skel["bones"][b_idx]["rotation"])
                    res = lr if par < 0 else quat_normalize(quat_mul(_world_lmp_rot(par), lr))
                q_lmp_world_f[b_idx] = res
                return res

            for bi in active_general:
                ni = bone_to_node[bi]
                p = dst_skel["bones"][bi]["parent"]
                q_w = _world_lmp_rot(bi)
                if p < 0:
                    q_loc = q_w
                    t_eff_anim = wt_f[ni]
                    t_eff_rest = glb_wt_rest[ni]
                    b_p_conj = [0.0, 0.0, 0.0, 1.0]
                else:
                    q_wp = _world_lmp_rot(p)
                    q_loc = quat_normalize(quat_mul(quat_conj(q_wp), q_w))
                    if p in bone_to_node:
                        np_idx = bone_to_node[p]
                        t_eff_anim = quat_rotate(
                            quat_conj(wr_f[np_idx]),
                            [wt_f[ni][k] - wt_f[np_idx][k] for k in range(3)],
                        )
                        t_eff_rest = quat_rotate(
                            quat_conj(glb_wr_rest[np_idx]),
                            [glb_wt_rest[ni][k] - glb_wt_rest[np_idx][k] for k in range(3)],
                        )
                        b_p_conj = quat_conj(basis_b[p])
                    else:
                        t_eff_anim = [0.0, 0.0, 0.0]
                        t_eff_rest = [0.0, 0.0, 0.0]
                        b_p_conj = [0.0, 0.0, 0.0, 1.0]
                t_bind = dst_skel["bones"][bi]["translation"]
                dt_lmp = quat_rotate(b_p_conj, [t_eff_anim[k] - t_eff_rest[k] for k in range(3)])
                gen_rot_lmp[bi].append(q_loc)
                gen_trans_lmp[bi].append([t_bind[k] + dt_lmp[k] for k in range(3)])

    # ---- Classify parts: unchanged (omit) / static (mask[1]) / animated (mask[0]) ----
    target: dict[int, dict] = {}
    target_seed: dict[int, list] = {}
    target_constants: dict[int, dict] = {}
    omitted_parts = 0

    def _store_animated(dst_part: int, kind: str, samples: list, *, sparse: bool = False) -> None:
        # Match LmSimplePlaybackCache::SeedCacheForTimeZero & UpdateCacheTime:
        # seedFrame holds pose[0]; dense frames[f] (f < N-1, nibble targets f+1) hold
        # pose[f+1]; final frame frames[N-1] holds pose[N-1].  For static non-bind
        # tracks (sparse=True), key only at chunk boundaries {0, 15, 31, ..., N-1}.
        target_seed[dst_part] = list(samples[0])
        if sparse:
            vals = {f: list(samples[0]) for f in sorted(key_frames)}
        elif frame_count <= 1:
            vals = {0: list(samples[0])}
        else:
            vals = {f: list(samples[f + 1]) for f in range(frame_count - 1)}
            vals[frame_count - 1] = list(samples[frame_count - 1])
        target[dst_part] = {"kind": kind, "values": vals}

    def _classify_and_store(dst_part: int | None, kind: str, samples: list,
                            bind_val: list, eps: float) -> None:
        nonlocal omitted_parts
        if dst_part is None:
            return
        if kind == "quat":
            samples = [
                quat_normalize(q) if all(math.isfinite(c) for c in q) else list(bind_val)
                for q in samples
            ]
            samples = _enforce_quat_continuity(samples)
            max_from_bind = max(quat_angle_deg(q, bind_val) for q in samples)
            if max_from_bind <= eps:
                omitted_parts += 1
                return
            max_spread = max(quat_angle_deg(q, samples[0]) for q in samples)
            if frame_count <= 1 or max_spread <= eps:
                if use_constant_parts:
                    target_constants[dst_part] = {"kind": "quat", "value": list(samples[0])}
                else:
                    _store_animated(dst_part, "quat", samples, sparse=True)
            else:
                _store_animated(dst_part, "quat", samples)
        else:
            samples = [
                [float(v[k]) if math.isfinite(v[k]) else float(bind_val[k]) for k in range(3)]
                for v in samples
            ]
            max_from_bind = max(
                max(abs(a - b) for a, b in zip(v, bind_val)) for v in samples
            )
            if max_from_bind <= eps:
                omitted_parts += 1
                return
            max_spread = max(
                max(abs(a - b) for a, b in zip(v, samples[0])) for v in samples
            )
            if frame_count <= 1 or max_spread <= eps:
                if use_constant_parts:
                    target_constants[dst_part] = {"kind": "vec3", "value": list(samples[0])}
                else:
                    _store_animated(dst_part, "vec3", samples, sparse=True)
            else:
                _store_animated(dst_part, "vec3", samples)

    for bi in sorted(bone_to_node):
        ni = bone_to_node[bi]
        tr = tracks.get(ni) or {}
        bone = dst_skel["bones"][bi]
        p = bone["parent"]
        rot_kind = "root_rot" if bi == 0 else "skel_rot"
        trans_kind = "root_trans" if bi == 0 else "skel_trans"

        # Rotation
        if bi in gen_rot_lmp:
            rot_samples = gen_rot_lmp[bi]
            _classify_and_store(part_bit_for(dst_skel, rot_kind, bi), "quat",
                                rot_samples, bone["rotation"], rot_epsilon_deg)
        elif "rotation" in tr:
            b_i = basis_b[bi]
            if p < 0:
                rot_samples = [quat_normalize(quat_mul(q, b_i)) for q in tr["rotation"]]
            else:
                b_p_conj = quat_conj(basis_b[p])
                rot_samples = [
                    quat_normalize(quat_mul(quat_mul(b_p_conj, q), b_i))
                    for q in tr["rotation"]
                ]
            _classify_and_store(part_bit_for(dst_skel, rot_kind, bi), "quat",
                                rot_samples, bone["rotation"], rot_epsilon_deg)

        # Translation
        if bi in gen_trans_lmp:
            _classify_and_store(part_bit_for(dst_skel, trans_kind, bi), "vec3",
                                gen_trans_lmp[bi], bone["translation"], trans_epsilon)
        elif "translation" in tr:
            t_rest = nodes[ni]["translation"]
            t_bind = bone["translation"]
            if p < 0:
                trans_samples = [
                    [t_bind[k] + (v[k] - t_rest[k]) for k in range(3)]
                    for v in tr["translation"]
                ]
            else:
                b_p_conj = quat_conj(basis_b[p])
                trans_samples = []
                for v in tr["translation"]:
                    dt = quat_rotate(b_p_conj, [v[k] - t_rest[k] for k in range(3)])
                    trans_samples.append([t_bind[k] + dt[k] for k in range(3)])
            _classify_and_store(part_bit_for(dst_skel, trans_kind, bi), "vec3",
                                trans_samples, bone["translation"], trans_epsilon)

        # Scale (Scale_XSI_GS_Data -> Vector3_NoScale)
        if "scale" in tr:
            s_rest = nodes[ni]["scale"]
            s_bind = bone.get("scale") or [1.0, 1.0, 1.0]
            scale_samples = [
                [s_bind[k] * (v[k] / s_rest[k] if abs(s_rest[k]) > 1e-8 else 1.0)
                 for k in range(3)]
                for v in tr["scale"]
            ]
            _classify_and_store(part_bit_for(dst_skel, "scale", bi), "vec3",
                                scale_samples, s_bind, scale_epsilon)

    # Noesis's FF15 Animation loader rejects any clip with fewer than 2 animated cache
    # parts ("Ignoring clip with 0 elements.").  Promote constant parts (or harmless
    # bind-pose skeletal rotations as a last resort) when a sparse/static/1-bone clip
    # has < 2 animated parts so it always loads cleanly in Noesis and Retail PC.
    promoted_for_noesis = 0
    if len(target) < 2 and target_constants:
        for const_part in sorted(target_constants):
            if len(target) >= 2:
                break
            cinfo = target_constants.pop(const_part)
            _store_animated(const_part, cinfo["kind"], [cinfo["value"]], sparse=True)
            promoted_for_noesis += 1
    if len(target) < 2:
        for bi in range(1, dst_skel["boneCount"]):
            if len(target) >= 2:
                break
            rbit = part_bit_for(dst_skel, "skel_rot", bi)
            if rbit is None or rbit in target or rbit in target_constants:
                continue
            bind_q = quat_normalize(dst_skel["bones"][bi]["rotation"])
            _store_animated(rbit, "quat", [bind_q], sparse=True)
            promoted_for_noesis += 1

    # ---- Group cache parts & constant parts by target AMDL rawType ----------
    groups: dict[int, list] = {}
    for dst_part in sorted(target):
        rt = _raw_type_of_part(dst_skel, dst_part)
        if rt is None:
            raise AniCrossBuildError("target part %d has no raw type" % dst_part)
        groups.setdefault(rt["index"], []).append(dst_part)
    const_groups: dict[int, list] = {}
    for dst_part in sorted(target_constants):
        rt = _raw_type_of_part(dst_skel, dst_part)
        if rt is None:
            raise AniCrossBuildError("target constant part %d has no raw type" % dst_part)
        const_groups.setdefault(rt["index"], []).append(dst_part)

    raw_type_ranges: dict[int, float] = {}
    for raw_index in sorted(set(groups) | set(const_groups)):
        rt = dst_skel["rawTypes"][raw_index]
        if rt["lmType"] == 0:
            raw_type_ranges[raw_index] = 0.0
            continue
        comps = []
        for part in groups.get(raw_index, ()):
            for value in target[part]["values"].values():
                comps.extend(value)
            if part in target_seed:
                comps.extend(target_seed[part])
        for part in const_groups.get(raw_index, ()):
            comps.extend(target_constants[part]["value"])
        raw_type_ranges[raw_index] = value_range(comps)

    dst_types = []
    for k, raw_index in enumerate(sorted(groups)):
        rt = dst_skel["rawTypes"][raw_index]
        dst_types.append({
            "cacheIndex": k, "rawIndex": raw_index,
            "lmType": rt["lmType"], "name": rt["name"],
            "packedType": rt["packedType"],
            "parts": groups[raw_index],
            "range": raw_type_ranges[raw_index],
        })
    dst_const_types = []
    for k, raw_index in enumerate(sorted(const_groups)):
        rt = dst_skel["rawTypes"][raw_index]
        dst_const_types.append({
            "constIndex": k, "rawIndex": raw_index,
            "lmType": rt["lmType"], "name": rt["name"],
            "packedType": rt["packedType"],
            "parts": const_groups[raw_index],
            "range": raw_type_ranges[raw_index],
        })

    # ---- Part masks (mask[0] = anim|const, mask[1] = const, mask[2] = keyable) ----
    non_scale_keyable = sum(rt["entries"] for rt in dst_skel["rawTypes"] if rt["lmType"] != 5)
    has_scale = any(
        _raw_type_of_part(dst_skel, p)["lmType"] == 5
        for p in list(target) + list(target_constants)
    )
    keyable = dst_skel["totalParts"] if has_scale else non_scale_keyable
    max_bit = max([keyable - 1] + list(target) + list(target_constants) if keyable > 0 else [0])
    pbc = max(1, (max_bit // 64) + 1)
    masks = [[0] * pbc for _ in range(3)]
    for entry in dst_types:
        for part in entry["parts"]:
            masks[0][part >> 6] |= 1 << (part & 63)
    for entry in dst_const_types:
        for part in entry["parts"]:
            masks[0][part >> 6] |= 1 << (part & 63)
            masks[1][part >> 6] |= 1 << (part & 63)
    for bit in range(keyable):
        masks[2][bit >> 6] |= 1 << (bit & 63)

    # ---- Compile frames (Frame 0, chunk boundaries 15/31/..., final frame full) ----
    frame_blobs = []
    for f in range(frame_count):
        if not dst_types:
            frame_blobs.append(b"\x00\x00")
            continue
        keyed = {part for part, info in target.items() if f in info["values"]}
        if f in key_frames:
            keyed = set(target)
        if not keyed:
            frame_blobs.append(b"\x00\x00")
            continue
        tokens, keys, nibbles = _build_frame_stream(dst_types, target, keyed, f, frame_count)
        frame_blobs.append(_pack_frame(keys, nibbles, tokens))

    # ---- Compile constantData block (6B values then u16 raw-local indices) ----
    const_bytes = bytearray()
    if dst_const_types:
        for entry in dst_const_types:
            for part in entry["parts"]:
                info = target_constants[part]
                key = (pack_quat48(info["value"]) if info["kind"] == "quat"
                       else pack_vec3_48(info["value"], entry["range"]))
                const_bytes += struct.pack("<3H", *key)
        for entry in dst_const_types:
            first_part = dst_skel["rawTypes"][entry["rawIndex"]]["firstPart"]
            for part in entry["parts"]:
                const_bytes += struct.pack("<H", part - first_part)

    # ---- Donor header / trigger / CUD inheritance OR clean donor-free synthesis ----
    ffxv_extras = (glb.get("animExtras") or {}).get("ffxv_ani") or {}
    if donor_pc_ani_bytes:
        donor_hdr = _parse_ani_header(donor_pc_ani_bytes)
        version = PC_ANI_VERSION
        resolved_id = donor_hdr["id"] if anim_id is None else struct.unpack(
            "<i", struct.pack("<I", anim_id & 0xFFFFFFFF))[0]
        properties = donor_hdr["properties"]
        if looping is not None:
            properties = (properties | 1) if looping else (properties & ~1)
        if absolute_mode is not None:
            properties = (properties | 2) if absolute_mode else (properties & ~2)
        users_count = donor_hdr["usersCount"]
        play_count = donor_hdr["playCount"]
        n_trig = donor_hdr["triggerCount"]
        trig_buf = bytearray()
        for i in range(n_trig):
            tf, tm, tt, ci = struct.unpack_from("<HHHh", donor_pc_ani_bytes, 96 + 8 * i)
            trig_buf += struct.pack("<HHHh", min(tf, frame_count - 1), tm, tt, ci)
        trigger_bytes = bytes(trig_buf)
        n_cud = donor_hdr["customUserDataCount"]
        d_offs = donor_hdr["offsets"]
        d_cud_end = d_offs["constantData"] or d_offs["frameData"]
        cud_bytes = (donor_pc_ani_bytes[d_offs["customUserDataIndex"]:d_cud_end]
                     if (n_cud and d_cud_end >= d_offs["customUserDataIndex"]) else b"")
        pad16, pad_byte = _donor_trailing_policy(donor_pc_ani_bytes)
        header_source = "donor"
    else:
        version = PC_ANI_VERSION
        if anim_id is not None:
            resolved_id = struct.unpack("<i", struct.pack("<I", anim_id & 0xFFFFFFFF))[0]
        elif isinstance(ffxv_extras.get("id"), int):
            resolved_id = struct.unpack("<i", struct.pack("<I", ffxv_extras["id"] & 0xFFFFFFFF))[0]
        else:
            resolved_id = _fnv1a_i32(glb["name"])
        use_loop = bool(looping) if looping is not None else False
        use_abs = (bool(absolute_mode) if absolute_mode is not None
                   else bool(ffxv_extras.get("absoluteMode", True)))
        properties = (1 if use_loop else 0) | (2 if use_abs else 0)
        users_count = 0
        play_count = 0
        n_trig = 0
        trigger_bytes = b""
        n_cud = 0
        cud_bytes = b""
        pad16, pad_byte = False, 0xFF
        header_source = "synthesized"

    # ---- Retail PC v0.67 binary assembly ------------------------------------
    mask_start = 96 + len(trigger_bytes)
    chunk_array = mask_start + 24 * pbc
    unpack_off = chunk_array + 8 * chunk_count
    unpack_floats = (
        [0.0 if t["lmType"] == 0 else t["range"] for t in dst_types]
        + [0.0 if t["lmType"] == 0 else t["range"] for t in dst_const_types]
    )
    cud_idx = _align(unpack_off + 4 * len(unpack_floats), 8)
    cud_end_aligned = _align(cud_idx + len(cud_bytes), 4)
    if const_bytes:
        const_data_off = cud_end_aligned
        frame_data = _align(const_data_off + len(const_bytes), 4)
    else:
        const_data_off = 0
        frame_data = cud_end_aligned

    chunk_offsets = []
    cursor = frame_data
    for index, blob in enumerate(frame_blobs):
        if index % 16 == 0:
            chunk_offsets.append(cursor)
        cursor += len(blob)
    seed_off = cursor
    if len(chunk_offsets) == chunk_count - 1 and frame_count % 16 == 0:
        chunk_offsets.append(seed_off)
    if len(chunk_offsets) != chunk_count:
        raise AniCrossBuildError(
            "chunk count mismatch: %d offsets for %d chunks"
            % (len(chunk_offsets), chunk_count))

    seed = _seed_frame(dst_types, target, target_seed) if dst_types else b"\x00\x00"
    end = _align(seed_off + len(seed), 16) if pad16 else (seed_off + len(seed))

    out = bytearray()
    out += struct.pack("<fiIIfIIhh", duration_seconds, resolved_id,
                       properties, keyframe_fps, version,
                       len(dst_types), pbc, users_count, play_count)
    out += struct.pack("<7Q", const_data_off, chunk_array, 0, frame_data, seed_off,
                       unpack_off, cud_idx)
    out += struct.pack("<II", n_cud, n_trig)
    out += trigger_bytes
    for block in masks:
        out += struct.pack(f"<{pbc}Q", *block)
    out += struct.pack(f"<{chunk_count}Q", *chunk_offsets)
    if unpack_floats:
        out += struct.pack(f"<{len(unpack_floats)}f", *unpack_floats)
    if cud_idx > len(out):
        out += b"\xff" * (cud_idx - len(out))
    out += cud_bytes
    if cud_end_aligned > len(out):
        out += b"\xff" * (cud_end_aligned - len(out))
    if const_bytes:
        out += const_bytes
    if frame_data > len(out):
        out += b"\xff" * (frame_data - len(out))
    for blob in frame_blobs:
        out += blob
    out += seed
    if end > len(out):
        out += bytes((pad_byte,)) * (end - len(out))
    if len(out) != end:
        raise AniCrossBuildError("internal size mismatch while assembling .glb -> .ani clip")

    ani_bytes = bytes(out)
    verification = _verify_converted(ani_bytes, dst_skel, target, target_constants, target_seed)
    report = {
        "format": "ffxvle-glb-to-ani-v1",
        "headerSource": header_source,
        "source": {
            "name": glb["name"],
            "animationIndex": glb["animationIndex"],
            "nodeCount": len(nodes),
            "channelCount": glb["channelCount"],
            "fps": keyframe_fps,
            "durationSeconds": round(duration_seconds, 6),
            "frameCount": frame_count,
        },
        "target": {
            "amdlVersion": dst_skel["version"],
            "boneCount": dst_skel["boneCount"],
            "partsSizeBlocks": pbc,
            "outputVersion": version,
            "properties": properties,
            "id": resolved_id,
            "triggerCount": n_trig,
            "customUserDataCount": n_cud,
            "outputCacheTypes": [[t["name"], len(t["parts"]), t["range"]] for t in dst_types],
            "outputConstantTypes": [[t["name"], len(t["parts"]), t["range"]]
                                    for t in dst_const_types],
        },
        "mapping": {
            "mappedBones": len(bone_to_node),
            "directHierarchyBones": len(direct_bones),
            "generalHierarchyBones": len(general_bones),
            "unmatchedGlbNodes": unmatched_glb_nodes,
            "unmatchedAnimatedNodes": unmatched_animated_nodes,
            "ignoredExtraSkeletonNodes": ignored_extra_nodes,
        },
        "conversion": {
            "animatedParts": len(target),
            "constantParts": len(target_constants),
            "promotedParts": promoted_for_noesis,
            "omittedUnchangedParts": omitted_parts,
            "targetPartCount": len(target) + len(target_constants),
            "outputBytes": len(ani_bytes),
        },
        "verification": verification,
    }
    return ani_bytes, report


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _write_json(path, doc) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(doc, indent=2, sort_keys=True), encoding="utf-8")


def _convert_one(ani_path: Path, src_skel: dict, dst_skel: dict, out_path: Path,
                 donor: bytes | None, mode: str, glb_path: Path | None) -> dict:
    raw = ani_path.read_bytes()
    out, report = convert_ani_to_target_amdl(raw, src_skel, dst_skel,
                                             donor_pc_ani_bytes=donor,
                                             retarget_mode=mode)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(out)
    report["source"]["file"] = ani_path.name
    report["outputFile"] = str(out_path)
    if glb_path is not None:
        report["previewGlb"] = export_converted_ani_preview_glb(
            out, None, glb_path, name=out_path.stem, dst_amdl=dst_skel)
    return report


def _convert_glb_one(glb_path: Path, dst_skel: dict, out_path: Path,
                     donor: bytes | None, fps: float, anim_index: int,
                     preview_glb: Path | None) -> dict:
    out_bytes, report = convert_glb_to_pc_ani(
        glb_path, dst_skel,
        donor_pc_ani_bytes=donor,
        fps=fps,
        animation_index=anim_index,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(out_bytes)
    report["source"]["file"] = glb_path.name
    report["outputFile"] = str(out_path)
    if preview_glb is not None:
        report["previewGlb"] = export_converted_ani_preview_glb(
            out_bytes, None, preview_glb, name=out_path.stem, dst_amdl=dst_skel)
    return report


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Convert FFXV PS4/PC `.ani` <-> `.glb` animations "
                    "(Episode Duscae, Platinum Demo, Retail PC; stdlib only).")
    parser.add_argument("--glb-to-ani", action="store_true",
                        help="compile glTF 2.0 `.glb` animation(s) into Retail PC v0.67 `.ani`")
    parser.add_argument("--ani", help="single source .ani")
    parser.add_argument("--src-amdl", help="source skeleton .amdl (required for .ani -> .ani/.glb)")
    parser.add_argument("--dst-amdl", required=True, help="target (retail PC) .amdl")
    parser.add_argument("--out", help="output .ani (single mode)")
    parser.add_argument("--batch-dir", help="convert every --glob match under this folder")
    parser.add_argument("--out-dir", help="batch output root (relative paths preserved)")
    parser.add_argument("--glob", default=None,
                        help="batch pattern (default *.ani, or *.glb with --glb-to-ani)")
    parser.add_argument("--donor", help="optional retail .ani whose header/triggers/CUD are inherited")
    parser.add_argument("--mode", default="auto",
                        choices=("auto", "full", "remap_only"),
                        help="bind-pose compensation mode (default auto)")
    parser.add_argument("--fps", type=float, default=30.0,
                        help="target sample rate in FPS for --glb-to-ani (default 30.0)")
    parser.add_argument("--anim-index", type=int, default=0,
                        help="glTF animation index for --glb-to-ani (default 0)")
    parser.add_argument("--glb", help="single mode: preview .glb output path (or source .glb with --glb-to-ani)")
    parser.add_argument("--preview-glb", help="--glb-to-ani single mode: optional round-trip preview .glb output")
    parser.add_argument("--skinned-glb", help="single mode: self-contained skinned .glb path (requires --gmdl and --gpubin)")
    parser.add_argument("--gmdl", help="optional target .gmdl.gfxbin mesh for --skinned-glb")
    parser.add_argument("--gpubin", help="optional target .gpubin vertex/index buffer for --skinned-glb")
    parser.add_argument("--glb-dir", help="batch mode: write a preview .glb per clip here")
    parser.add_argument("--report", help="write the JSON conversion report here")
    args = parser.parse_args(argv)

    dst_skel = parse_amdl_skeleton(Path(args.dst_amdl).read_bytes())
    donor = Path(args.donor).read_bytes() if args.donor else None

    if args.glb_to_ani:
        if not args.glb and not args.batch_dir:
            parser.error("with --glb-to-ani, either --glb or --batch-dir is required")
        if args.glb and not args.out:
            parser.error("--out is required with --glb-to-ani --glb")
        if args.batch_dir and not args.out_dir:
            parser.error("--out-dir is required with --glb-to-ani --batch-dir")
        if args.skinned_glb and not (args.gmdl and args.gpubin):
            parser.error("--skinned-glb requires both --gmdl and --gpubin")
        if args.glb:
            preview = Path(args.preview_glb) if args.preview_glb else None
            report = _convert_glb_one(
                Path(args.glb), dst_skel, Path(args.out), donor,
                args.fps, args.anim_index, preview,
            )
            if args.skinned_glb:
                report["skinnedGlb"] = export_skinned_ani_glb(
                    Path(args.out).read_bytes(), None,
                    Path(args.gmdl).read_bytes(), Path(args.gpubin).read_bytes(),
                    Path(args.skinned_glb), name=Path(args.skinned_glb).stem,
                    dst_amdl=dst_skel)
            if args.report:
                _write_json(args.report, report)
            v = report["verification"]
            print("%s -> %s | %d frames | %d anim + %d const parts | time %d/%d | maxQuatErr %.3g deg | ok=%s"
                  % (Path(args.glb).name, args.out, v["frames"],
                     report["conversion"]["animatedParts"],
                     report["conversion"]["constantParts"],
                     v["timeViolations"], v["timeReferences"],
                     v["maxQuatErrorDeg"], v["ok"]))
            return 0 if v["ok"] else 1
        batch_dir = Path(args.batch_dir)
        out_dir = Path(args.out_dir)
        glb_dir = Path(args.glb_dir) if args.glb_dir else None
        pattern = args.glob or "*.glb"
        files = sorted(p for p in batch_dir.rglob(pattern) if p.is_file())
        if not files:
            print("no %s files under %s" % (pattern, batch_dir))
            return 1
        clips = []
        failures = 0
        for src in files:
            rel = src.relative_to(batch_dir)
            out_path = (out_dir / rel).with_suffix(".ani")
            preview_path = (glb_dir / rel).with_suffix(".glb") if glb_dir else None
            try:
                report = _convert_glb_one(src, dst_skel, out_path, donor,
                                          args.fps, args.anim_index, preview_path)
            except (AniCrossBuildError, ValueError, struct.error, IndexError) as exc:
                failures += 1
                clips.append({"file": str(rel), "error": "%s: %s" % (type(exc).__name__, exc)})
                continue
            v = report["verification"]
            if not v["ok"]:
                failures += 1
            clips.append({
                "file": str(rel), "output": str(out_path),
                "frames": v["frames"],
                "animatedParts": report["conversion"]["animatedParts"],
                "constantParts": report["conversion"]["constantParts"],
                "timeViolations": v["timeViolations"],
                "timeReferences": v["timeReferences"],
                "maxQuatErrorDeg": v["maxQuatErrorDeg"],
                "maxVecError": v["maxVecError"],
                "ok": v["ok"],
            })
            print("%-46s frames %4d parts %4d (%d const) time %d/%d ok=%s"
                  % (rel, v["frames"], report["conversion"]["targetPartCount"],
                     report["conversion"]["constantParts"],
                     v["timeViolations"], v["timeReferences"], v["ok"]))
        summary = {"clips": clips, "converted": len(files) - failures,
                   "failed": failures, "total": len(files),
                   "fps": args.fps, "dstAmdl": args.dst_amdl}
        if args.report:
            _write_json(args.report, summary)
        print("%d/%d converted cleanly" % (summary["converted"], summary["total"]))
        return 0 if failures == 0 else 1

    if not args.src_amdl:
        parser.error("--src-amdl is required unless --glb-to-ani is specified")
    if not args.ani and not args.batch_dir:
        parser.error("either --ani or --batch-dir is required")
    if args.ani and not args.out:
        parser.error("--out is required with --ani")
    if args.batch_dir and not args.out_dir:
        parser.error("--out-dir is required with --batch-dir")
    if args.skinned_glb and not (args.gmdl and args.gpubin):
        parser.error("--skinned-glb requires both --gmdl and --gpubin")
    src_skel = parse_amdl_skeleton(Path(args.src_amdl).read_bytes())
    if args.ani:
        glb = Path(args.glb) if args.glb else None
        report = _convert_one(Path(args.ani), src_skel, dst_skel,
                              Path(args.out), donor, args.mode, glb)
        if args.skinned_glb:
            report["skinnedGlb"] = export_skinned_ani_glb(
                Path(args.out).read_bytes(), None,
                Path(args.gmdl).read_bytes(), Path(args.gpubin).read_bytes(),
                Path(args.skinned_glb), name=Path(args.skinned_glb).stem,
                dst_amdl=dst_skel)
        if args.report:
            _write_json(args.report, report)
        verification = report["verification"]
        print("%s -> %s | %d frames | %d parts | time %d/%d | maxQuatErr %.3g deg | ok=%s"
              % (Path(args.ani).name, args.out, verification["frames"],
                 report["conversion"]["targetPartCount"],
                 verification["timeViolations"], verification["timeReferences"],
                 verification["maxQuatErrorDeg"], verification["ok"]))
        return 0 if verification["ok"] else 1
    batch_dir = Path(args.batch_dir)
    out_dir = Path(args.out_dir)
    glb_dir = Path(args.glb_dir) if args.glb_dir else None
    pattern = args.glob or "*.ani"
    files = sorted(p for p in batch_dir.rglob(pattern) if p.is_file())
    if not files:
        print("no %s files under %s" % (pattern, batch_dir))
        return 1
    clips = []
    failures = 0
    for src in files:
        rel = src.relative_to(batch_dir)
        out_path = out_dir / rel
        glb_path = (glb_dir / rel).with_suffix(".glb") if glb_dir else None
        try:
            report = _convert_one(src, src_skel, dst_skel, out_path, donor, args.mode, glb_path)
        except (AniCrossBuildError, ValueError, struct.error, IndexError) as exc:
            failures += 1
            clips.append({"file": str(rel), "error": "%s: %s" % (type(exc).__name__, exc)})
            continue
        verification = report["verification"]
        if not verification["ok"]:
            failures += 1
        clips.append({"file": str(rel), "output": str(out_path),
                      "frames": verification["frames"],
                      "parts": report["conversion"]["targetPartCount"],
                      "timeViolations": verification["timeViolations"],
                      "timeReferences": verification["timeReferences"],
                      "maxQuatErrorDeg": verification["maxQuatErrorDeg"],
                      "maxVecError": verification["maxVecError"],
                      "ok": verification["ok"]})
        print("%-46s frames %4d parts %4d time %d/%d ok=%s"
              % (rel, verification["frames"], report["conversion"]["targetPartCount"],
                 verification["timeViolations"], verification["timeReferences"],
                 verification["ok"]))
    summary = {"clips": clips, "converted": len(files) - failures,
               "failed": failures, "total": len(files),
               "mode": args.mode, "srcAmdl": args.src_amdl, "dstAmdl": args.dst_amdl}
    if args.report:
        _write_json(args.report, summary)
    print("%d/%d converted cleanly" % (summary["converted"], summary["total"]))
    return 0 if failures == 0 else 1


if __name__ == "__main__":      # pragma: no cover
    raise SystemExit(main())
