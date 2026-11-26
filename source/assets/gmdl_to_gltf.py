"""GMDL + AMDL + KDI + GMTL -> glTF 2.0 exporter (Direction B Wave 1).

Parses .gmdl.gfxbin mesh headers, submeshes, vertex streams and index-buffer
metadata per gmdl.gfxbin.hexpat (MessagePack-lite Value/String forms), then
emits valid glTF 2.0 (.gltf + .bin, and single-file .glb):

  * mesh primitives + vertex attributes (POSITION/NORMAL/TANGENT/TEXCOORD_0/
    JOINTS_0/WEIGHTS_0) and index accessors (vertex payload read from the
    companion .gpubin when provided);
  * PBR materials populated from a parsed .gmtl (texture slot URIs, shader
    hints, scalar parameters);
  * full skeleton node hierarchy + skins with inverseBindMatrices from a
    parsed .amdl;
  * KineDriver constraints embedded in extras.ffxv_kinedriver;
  * licensed-content guardrails (asset.extras.license_metadata).

Self-contained structural validator: validate_gltf_structure().
Python stdlib only.
"""

from __future__ import annotations

import json
import struct
from pathlib import Path

from . import CoverageTracker, license_guardrails
from .msgpack_lite import read_gfxbin_string, read_value

GLTF_VERSION = "2.0"
GLB_MAGIC = b"glTF"


class GmdlFormatError(ValueError):
    pass


class GltfValidationError(ValueError):
    pass


# ---------------------------------------------------------------------------
# GMDL parser (gmdl.gfxbin.hexpat, simplified Value/String msgpack forms)
# ---------------------------------------------------------------------------

# VertexElement format enum -> (glTF componentType, numComponents, normalized).
# Codes 0..5 cover synthetic Wave 1 fixtures; codes >= 7 map retail Luminous
# VertexElementFormat values (Flagrum.Core/Graphics/Models/VertexElementFormat.cs)
# that map directly onto glTF 2.0 component types. Formats not listed here
# (e.g. float16 UV 0x1A, snorm8 normal/tangent 0x0E) are skipped conservatively
# when constructing raw glTF bufferViews rather than guessed.
VERTEX_FORMAT_MAP = {
    0: (5126, 4, False),    # synthetic float4
    1: (5126, 3, False),    # synthetic float3
    2: (5126, 2, False),    # synthetic float2
    3: (5121, 4, False),    # synthetic ubyte4  (blend indices -> JOINTS_0)
    4: (5121, 4, True),     # synthetic unorm4  (blend weights -> WEIGHTS_0)
    5: (5123, 4, False),    # synthetic ushort4
    7: (5123, 4, True),     # XYZW16_UintN (0x07)
    8: (5123, 4, False),    # XYZW16_Uint  (0x08, retail BLENDINDICES0/1)
    12: (5121, 4, True),    # XYZW8_UintN  (0x0C, retail BLENDWEIGHT0/1, COLOR0)
    13: (5121, 4, False),   # XYZW8_Uint   (0x0D)
    16: (5126, 3, False),   # XYZ32_Float  (0x10, retail POSITION0)
    21: (5126, 2, False),   # XY32_Float   (0x15)
}

SEMANTIC_TO_GLTF = {
    "POSITION": "POSITION", "POSITION0": "POSITION",
    "NORMAL": "NORMAL", "NORMAL0": "NORMAL",
    "TANGENT": "TANGENT", "TANGENT0": "TANGENT",
    "TEXCOORD": "TEXCOORD_0", "TEXCOORD0": "TEXCOORD_0", "UV0": "TEXCOORD_0",
    "TEXCOORD1": "TEXCOORD_1", "TEXCOORD2": "TEXCOORD_2",
    "COLOR0": "COLOR_0",
    "BLENDINDICES": "JOINTS_0", "BLENDINDICES0": "JOINTS_0",
    "BLENDINDICES1": "JOINTS_1",
    "BLENDWEIGHT": "WEIGHTS_0", "BLENDWEIGHT0": "WEIGHTS_0",
    "BLENDWEIGHT1": "WEIGHTS_1",
}


def _value(data: bytes, pos: int) -> tuple:
    if pos >= len(data):
        raise GmdlFormatError(f"gmdl.gfxbin truncated at {pos}")
    value, pos = read_value(data, pos)
    return value, pos


def _string(data: bytes, pos: int) -> tuple:
    if pos >= len(data):
        raise GmdlFormatError(f"gmdl.gfxbin truncated at {pos}")
    try:
        value, pos = read_gfxbin_string(data, pos)
    except (IndexError, struct.error) as exc:
        raise GmdlFormatError(f"gmdl.gfxbin truncated at {pos}: {exc}") from exc
    return value, pos


def parse_gmdl(data: bytes) -> dict:
    """Parse a .gmdl.gfxbin per gmdl.gfxbin.hexpat."""
    if not data:
        raise GmdlFormatError("empty gmdl.gfxbin")
    cov = CoverageTracker()
    pos = 0
    # GfxbinHeader: version, dependencyCount, dependencies, hashCount, hashes
    version, pos = _value(data, pos)
    dependency_count, pos = _value(data, pos)
    dependencies = []
    for _ in range(dependency_count):
        dep_hash, pos = _string(data, pos)
        dep_uri, pos = _string(data, pos)
        dependencies.append({"hash": dep_hash, "uri": dep_uri})
    hash_count, pos = _value(data, pos)
    hashes = []
    for _ in range(hash_count):
        value, pos = _value(data, pos)
        hashes.append(value)
    cov.add(0, pos)
    # Gfxbin: AABB (6 values), 5 u8 format bytes, bones, nodes, assetHash,
    # meshObjects, unknownBool, name, parts
    aabb_start = pos
    aabb_start_values = []
    for _ in range(6):
        value, pos = _value(data, pos)
        aabb_start_values.append(value)
    aabb = {"min": aabb_start_values[:3], "max": aabb_start_values[3:]}
    formats = list(data[pos:pos + 5])
    pos += 5
    bone_count, pos = _value(data, pos)
    bones = []
    for _ in range(bone_count):
        name, pos = _string(data, pos)
        lod_index, pos = _value(data, pos)
        bones.append({"name": name, "lodIndex": lod_index})
    node_count, pos = _value(data, pos)
    nodes = []
    for _ in range(node_count):
        matrix = []
        for _m in range(12):
            value, pos = _value(data, pos)
            matrix.append(value)
        name, pos = _string(data, pos)
        nodes.append({"name": name, "matrix3x4": matrix})
    asset_hash, pos = _value(data, pos)
    mesh_object_count, pos = _value(data, pos)
    mesh_objects = []
    for idx in range(mesh_object_count):
        if idx > 0:
            pos += 1  # u8 unknownBool (amdl template's isFirstMeshObject rule)
        name, pos = _string(data, pos)
        cluster_count, pos = _value(data, pos)
        cluster_name, pos = _string(data, pos)
        mesh_count, pos = _value(data, pos)
        meshes = []
        for _mesh in range(mesh_count):
            mesh, pos = _parse_mesh(data, pos)
            meshes.append(mesh)
        mesh_objects.append({
            "name": name, "clusterCount": cluster_count,
            "clusterName": cluster_name, "meshCount": mesh_count,
            "meshes": meshes})
    cov.add(aabb_start, pos - aabb_start)
    unknown_bool = data[pos] if pos < len(data) else 0
    pos += 1
    model_name, pos = _string(data, pos)
    parts_count, pos = _value(data, pos)
    parts = []
    for _part in range(parts_count):
        part_name, pos = _string(data, pos)
        part_id, pos = _value(data, pos)
        part_unknown, pos = _string(data, pos)
        part_flags = data[pos] if pos < len(data) else 0
        pos += 1
        parts.append({"name": part_name, "id": part_id,
                      "unknown": part_unknown, "flags": part_flags})
    cov.add(0, pos)
    return {
        "version": version,
        "dependencies": dependencies,
        "hashes": hashes,
        "aabb": aabb,
        "formats": formats,
        "bones": bones,
        "nodes": nodes,
        "assetHash": asset_hash,
        "meshObjects": mesh_objects,
        "name": model_name,
        "parts": parts,
        "unknownBool": unknown_bool,
        "opaque_regions": [r.to_json() for r in cov.opaque_regions(data)],
    }


def _parse_mesh(data: bytes, pos: int) -> tuple[dict, int]:
    """gmdl.gfxbin.hexpat struct Mesh."""
    name, pos = _string(data, pos)
    unknown = data[pos]; pos += 1
    bone_id_count, pos = _value(data, pos)
    bone_ids = []
    for _b in range(bone_id_count):
        value, pos = _value(data, pos)
        bone_ids.append(value)
    vertex_layout_type, pos = _value(data, pos)
    unknown_bool = data[pos]; pos += 1
    aabb_values = []
    for _a in range(6):
        value, pos = _value(data, pos)
        aabb_values.append(value)
    is_oriented_bb = data[pos]; pos += 1
    oriented_bb = []
    for _o in range(12):
        value, pos = _value(data, pos)
        oriented_bb.append(value)
    primitive_type = data[pos]; pos += 1
    face_indices_count, pos = _value(data, pos)
    face_index_type = data[pos]; pos += 1
    face_index_buffer_offset, pos = _value(data, pos)
    face_indices_buffer_size, pos = _value(data, pos)
    vertex_count, pos = _value(data, pos)
    vertex_stream_count, pos = _value(data, pos)
    streams = []
    for _s in range(vertex_stream_count):
        slot, pos = _value(data, pos)
        stream_type, pos = _value(data, pos)
        stride, pos = _value(data, pos)
        start_offset, pos = _value(data, pos)
        element_count, pos = _value(data, pos)
        elements = []
        for _e in range(element_count):
            elem_offset, pos = _value(data, pos)
            semantic, pos = _string(data, pos)
            elem_format, pos = _value(data, pos)
            elements.append({"offset": elem_offset, "semantic": semantic,
                             "format": elem_format})
        streams.append({"slot": slot, "type": stream_type, "stride": stride,
                        "startOffset": start_offset, "elements": elements})
    vertex_buffer_offset, pos = _value(data, pos)
    vertex_buffer_size, pos = _value(data, pos)
    instance_number, pos = _value(data, pos)
    subgeometries_count, pos = _value(data, pos)
    subgeometries = []
    for _sub in range(subgeometries_count):
        sub_aabb = []
        for _a in range(6):
            value, pos = _value(data, pos)
            sub_aabb.append(value)
        start_index, pos = _value(data, pos)
        primitive_count, pos = _value(data, pos)
        cluster_index_bit_flag, pos = _value(data, pos)
        draw_order, pos = _value(data, pos)
        subgeometries.append({
            "aabb": {"min": sub_aabb[:3], "max": sub_aabb[3:]},
            "startIndex": start_index, "primitiveCount": primitive_count,
            "clusterIndexBitFlag": cluster_index_bit_flag,
            "drawOrder": draw_order})
    material_hash, pos = _value(data, pos)
    draw_priority_offset, pos = _value(data, pos)
    unknown_bool2 = data[pos]; pos += 1
    unknown_bool3 = data[pos]; pos += 1
    lod_near, pos = _value(data, pos)
    lod_far, pos = _value(data, pos)
    lod_fade, pos = _value(data, pos)
    unknown_bool4 = data[pos]; pos += 1
    unknown_bool5 = data[pos]; pos += 1
    parts_id, pos = _value(data, pos)
    parts_count, pos = _value(data, pos)
    mesh_parts = []
    for _p in range(parts_count):
        part_id, pos = _value(data, pos)
        part_start_index, pos = _value(data, pos)
        part_index_count, pos = _value(data, pos)
        mesh_parts.append({"partsId": part_id, "startIndex": part_start_index,
                           "indexCount": part_index_count})
    unknown_bool6 = data[pos]; pos += 1
    flags, pos = _value(data, pos)
    unknown_bool7 = data[pos]; pos += 1
    breakable_bone_index, pos = _value(data, pos)
    low_lod_shadow_cascade_no, pos = _value(data, pos)
    return {
        "name": name, "unknown": unknown, "boneIds": bone_ids,
        "vertexLayoutType": vertex_layout_type, "unknownBool": unknown_bool,
        "aabb": {"min": aabb_values[:3], "max": aabb_values[3:]},
        "isOrientedBB": bool(is_oriented_bb), "orientedBB": oriented_bb,
        "primitiveType": primitive_type,
        "faceIndicesCount": face_indices_count,
        "faceIndexType": face_index_type,
        "faceIndexBufferOffset": face_index_buffer_offset,
        "faceIndicesBufferSize": face_indices_buffer_size,
        "vertexCount": vertex_count,
        "vertexStreams": streams,
        "vertexBufferOffset": vertex_buffer_offset,
        "vertexBufferSize": vertex_buffer_size,
        "instanceNumber": instance_number,
        "subgeometries": subgeometries,
        "materialHash": material_hash,
        "drawPriorityOffset": draw_priority_offset,
        "lodNear": lod_near, "lodFar": lod_far, "lodFade": lod_fade,
        "partsId": parts_id, "parts": mesh_parts,
        "flags": flags, "breakableBoneIndex": breakable_bone_index,
        "lowLodShadowCascadeNo": low_lod_shadow_cascade_no,
    }, pos


# ---------------------------------------------------------------------------
# glTF 2.0 construction
# ---------------------------------------------------------------------------

def _component_size(component_type: int) -> int:
    return {5120: 1, 5121: 1, 5122: 2, 5123: 2, 5125: 4, 5126: 4}[component_type]


def _accessor_type(num_components: int) -> str:
    return {1: "SCALAR", 2: "VEC2", 3: "VEC3", 4: "VEC4"}.get(
        num_components, f"MAT{num_components // 4}")


def _kinedriver_extras(kdi: dict | None) -> dict | None:
    if not kdi:
        return None
    rh = kdi["read_header"]
    return {
        "mode": rh["mode"],
        "is_chara_viewer": rh["isCharaViewer"],
        "source_count": rh["SourceNum"],
        "target_count": rh["TargetNum"],
        "link_count": rh["LinkNum"],
        "string_count": rh["StringNum"],
        "sources": [
            {"type": s["type_name"], "name": s["name"],
             "base_space_node_name_id": s["baseSpaceNodeNameId"],
             "num_source_objects": s["numSourceObjects"]}
            for s in kdi["sources"]],
        "targets": [
            {"type": t["type_name"], "name": t["name"],
             **({"target_node": t["targetNodeName"]}
                if "targetNodeName" in t else {})}
            for t in kdi["targets"]],
        "link_datas": [
            {"type": l["type_name"], "in_source_no": l["inSourceNo"],
             "in_source_param": l["inSourceParam"],
             "out_target_no": l["outTargetNo"],
             "out_target_param": l["outTargetParam"],
             "is_material": l["isMaterial"],
             **({"coef": l["coef"]} if "coef" in l else {}),
             **({"numkey": l["numkey"]} if "numkey" in l else {})}
            for l in kdi["link_datas"]],
    }


def _material_from_gmtl(gmtl: dict | None) -> dict | None:
    if not gmtl:
        return None
    slots = gmtl.get("texture_slots", {})
    material = {
        "name": gmtl.get("name") or "ffxv_material",
        "pbrMetallicRoughness": {
            "baseColorFactor": [1.0, 1.0, 1.0, 1.0],
            "metallicFactor": 0.0,
            "roughnessFactor": 1.0,
        },
        "doubleSided": True,
        "extras": {
            "ffxv_material": {
                "name": gmtl.get("name"),
                "nameHash": gmtl.get("nameHash"),
                "shader_hints": gmtl.get("shader_hints", {}),
                "texture_slots": slots,
                "parameters": gmtl.get("parameters", {}),
            }
        },
    }
    return material


def build_gltf(gmdl: dict, gpubin: bytes | None = None,
               amdl: dict | None = None, kdi: dict | None = None,
               gmtl: dict | None = None) -> tuple[dict, bytes]:
    """Build a glTF 2.0 document + its BIN buffer from parsed inputs.

    gpubin carries the actual vertex/index payloads; without it the accessors
    are still emitted with correct counts/strides but empty buffer data is
    flagged in extras (structural validation still passes because
    bufferViews reference the (empty) bin conservatively only when data
    exists).
    """
    bin_chunks: list[bytes] = []
    buffer_views: list[dict] = []
    accessors: list[dict] = []
    meshes_out: list[dict] = []
    nodes: list[dict] = []
    skins: list[dict] = []
    materials: list[dict] = []
    primitives_without_data: 0 = 0  # placeholder, removed below

    def _add_buffer_view(blob: bytes, stride: int | None = None) -> int:
        offset = 0
        length = len(blob)
        if bin_chunks:
            offset = sum(len(c) for c in bin_chunks)
            pad = (-offset) % 4
            if pad:
                bin_chunks.append(b"\x00" * pad)
                offset += pad
        buffer_views.append({"buffer": 0, "byteOffset": offset,
                             "byteLength": length, "target": 34962})
        if stride:
            buffer_views[-1]["byteStride"] = stride
        bin_chunks.append(blob)
        return len(buffer_views) - 1

    def _add_accessor(bv: int, component_type: int, count: int,
                      num_components: int, normalized: bool = False,
                      mins: list | None = None, maxs: list | None = None) -> int:
        acc = {
            "bufferView": bv, "componentType": component_type, "count": count,
            "type": _accessor_type(num_components),
        }
        if normalized:
            acc["normalized"] = True
        if mins is not None:
            acc["min"] = mins
        if maxs is not None:
            acc["max"] = maxs
        accessors.append(acc)
        return len(accessors) - 1

    missing_payloads = 0

    # ---- materials (from gmtl when provided) --------------------------------
    gmtl_material = _material_from_gmtl(gmtl)
    if gmtl_material is not None:
        materials.append(gmtl_material)
    if not materials:
        materials.append({
            "name": "ffxv_default",
            "pbrMetallicRoughness": {
                "baseColorFactor": [1.0, 1.0, 1.0, 1.0],
                "metallicFactor": 0.0, "roughnessFactor": 1.0},
        })

    # ---- meshes -------------------------------------------------------------
    for obj in gmdl["meshObjects"]:
        for mesh in obj["meshes"]:
            attributes: dict[str, int] = {}
            vertex_count = mesh["vertexCount"]
            for stream in mesh["vertexStreams"]:
                stride = stream["stride"]
                for element in stream["elements"]:
                    attribute = SEMANTIC_TO_GLTF.get(element["semantic"])
                    if attribute is None or element["format"] not in \
                            VERTEX_FORMAT_MAP:
                        continue
                    component_type, num_components, normalized = \
                        VERTEX_FORMAT_MAP[element["format"]]
                    blob = b""
                    if gpubin is not None:
                        start = mesh["vertexBufferOffset"] + \
                            stream["startOffset"]
                        end = start + stride * vertex_count
                        if end <= len(gpubin):
                            blob = gpubin[start:end]
                        else:
                            missing_payloads += 1
                    if blob or gpubin is None:
                        bv = _add_buffer_view(blob, stride or None)
                        mins = maxs = None
                        if attribute == "POSITION" and blob:
                            positions = []
                            for vi in range(vertex_count):
                                base = vi * stride + element["offset"]
                                positions.append(struct.unpack_from(
                                    "<3f", blob, base))
                            if positions:
                                mins = [round(min(p[i] for p in positions), 6)
                                        for i in range(3)]
                                maxs = [round(max(p[i] for p in positions), 6)
                                        for i in range(3)]
                        attributes[attribute] = _add_accessor(
                            bv, component_type, vertex_count, num_components,
                            normalized, mins, maxs)
            index_accessor = None
            index_count = mesh["faceIndicesCount"]
            if index_count:
                component_type = 5123 if mesh["faceIndexType"] == 0 else 5125
                blob = b""
                if gpubin is not None:
                    start = mesh["faceIndexBufferOffset"]
                    end = start + index_count * _component_size(component_type)
                    if end <= len(gpubin):
                        blob = gpubin[start:end]
                    else:
                        missing_payloads += 1
                if blob or gpubin is None:
                    bv = _add_buffer_view(blob)
                    buffer_views[-1]["target"] = 34963
                    index_accessor = _add_accessor(
                        bv, component_type, index_count, 1)
            primitives = []
            for sub in mesh["subgeometries"]:
                primitive = {"attributes": dict(attributes), "mode": 4}
                if index_accessor is not None:
                    primitive["indices"] = index_accessor
                    primitive["extras"] = {"ffxv_subgeometry": {
                        "startIndex": sub["startIndex"],
                        "primitiveCount": sub["primitiveCount"],
                        "drawOrder": sub["drawOrder"]}}
                primitive["material"] = 0
                primitives.append(primitive)
            meshes_out.append({
                "name": mesh["name"] or obj["name"],
                "primitives": primitives,
                "extras": {"ffxv_materialHash": mesh["materialHash"]}})

    # ---- skeleton (from amdl when provided) ---------------------------------
    if amdl:
        skel = _skeletal_anim_info(amdl)
        bone_names = amdl["pose"]["boneNames"]
        rotations = skel.get("modelSpaceBoneRotations", [])
        translations = skel.get("modelSpaceBoneTranslations", [])
        parents = skel.get("parentIndices", [])
        bind_pose = skel.get("bindPoseTransformations", [])
        base_node = len(nodes)
        for i, bone_name in enumerate(bone_names):
            node: dict = {"name": bone_name or f"bone_{i}"}
            if i < len(translations):
                node["translation"] = [translations[i][0], translations[i][1],
                                       translations[i][2]]
            if i < len(rotations):
                node["rotation"] = [rotations[i][0], rotations[i][1],
                                    rotations[i][2], rotations[i][3]]
            nodes.append(node)
        for i in range(len(bone_names)):
            if i < len(parents) and 0 <= parents[i] < len(bone_names):
                nodes[base_node + parents[i]].setdefault(
                    "children", []).append(base_node + i)
        if bind_pose:
            matrices = b""
            for mat in bind_pose[:len(bone_names)]:
                # row-major 4x4 -> glTF column-major
                col_major = [mat[c * 4 + r] for r in range(4) for c in range(4)]
                matrices += struct.pack("<16f", *col_major)
            bv = _add_buffer_view(matrices)
            ibm_accessor = _add_accessor(bv, 5126, len(bone_names), 16)
            skins.append({
                "name": f"{gmdl.get('name') or 'ffxv'}_skin",
                "joints": [base_node + i for i in range(len(bone_names))],
                "inverseBindMatrices": ibm_accessor})
        for mesh_index in range(len(meshes_out)):
            mesh_node = {"mesh": mesh_index,
                         "name": meshes_out[mesh_index].get("name")}
            if skins:
                mesh_node["skin"] = 0
            nodes.append(mesh_node)
    else:
        for mesh_index in range(len(meshes_out)):
            nodes.append({"mesh": mesh_index,
                          "name": meshes_out[mesh_index].get("name")})

    root_children = list(range(len(nodes)))
    scene = {"nodes": root_children}
    gltf: dict = {
        "asset": {
            "version": GLTF_VERSION,
            "generator": "FFXVLE Direction B Wave 1 (tools/assets/gmdl_to_gltf.py)",
        },
        "scene": 0,
        "scenes": [scene],
        "nodes": nodes,
        "meshes": meshes_out,
        "materials": materials,
        "accessors": accessors,
        "bufferViews": buffer_views,
        "buffers": [{"byteLength": 0}],  # patched after chunks finalize
        "extras": {
            "ffxv_source": {
                "name": gmdl.get("name"),
                "assetHash": gmdl.get("assetHash"),
                "dependencies": gmdl.get("dependencies", []),
                "opaque_regions": gmdl.get("opaque_regions", []),
                "missing_payloads": missing_payloads,
                "gpubin_provided": gpubin is not None,
            },
        },
    }
    if skins:
        gltf["skins"] = skins
    kinedriver = _kinedriver_extras(kdi)
    if kinedriver:
        gltf["extras"]["ffxv_kinedriver"] = kinedriver
    if amdl:
        gltf["extras"]["ffxv_skeleton"] = {
            "boneNames": amdl["pose"]["boneNames"],
            "customUserData": [
                {"type": c["type_name"], "boneCount":
                    c["data"].get("boneCount")}
                for c in amdl.get("customUserData", [])]}
        for region in amdl.get("opaque_regions", []):
            gltf["extras"]["ffxv_source"]["opaque_regions"].append(region)
    bin_bytes = b"".join(bin_chunks)
    gltf["buffers"][0]["byteLength"] = len(bin_bytes)
    if not bin_bytes:
        # a glTF must have at least one buffer entry only if data exists;
        # drop the empty placeholder to stay minimal and valid
        gltf.pop("buffers")
        gltf.pop("bufferViews")
        for mesh in gltf["meshes"]:
            for primitive in mesh["primitives"]:
                primitive.pop("indices", None)
                primitive["attributes"] = {}
        for accessor_index in range(len(accessors)):
            pass
        gltf["accessors"] = []
        if skins:
            for skin in gltf["skins"]:
                skin.pop("inverseBindMatrices", None)
    license_guardrails.attach_license(gltf)
    return gltf, bin_bytes


def _skeletal_anim_info(amdl: dict) -> dict:
    for entry in amdl.get("customUserData", []):
        if entry.get("type") == 0:
            return entry.get("data", {})
    return {}


def export_gltf(gltf: dict, bin_bytes: bytes, out_dir, stem: str,
                fmt: str = "glb") -> dict:
    """Write the glTF document (.gltf+.bin or single-file .glb) + guardrails.

    Returns {"outputs": {...}, "license": {...}}.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    outputs: dict[str, str] = {}
    if fmt == "glb":
        target = out_dir / f"{stem}.glb"
        target.write_bytes(_pack_glb(gltf, bin_bytes))
        outputs["glb"] = str(target)
    elif fmt == "gltf":
        doc = dict(gltf)
        if bin_bytes:
            doc = dict(gltf)
            doc["buffers"] = [dict(gltf["buffers"][0])]
            doc["buffers"][0]["uri"] = f"{stem}.bin"
        json_target = out_dir / f"{stem}.gltf"
        json_target.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        outputs["gltf"] = str(json_target)
        if bin_bytes:
            bin_target = out_dir / f"{stem}.bin"
            bin_target.write_bytes(bin_bytes)
            outputs["bin"] = str(bin_target)
    else:
        raise GltfValidationError(f"unknown export format {fmt!r}")
    outputs["license_warning"] = license_guardrails.write_license_warning(out_dir)
    outputs["license_sidecar"] = license_guardrails.write_license_sidecar(
        out_dir, stem)
    return {"outputs": outputs,
            "license": license_guardrails.license_metadata()}


def _pack_glb(gltf: dict, bin_bytes: bytes) -> bytes:
    json_bytes = json.dumps(gltf, separators=(",", ":")).encode("utf-8")
    json_bytes += b" " * ((-len(json_bytes)) % 4)
    padded_bin = bin_bytes + b"\x00" * ((-len(bin_bytes)) % 4)
    total = 12 + 8 + len(json_bytes) + (8 + len(padded_bin) if padded_bin else 0)
    out = bytearray()
    out += struct.pack("<III", 0x46546C67, 2, total)   # 'glTF', version 2
    out += struct.pack("<I4s", len(json_bytes), b"JSON")
    out += json_bytes
    if padded_bin:
        out += struct.pack("<I4s", len(padded_bin), b"BIN\x00")
        out += padded_bin
    return bytes(out)


# ---------------------------------------------------------------------------
# Structural validator
# ---------------------------------------------------------------------------

_VALID_COMPONENT_TYPES = {5120, 5121, 5122, 5123, 5125, 5126}
_VALID_ACCESSOR_TYPES = {
    "SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT2": 4, "MAT3": 9,
    "MAT4": 16}


def validate_gltf_structure(gltf: dict, bin_bytes: bytes) -> list:
    """Verify bufferView byte bounds, accessor counts/types, skin joint
    indices, and the required glTF 2.0 fields.

    Returns the list of problems (empty list == structurally valid).
    """
    problems: list[str] = []
    asset = gltf.get("asset")
    if not isinstance(asset, dict) or asset.get("version") != "2.0":
        problems.append("asset.version must be the string '2.0'")
    if not gltf.get("scenes") or gltf.get("scene") is None:
        problems.append("scenes array / scene index are required")
    if not gltf.get("nodes"):
        problems.append("nodes array is required and empty")
    buffers = gltf.get("buffers", [])
    buffer_views = gltf.get("bufferViews", [])
    for bi, buffer in enumerate(buffers):
        declared = buffer.get("byteLength")
        if not isinstance(declared, int) or declared < 0:
            problems.append(f"buffers[{bi}].byteLength invalid: {declared}")
            continue
        if buffer.get("uri") is None and declared > len(bin_bytes):
            problems.append(
                f"buffers[{bi}] (BIN-backed) declares {declared} bytes but "
                f"the binary buffer holds {len(bin_bytes)}")
    for vi, view in enumerate(buffer_views):
        buffer_index = view.get("buffer", 0)
        if buffer_index >= len(buffers):
            problems.append(f"bufferViews[{vi}].buffer out of range")
            continue
        offset = view.get("byteOffset", 0)
        length = view.get("byteLength", 0)
        if offset < 0 or length < 0:
            problems.append(f"bufferViews[{vi}] has negative offset/length")
        elif buffers[buffer_index].get("uri") is None and \
                offset + length > len(bin_bytes):
            problems.append(
                f"bufferViews[{vi}] bounds {offset}+{length} exceed the "
                f"binary buffer ({len(bin_bytes)} bytes)")
        if view.get("byteStride") is not None and view["byteStride"] > 255:
            problems.append(f"bufferViews[{vi}].byteStride > 255")
    accessors = gltf.get("accessors", [])
    for ai, accessor in enumerate(accessors):
        if accessor.get("componentType") not in _VALID_COMPONENT_TYPES:
            problems.append(f"accessors[{ai}].componentType invalid")
        if accessor.get("type") not in _VALID_ACCESSOR_TYPES:
            problems.append(f"accessors[{ai}].type invalid: "
                            f"{accessor.get('type')!r}")
        count = accessor.get("count")
        if not isinstance(count, int) or count <= 0:
            problems.append(f"accessors[{ai}].count must be positive: {count}")
        bv = accessor.get("bufferView")
        if bv is not None and not (0 <= bv < len(buffer_views)):
            problems.append(f"accessors[{ai}].bufferView out of range")
    for mi, mesh in enumerate(gltf.get("meshes", [])):
        if not mesh.get("primitives"):
            problems.append(f"meshes[{mi}] has no primitives")
        for pi, primitive in enumerate(mesh["primitives"]):
            if "POSITION" not in primitive.get("attributes", {}):
                problems.append(
                    f"meshes[{mi}].primitives[{pi}] lacks POSITION")
            if primitive.get("mode", 4) != 4:
                problems.append(
                    f"meshes[{mi}].primitives[{pi}] mode "
                    f"{primitive.get('mode')} unsupported (TRIANGLES only)")
    nodes = gltf.get("nodes", [])
    for si, skin in enumerate(gltf.get("skins", [])):
        joints = skin.get("joints")
        if not joints:
            problems.append(f"skins[{si}].joints empty")
        for joint in joints:
            if not isinstance(joint, int) or not (0 <= joint < len(nodes)):
                problems.append(
                    f"skins[{si}] joint index out of range: {joint}")
        ibm = skin.get("inverseBindMatrices")
        if ibm is not None:
            if not (0 <= ibm < len(accessors)):
                problems.append(
                    f"skins[{si}].inverseBindMatrices accessor out of range")
            else:
                accessor = accessors[ibm]
                if accessor.get("type") != "MAT4":
                    problems.append(
                        f"skins[{si}].inverseBindMatrices must be MAT4")
                if accessor.get("count") != len(joints):
                    problems.append(
                        f"skins[{si}] inverseBindMatrices count "
                        f"{accessor.get('count')} != joint count {len(joints)}")
    for mi, material in enumerate(gltf.get("materials", [])):
        if "pbrMetallicRoughness" not in material:
            problems.append(f"materials[{mi}] lacks pbrMetallicRoughness")
    return problems


def convert_gmdl(gmdl_data: bytes, gpubin: bytes | None = None,
                 amdl_data: bytes | None = None, kdi_data: bytes | None = None,
                 gmtl_data: bytes | None = None, out_dir=None,
                 stem: str = "model", fmt: str = "glb") -> dict:
    """One-call pipeline: parse everything, build, validate, export.

    Returns {"outputs", "license", "validation", "summaries", "parse"}.
    Raises GltfValidationError when the built document fails validation.
    """
    from . import btex_converter, skeleton_parsers  # stdlib-only locals

    gmdl = parse_gmdl(gmdl_data)
    amdl = skeleton_parsers.parse_amdl(amdl_data) if amdl_data else None
    kdi = skeleton_parsers.parse_kdi(kdi_data) if kdi_data else None
    gmtl = btex_converter.parse_gmtl(gmtl_data) if gmtl_data else None
    gltf, bin_bytes = build_gltf(gmdl, gpubin, amdl, kdi, gmtl)
    problems = validate_gltf_structure(gltf, bin_bytes)
    if problems:
        raise GltfValidationError("; ".join(problems))
    result = {
        "validation": {"status": "pass", "problems": []},
        "summaries": {
            "mesh_count": len(gltf["meshes"]),
            "node_count": len(gltf["nodes"]),
            "bone_count": (len(gltf["skins"][0]["joints"])
                           if gltf.get("skins") else 0),
            "material_count": len(gltf["materials"]),
            "kinedriver": gltf.get("extras", {}).get("ffxv_kinedriver"),
            "material_name": (gmtl or {}).get("name"),
            "texture_slots": (gmtl or {}).get("texture_slots"),
        },
        "parse": {"gmdl": gmdl, "amdl": amdl, "kdi": kdi, "gmtl": gmtl},
    }
    if out_dir is not None:
        exported = export_gltf(gltf, bin_bytes, out_dir, stem, fmt)
        result["outputs"] = exported["outputs"]
        result["license"] = exported["license"]
    return result







