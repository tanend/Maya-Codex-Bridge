"""Authenticated local socket bridge for Autodesk Maya 2027.

Load this Python plug-in in Maya's Plug-in Manager.  It starts a loopback-only
server and routes a small allowlisted set of requests to Maya's Python API on
Maya's main thread.  It does not use desktop automation or execute arbitrary
MEL/Python received from a client.
"""

from __future__ import annotations

from contextlib import contextmanager
import fnmatch
import hmac
import json
import math
import os
import re
import shutil
import socketserver
import statistics
import subprocess
import sys
import tempfile
import threading
import zlib
from pathlib import Path

import maya.api.OpenMaya as om2
import maya.cmds as cmds
import maya.mel as mel
import maya.utils as maya_utils
import maya.OpenMaya as om1
import maya.OpenMayaMPx as ompx


PLUGIN_VERSION = "0.4.0"
DEFAULT_CONFIG_PATH = Path.home() / ".maya_codex_bridge" / "config.json"
MAX_REQUEST_BYTES = 12_000_000
MAX_VERTICES = 200_000
MAX_FACES = 300_000
MAX_UVS = 100_000
SAFE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SAFE_TEXTURE_EXTENSIONS = {".bmp", ".dds", ".exr", ".hdr", ".iff", ".jpeg", ".jpg", ".png", ".psd", ".tga", ".tif", ".tiff", ".tx"}
PLACE2D_CONNECTIONS = [
    ("coverage", "coverage"),
    ("translateFrame", "translateFrame"),
    ("rotateFrame", "rotateFrame"),
    ("mirrorU", "mirrorU"),
    ("mirrorV", "mirrorV"),
    ("stagger", "stagger"),
    ("wrapU", "wrapU"),
    ("wrapV", "wrapV"),
    ("repeatUV", "repeatUV"),
    ("offset", "offset"),
    ("rotateUV", "rotateUV"),
    ("noiseUV", "noiseUV"),
    ("vertexUvOne", "vertexUvOne"),
    ("vertexUvTwo", "vertexUvTwo"),
    ("vertexUvThree", "vertexUvThree"),
    ("vertexCameraOne", "vertexCameraOne"),
    ("outUV", "uvCoord"),
    ("outUvFilterSize", "uvFilterSize"),
]
_SERVICE = None


class BridgeError(RuntimeError):
    """A user-facing bridge error that is safe to return to Codex."""


def _config_path():
    return Path(os.environ.get("MAYA_CODEX_BRIDGE_CONFIG", str(DEFAULT_CONFIG_PATH))).expanduser()


def _load_config():
    path = _config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise BridgeError(f"找不到 Bridge 配置文件：{path}。请先运行安装脚本。") from error
    except json.JSONDecodeError as error:
        raise BridgeError(f"Bridge 配置文件不是有效 JSON：{path}") from error
    if not isinstance(data.get("token"), str) or not data["token"]:
        raise BridgeError("Bridge 配置中缺少 token。请重新运行安装脚本。")
    try:
        data["port"] = int(data.get("port", 17321))
    except (TypeError, ValueError) as error:
        raise BridgeError("Bridge 配置中的 port 必须是整数。") from error
    if not 1024 <= data["port"] <= 65535:
        raise BridgeError("Bridge 配置中的 port 必须介于 1024 和 65535 之间。")
    export_root = Path(data.get("export_root", Path.home() / "Documents" / "MayaCodexBridgeExports")).expanduser().resolve()
    export_root.mkdir(parents=True, exist_ok=True)
    data["export_root"] = str(export_root)
    texture_roots = data.get("texture_roots", [str(export_root)])
    if not isinstance(texture_roots, list) or not texture_roots or any(not isinstance(value, str) or not value for value in texture_roots):
        raise BridgeError("Bridge 配置中的 texture_roots 必须是至少包含一个文件夹路径的数组。")
    data["texture_roots"] = [str(Path(value).expanduser().resolve()) for value in texture_roots]
    asset_roots = data.get("asset_roots", [])
    if not isinstance(asset_roots, list) or any(not isinstance(value, str) or not value for value in asset_roots):
        raise BridgeError("Bridge 配置中的 asset_roots 必须是文件夹路径字符串数组。")
    data["asset_roots"] = [str(Path(value).expanduser().resolve()) for value in asset_roots]
    return data


def _safe_name(value, label="名称"):
    if not isinstance(value, str) or not SAFE_NAME.fullmatch(value):
        raise BridgeError(f"{label}只能使用字母、数字和下划线，且必须以字母或下划线开头。")
    return value


def _existing_transform(value, label="对象"):
    if not isinstance(value, str) or not cmds.objExists(value):
        raise BridgeError(f"{label}不存在：{value}")
    node_type = cmds.nodeType(value)
    if node_type not in ("transform", "joint"):
        parents = cmds.listRelatives(value, parent=True, fullPath=True) or []
        if parents and cmds.nodeType(parents[0]) in ("transform", "joint"):
            value = parents[0]
        else:
            raise BridgeError(f"{label}必须是 transform 或 joint：{value}")
    return (cmds.ls(value, long=True) or [value])[0]


def _mesh_transform(value, label="网格"):
    transform = _existing_transform(value, label)
    shapes = cmds.listRelatives(transform, shapes=True, noIntermediate=True, fullPath=True) or []
    if not any(cmds.nodeType(shape) == "mesh" for shape in shapes):
        raise BridgeError(f"{label}不是包含 polygon mesh 的 transform：{value}")
    return transform


def _number_vector(value, label, minimum=None, maximum=None):
    if not isinstance(value, list) or len(value) != 3:
        raise BridgeError(f"{label}必须是三个数字组成的数组。")
    result = []
    for item in value:
        if not isinstance(item, (int, float)) or isinstance(item, bool):
            raise BridgeError(f"{label}必须是三个数字组成的数组。")
        item = float(item)
        if not math.isfinite(item):
            raise BridgeError(f"{label}中的数字必须是有限值。")
        if minimum is not None and item < minimum:
            raise BridgeError(f"{label}不能小于 {minimum}。")
        if maximum is not None and item > maximum:
            raise BridgeError(f"{label}不能大于 {maximum}。")
        result.append(item)
    return result


def _uv_pair(value, label):
    if not isinstance(value, list) or len(value) != 2:
        raise BridgeError(f"{label}必须是两个数字组成的 [u, v] 数组。")
    result = []
    for item in value:
        if not isinstance(item, (int, float)) or isinstance(item, bool) or not math.isfinite(float(item)):
            raise BridgeError(f"{label}必须是两个有限数字组成的 [u, v] 数组。")
        result.append(float(item))
    return result


def _rgb_bytes(value, label):
    if not isinstance(value, list) or len(value) != 3:
        raise BridgeError(f"{label}必须是三个 0 到 255 的整数组成的数组。")
    if any(not isinstance(item, int) or isinstance(item, bool) or not 0 <= item <= 255 for item in value):
        raise BridgeError(f"{label}必须是三个 0 到 255 的整数组成的数组。")
    return list(value)


def _mesh_function(transform):
    selection = om2.MSelectionList()
    selection.add(transform)
    dag_path = selection.getDagPath(0)
    if dag_path.node().hasFn(om2.MFn.kTransform):
        dag_path.extendToShape()
    return om2.MFnMesh(dag_path)


def _resolve_uv_set(mesh_fn, requested, create_if_missing=False):
    uv_sets = list(mesh_fn.getUVSetNames())
    if requested is None:
        if not uv_sets:
            raise BridgeError("网格没有 UV Set；请明确提供 uv_set 并设置 create_if_missing=true。")
        current = mesh_fn.currentUVSetName()
        if current not in uv_sets:
            raise BridgeError("无法确定网格的当前 UV Set。")
        return current, uv_sets, False
    uv_set = _safe_name(requested, "UV Set 名称")
    if uv_set in uv_sets:
        return uv_set, uv_sets, False
    if not create_if_missing:
        raise BridgeError(f"UV Set 不存在：{uv_set}。如需创建，请设置 create_if_missing=true。")
    created = mesh_fn.createUVSet(uv_set)
    if created != uv_set:
        raise BridgeError(f"Maya 未能按指定名称创建 UV Set：请求 {uv_set}，实际 {created}。")
    return uv_set, list(mesh_fn.getUVSetNames()), True


def _safe_export_destination(filename, suffix):
    if not isinstance(filename, str) or not filename or Path(filename).name != filename:
        raise BridgeError("filename 只能是文件名，不能包含文件夹路径。")
    if not filename.lower().endswith(suffix):
        filename = f"{filename}{suffix}"
    if not re.fullmatch(rf"[A-Za-z0-9_.-]+{re.escape(suffix)}", filename, flags=re.IGNORECASE):
        raise BridgeError(f"filename 只能包含字母、数字、下划线、连字符和点，并以 {suffix} 结束。")
    config = _load_config()
    export_root = Path(config["export_root"]).resolve()
    destination = (export_root / filename).resolve()
    if os.path.commonpath([str(export_root), str(destination)]) != str(export_root):
        raise BridgeError("导出路径不在 Bridge 配置的安全目录内。")
    return destination


def _safe_texture_file(value):
    if not isinstance(value, str) or not value:
        raise BridgeError("texture_path 必须是允许目录内现有贴图文件的绝对路径。")
    requested = Path(value).expanduser()
    if not requested.is_absolute():
        raise BridgeError("texture_path 必须是绝对路径。")
    try:
        resolved = requested.resolve(strict=True)
    except OSError as error:
        raise BridgeError(f"贴图文件不存在或无法访问：{requested}") from error
    if not resolved.is_file():
        raise BridgeError(f"texture_path 不是文件：{resolved}")
    if resolved.suffix.lower() not in SAFE_TEXTURE_EXTENSIONS:
        allowed = ", ".join(sorted(SAFE_TEXTURE_EXTENSIONS))
        raise BridgeError(f"不支持的贴图扩展名：{resolved.suffix}。允许：{allowed}")
    roots = [Path(value).resolve() for value in _load_config()["texture_roots"]]
    if not any(os.path.commonpath([str(root), str(resolved)]) == str(root) for root in roots):
        raise BridgeError(f"贴图文件不在 Bridge 配置的 texture_roots 内：{resolved}")
    return resolved


def _skin_cluster(mesh):
    history = cmds.listHistory(mesh, pruneDagObjects=True) or []
    clusters = cmds.ls(history, type="skinCluster") or []
    return clusters[0] if clusters else None


def _long_node_name(value):
    matches = cmds.ls(value, long=True) or []
    return matches[0] if len(matches) == 1 else value


def _matrix_values(value, label):
    if isinstance(value, (list, tuple)) and len(value) == 1 and isinstance(value[0], (list, tuple)):
        value = value[0]
    if not isinstance(value, (list, tuple)) or len(value) != 16:
        raise BridgeError(f"无法读取 {label} 的 4x4 矩阵。")
    return [float(item) for item in value]


def _matrix_delta(first, second):
    return max(abs(left - right) for left, right in zip(first, second))


def _dag_ancestors(node):
    result = []
    current = _long_node_name(node)
    while current and cmds.objExists(current):
        if cmds.nodeType(current) in ("transform", "joint"):
            result.append(current)
        parents = cmds.listRelatives(current, parent=True, fullPath=True) or []
        current = parents[0] if parents else None
    return result


def _dag_pose_member_slots(pose):
    try:
        indices = [int(value) for value in (cmds.getAttr(f"{pose}.members", multiIndices=True) or [])]
    except RuntimeError as error:
        raise BridgeError(f"无法读取 bindPose {pose} 的 members 数组：{error}") from error
    slots = {}
    duplicate_members = {}
    for index in sorted(indices):
        sources = cmds.listConnections(
            f"{pose}.members[{index}]",
            source=True,
            destination=False,
            plugs=True,
        ) or []
        for source in sources:
            node = source.split(".", 1)[0]
            if not cmds.objExists(node):
                continue
            member = _long_node_name(node)
            if member in slots and slots[member] != index:
                duplicate_members.setdefault(member, [slots[member]]).append(index)
            else:
                slots[member] = index
            break
    return slots, {member: sorted(set(values)) for member, values in duplicate_members.items()}


def _dag_pose_members(pose):
    slots, _duplicates = _dag_pose_member_slots(pose)
    return sorted(slots)


def _safe_plug_connections(plug, source, destination, node_type=None):
    kwargs = {
        "source": source,
        "destination": destination,
        "plugs": True,
    }
    if node_type:
        kwargs["type"] = node_type
    try:
        return sorted(set(cmds.listConnections(plug, **kwargs) or []))
    except RuntimeError:
        return []


def _plug_node(plug):
    node = plug.split(".", 1)[0]
    return _long_node_name(node) if cmds.objExists(node) else node


def _plug_matches(plug, node, attribute):
    return _plug_node(plug) == _long_node_name(node) and plug.split(".", 1)[-1] == attribute


def _joint_bind_pose_link_status(cluster, pose, influences, tolerance):
    influence_indices = _skin_influence_indices(cluster)
    member_slots, duplicate_members = _dag_pose_member_slots(pose)
    status = []
    for influence in influences:
        slot = member_slots.get(influence)
        influence_index = influence_indices.get(influence)
        entry = {
            "joint": influence,
            "memberSlot": slot,
            "skinClusterIndex": influence_index,
            "connectedToTarget": False,
            "repairableLink": False,
            "blockers": [],
        }
        if influence in duplicate_members:
            entry["blockers"].append("该影响对象在 bindPose members 数组中出现多次")
        if slot is None:
            entry["blockers"].append("bindPose members 数组没有该影响对象")
        if influence_index is None:
            entry["blockers"].append("无法解析 skinCluster influence index")
        bind_pose_plug = f"{influence}.bindPose"
        if cmds.nodeType(influence) != "joint" or not cmds.objExists(bind_pose_plug):
            entry["blockers"].append("影响对象不是带 bindPose 属性的 joint")
            status.append(entry)
            continue

        destinations = _safe_plug_connections(
            bind_pose_plug,
            source=False,
            destination=True,
            node_type="dagPose",
        )
        entry["bindPoseDestinations"] = destinations
        target_attribute = f"worldMatrix[{slot}]" if slot is not None else None
        target_plug = f"{pose}.{target_attribute}" if target_attribute else None
        entry["targetWorldMatrix"] = target_plug
        target_sources = _safe_plug_connections(
            target_plug, source=True, destination=False
        ) if target_plug else []
        entry["targetSources"] = target_sources
        entry["connectedToTarget"] = bool(target_attribute) and any(
            _plug_matches(destination, pose, target_attribute)
            for destination in destinations
        )
        other_destinations = [
            destination for destination in destinations
            if not target_attribute or not _plug_matches(destination, pose, target_attribute)
        ]
        entry["otherBindPoseDestinations"] = other_destinations
        unexpected_sources = [
            source for source in target_sources
            if not _plug_matches(source, influence, "bindPose")
        ]
        if unexpected_sources:
            entry["blockers"].append("目标 dagPose worldMatrix 已由其他属性驱动")

        if influence_index is not None and slot is not None:
            try:
                inverse_bind = om2.MMatrix(_matrix_values(
                    cmds.getAttr(f"{cluster}.bindPreMatrix[{influence_index}]"),
                    f"{cluster}.bindPreMatrix[{influence_index}]",
                ))
                bind_world = [float(value) for value in inverse_bind.inverse()]
                joint_bind_pose = _matrix_values(
                    cmds.getAttr(bind_pose_plug), bind_pose_plug
                )
                pose_world = _matrix_values(
                    cmds.getAttr(target_plug), target_plug
                )
                entry["jointBindPoseMatrixDelta"] = _matrix_delta(bind_world, joint_bind_pose)
                entry["poseWorldMatrixDelta"] = _matrix_delta(bind_world, pose_world)
                other_destination_status = []
                for destination in other_destinations:
                    destination_attribute = destination.split(".", 1)[-1]
                    destination_node = destination.split(".", 1)[0]
                    destination_entry = {"plug": destination, "matrixDelta": None, "valid": False}
                    if (
                        cmds.objExists(destination_node)
                        and cmds.nodeType(destination_node) == "dagPose"
                        and destination_attribute.startswith("worldMatrix[")
                    ):
                        try:
                            destination_matrix = _matrix_values(
                                cmds.getAttr(destination), destination
                            )
                            destination_entry["matrixDelta"] = _matrix_delta(bind_world, destination_matrix)
                            destination_entry["valid"] = destination_entry["matrixDelta"] <= tolerance
                        except (RuntimeError, TypeError, ValueError):
                            destination_entry["valid"] = False
                    other_destination_status.append(destination_entry)
                entry["otherDestinationStatus"] = other_destination_status
                if any(not item["valid"] for item in other_destination_status):
                    entry["blockers"].append("其他 dagPose worldMatrix 连接与真实绑定矩阵不一致")
                if entry["jointBindPoseMatrixDelta"] > tolerance:
                    entry["blockers"].append("joint.bindPose 矩阵与 skinCluster 真实绑定矩阵不一致")
                if entry["poseWorldMatrixDelta"] > tolerance:
                    entry["blockers"].append("dagPose worldMatrix 与 skinCluster 真实绑定矩阵不一致")
            except (RuntimeError, TypeError, ValueError) as error:
                entry["blockers"].append(f"无法验证 bindPose 矩阵：{error}")

        entry["repairableLink"] = (
            not entry["connectedToTarget"] and not entry["blockers"]
        )
        status.append(entry)
    return status


def _dag_pose_graph_details(pose, required_members, missing_members):
    """Read the exact dagPose array wiring without changing the scene."""
    try:
        indices = [int(value) for value in (cmds.getAttr(f"{pose}.members", multiIndices=True) or [])]
        index_error = None
    except RuntimeError as error:
        indices = []
        index_error = str(error)

    required_set = set(required_members)
    member_slots = []
    for index in sorted(indices):
        member_sources = _safe_plug_connections(
            f"{pose}.members[{index}]", source=True, destination=False
        )
        source_nodes = {
            _long_node_name(plug.split(".", 1)[0])
            for plug in member_sources
            if plug and cmds.objExists(plug.split(".", 1)[0])
        }
        if not source_nodes.intersection(required_set):
            continue
        try:
            global_value = bool(cmds.getAttr(f"{pose}.global[{index}]"))
        except RuntimeError:
            global_value = None
        member_slots.append({
            "index": index,
            "memberSources": member_sources,
            "parentSources": _safe_plug_connections(
                f"{pose}.parents[{index}]", source=True, destination=False
            ),
            "global": global_value,
        })

    missing_node_connections = []
    for member in missing_members:
        bind_pose_sources = []
        bind_pose_plug = f"{member}.bindPose"
        if cmds.objExists(bind_pose_plug):
            bind_pose_sources = _safe_plug_connections(
                bind_pose_plug, source=True, destination=False, node_type="dagPose"
            )
        missing_node_connections.append({
            "member": member,
            "messageDestinations": _safe_plug_connections(
                f"{member}.message", source=False, destination=True, node_type="dagPose"
            ),
            "bindPoseSources": bind_pose_sources,
        })

    return {
        "memberArrayIndices": sorted(indices),
        "memberArrayIndexError": index_error,
        "requiredMemberSlots": member_slots,
        "missingNodeConnections": missing_node_connections,
    }


def _bind_pose_nodes():
    result = []
    for pose in cmds.ls(type="dagPose", long=True) or []:
        try:
            if bool(cmds.getAttr(f"{pose}.bindPose")):
                result.append(pose)
        except RuntimeError:
            continue
    return sorted(result)


def _skin_cluster_pose_connections(cluster):
    poses = cmds.listConnections(
        f"{cluster}.bindPose",
        source=True,
        destination=False,
        type="dagPose",
    ) or []
    return sorted({_long_node_name(pose) for pose in poses})


def _skin_influence_indices(cluster):
    result = {}
    indices = cmds.getAttr(f"{cluster}.matrix", multiIndices=True) or []
    for index in indices:
        sources = cmds.listConnections(
            f"{cluster}.matrix[{int(index)}]",
            source=True,
            destination=False,
        ) or []
        for source in sources:
            if cmds.objExists(source) and cmds.nodeType(source) in ("joint", "transform"):
                result[_long_node_name(source)] = int(index)
                break
    return result


def _skin_bind_matrix_status(cluster, influences, tolerance):
    indices = _skin_influence_indices(cluster)
    status = []
    for influence in influences:
        index = indices.get(influence)
        if index is None:
            status.append({"joint": influence, "index": None, "verified": False, "reason": "无法解析 skinCluster influence index"})
            continue
        try:
            inverse_bind = om2.MMatrix(_matrix_values(
                cmds.getAttr(f"{cluster}.bindPreMatrix[{index}]"),
                f"{cluster}.bindPreMatrix[{index}]",
            ))
            bind_world = [float(value) for value in inverse_bind.inverse()]
            current_world = _matrix_values(cmds.getAttr(f"{influence}.worldMatrix[0]"), f"{influence}.worldMatrix[0]")
            delta = _matrix_delta(bind_world, current_world)
            status.append({"joint": influence, "index": index, "verified": True, "atBindMatrix": delta <= tolerance, "maxDelta": delta})
        except (RuntimeError, TypeError, ValueError) as error:
            status.append({"joint": influence, "index": index, "verified": False, "reason": str(error)})
    return status


def _mesh_bounds(mesh):
    bounds = cmds.exactWorldBoundingBox(mesh)
    if len(bounds) != 6:
        raise BridgeError(f"无法读取 {mesh} 的边界。")
    minimum = [float(bounds[0]), float(bounds[1]), float(bounds[2])]
    maximum = [float(bounds[3]), float(bounds[4]), float(bounds[5])]
    size = [maximum[index] - minimum[index] for index in range(3)]
    if any(value <= 0.00001 for value in size):
        raise BridgeError("角色网格的包围盒无效；请确认选择的是可见的 polygon mesh。")
    return {"min": minimum, "max": maximum, "size": size, "center": [(minimum[index] + maximum[index]) / 2.0 for index in range(3)]}


def _selection_meshes():
    result = []
    for value in cmds.ls(selection=True, long=True) or []:
        try:
            transform = _mesh_transform(value)
        except BridgeError:
            continue
        if transform not in result:
            result.append(transform)
    return result


def _status(_payload):
    config = _load_config()
    return {
        "mayaVersion": cmds.about(version=True),
        "apiVersion": cmds.about(apiVersion=True),
        "scene": cmds.file(query=True, sceneName=True) or "未保存场景",
        "selectionCount": len(cmds.ls(selection=True) or []),
        "bridgeVersion": PLUGIN_VERSION,
        "transport": "loopback socket + Maya Python API",
        "port": config["port"],
        "exportRoot": config["export_root"],
        "textureRoots": config["texture_roots"],
    }


def _get_selection(_payload):
    selection = cmds.ls(selection=True, long=True) or []
    meshes = []
    for transform in _selection_meshes():
        vertex_count = int(cmds.polyEvaluate(transform, vertex=True))
        face_count = int(cmds.polyEvaluate(transform, face=True))
        meshes.append({
            "transform": transform,
            "vertices": vertex_count,
            "faces": face_count,
            "bounds": _mesh_bounds(transform),
            "skinCluster": _skin_cluster(transform),
        })
    return {"selection": selection, "meshes": meshes}


def _scene_summary(payload):
    limit = payload.get("limit", 100)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
        raise BridgeError("limit 必须是 1 到 500 的整数。")
    transforms = []
    for shape in cmds.ls(type="mesh", long=True, noIntermediate=True) or []:
        parent = cmds.listRelatives(shape, parent=True, fullPath=True) or []
        if parent and parent[0] not in transforms:
            transforms.append(parent[0])
    entries = []
    for transform in transforms[:limit]:
        entries.append({
            "transform": transform,
            "vertices": int(cmds.polyEvaluate(transform, vertex=True)),
            "faces": int(cmds.polyEvaluate(transform, face=True)),
            "skinCluster": _skin_cluster(transform),
        })
    return {"meshCount": len(transforms), "returned": len(entries), "meshes": entries}


def _payload_mesh_or_selection(payload, label="网格"):
    value = payload.get("mesh")
    if value is not None:
        return _mesh_transform(value, label)
    selected = _selection_meshes()
    if len(selected) != 1:
        raise BridgeError(f"请只选择一个{label}，或明确提供 mesh。")
    return selected[0]


def _mesh_geometry(payload):
    transform = _payload_mesh_or_selection(payload, "身体网格")
    requested_frame = payload.get("frame")
    if requested_frame is not None:
        if not isinstance(requested_frame, (int, float)) or isinstance(requested_frame, bool) or not math.isfinite(float(requested_frame)):
            raise BridgeError("frame 必须是有限数字。")
        requested_frame = float(requested_frame)
    # 若指定了目标帧，强制刷新 Maya 依赖图（DG）以获取真实的蒙皮/变形后世界空间顶点，随后无损恢复原时间轴位置
    with _without_undo_and_restore_time(requested_frame):
        mesh_fn = _mesh_function(transform)
        points = mesh_fn.getPoints(om2.MSpace.kWorld)
        polygon_counts, polygon_connects = mesh_fn.getVertices()
        faces = []
        cursor = 0
        for count in polygon_counts:
            count = int(count)
            faces.append([int(value) for value in polygon_connects[cursor:cursor + count]])
            cursor += count
        bounds = _mesh_bounds(transform)
    result = {
        "transform": transform,
        "vertices": [[float(point.x), float(point.y), float(point.z)] for point in points],
        "faces": faces,
        "bounds": bounds,
        "skinCluster": _skin_cluster(transform),
    }
    if requested_frame is not None:
        result["frame"] = requested_frame
    return result


def _get_uvs(payload):
    transform = _payload_mesh_or_selection(payload, "UV 网格")
    mesh_fn = _mesh_function(transform)
    uv_set, uv_sets, _created = _resolve_uv_set(mesh_fn, payload.get("uv_set"))
    u_values, v_values = mesh_fn.getUVs(uv_set)
    if len(u_values) > MAX_UVS:
        raise BridgeError(f"UV 数量超过安全读取上限 {MAX_UVS}：{len(u_values)}")
    face_counts, uv_ids = mesh_fn.getAssignedUVs(uv_set)
    face_uvs = []
    cursor = 0
    for count in face_counts:
        count = int(count)
        face_uvs.append([int(value) for value in uv_ids[cursor:cursor + count]])
        cursor += count
    if cursor != len(uv_ids):
        raise BridgeError("Maya 返回的 UV 面角索引数量与面计数不一致。")
    return {
        "transform": transform,
        "uvSet": uv_set,
        "currentUVSet": mesh_fn.currentUVSetName(),
        "uvSets": uv_sets,
        "uvCount": len(u_values),
        "uvs": [[float(u_values[index]), float(v_values[index])] for index in range(len(u_values))],
        "faceCount": len(face_uvs),
        "faceUvs": face_uvs,
    }


def _set_uvs(payload):
    transform = _mesh_transform(payload.get("mesh"), "UV 网格")
    mesh_fn = _mesh_function(transform)
    create_if_missing = payload.get("create_if_missing", False)
    if not isinstance(create_if_missing, bool):
        raise BridgeError("create_if_missing 必须是布尔值。")
    requested_uv_set = payload.get("uv_set")
    if create_if_missing and requested_uv_set is None:
        raise BridgeError("create_if_missing=true 时必须明确提供 uv_set。")

    uvs = payload.get("uvs")
    if not isinstance(uvs, list) or not 1 <= len(uvs) <= MAX_UVS:
        raise BridgeError(f"uvs 必须包含 1 到 {MAX_UVS} 个 [u, v] 坐标。")
    parsed_uvs = [_uv_pair(value, f"uvs[{index}]") for index, value in enumerate(uvs)]

    face_uvs = payload.get("face_uvs")
    polygon_counts, _polygon_connects = mesh_fn.getVertices()
    if not isinstance(face_uvs, list) or len(face_uvs) != len(polygon_counts):
        raise BridgeError(f"face_uvs 必须与网格面数一致：需要 {len(polygon_counts)} 项。")
    assignment_counts = []
    assignment_ids = []
    assigned_face_count = 0
    for face_index, (values, polygon_count) in enumerate(zip(face_uvs, polygon_counts)):
        polygon_count = int(polygon_count)
        if not isinstance(values, list) or len(values) not in (0, polygon_count):
            raise BridgeError(f"face_uvs[{face_index}] 必须为空，或包含该面的 {polygon_count} 个 UV ID。")
        assignment_counts.append(len(values))
        if values:
            assigned_face_count += 1
        for uv_id in values:
            if not isinstance(uv_id, int) or isinstance(uv_id, bool) or not 0 <= uv_id < len(parsed_uvs):
                raise BridgeError(f"face_uvs[{face_index}] 包含无效 UV ID：{uv_id}")
            assignment_ids.append(uv_id)
    if not assignment_ids:
        raise BridgeError("face_uvs 没有任何 UV 面角分配。")

    uv_set, uv_sets, created = _resolve_uv_set(mesh_fn, requested_uv_set, create_if_missing)
    old_u = old_v = old_counts = old_ids = None
    if not created:
        old_u, old_v = mesh_fn.getUVs(uv_set)
        old_counts, old_ids = mesh_fn.getAssignedUVs(uv_set)
    try:
        mesh_fn.clearUVs(uv_set)
        mesh_fn.setUVs([value[0] for value in parsed_uvs], [value[1] for value in parsed_uvs], uv_set)
        mesh_fn.assignUVs(assignment_counts, assignment_ids, uv_set)
    except Exception as error:
        try:
            if created:
                cmds.polyUVSet(transform, delete=True, uvSet=uv_set)
            else:
                mesh_fn.clearUVs(uv_set)
                if old_u is not None and len(old_u):
                    mesh_fn.setUVs(old_u, old_v, uv_set)
                    mesh_fn.assignUVs(old_counts, old_ids, uv_set)
        except Exception:
            pass
        raise BridgeError(f"设置 UV 失败，已尝试恢复原 UV Set：{error}") from error
    return {
        "transform": transform,
        "uvSet": uv_set,
        "createdUVSet": created,
        "uvSets": uv_sets,
        "uvCount": len(parsed_uvs),
        "faceCount": len(face_uvs),
        "assignedFaceCount": assigned_face_count,
    }


def _export_uv_snapshot(payload):
    transform = _mesh_transform(payload.get("mesh"), "UV 快照网格")
    mesh_fn = _mesh_function(transform)
    uv_set, _uv_sets, _created = _resolve_uv_set(mesh_fn, payload.get("uv_set"))
    if not mesh_fn.numUVs(uv_set):
        raise BridgeError(f"UV Set {uv_set} 没有 UV，无法导出快照。")
    destination = _safe_export_destination(payload.get("filename"), ".png")
    if destination.exists():
        raise BridgeError(f"UV 快照已存在，Bridge 不会覆盖：{destination}")
    width = payload.get("width", 2048)
    height = payload.get("height", 2048)
    if not isinstance(width, int) or isinstance(width, bool) or not 64 <= width <= 8192:
        raise BridgeError("width 必须是 64 到 8192 的整数。")
    if not isinstance(height, int) or isinstance(height, bool) or not 64 <= height <= 8192:
        raise BridgeError("height 必须是 64 到 8192 的整数。")
    wire_color = _rgb_bytes(payload.get("wire_color", [255, 255, 255]), "wire_color")
    entire_uv_range = payload.get("entire_uv_range", False)
    if not isinstance(entire_uv_range, bool):
        raise BridgeError("entire_uv_range 必须是布尔值。")
    range_keys = ("u_min", "u_max", "v_min", "v_max")
    provided_range = [key in payload for key in range_keys]
    if any(provided_range) and not all(provided_range):
        raise BridgeError("自定义 UV 范围必须同时提供 u_min、u_max、v_min、v_max。")
    snapshot_options = {
        "name": str(destination),
        "fileFormat": "png",
        "overwrite": False,
        "antiAliased": True,
        "xResolution": width,
        "yResolution": height,
        "redColor": wire_color[0],
        "greenColor": wire_color[1],
        "blueColor": wire_color[2],
        "uvSetName": uv_set,
    }
    if all(provided_range):
        values = {}
        for key in range_keys:
            value = payload[key]
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
                raise BridgeError(f"{key} 必须是有限数字。")
            values[key] = float(value)
        if values["u_min"] >= values["u_max"] or values["v_min"] >= values["v_max"]:
            raise BridgeError("UV 快照范围要求 min 小于 max。")
        snapshot_options.update({
            "uMin": values["u_min"],
            "uMax": values["u_max"],
            "vMin": values["v_min"],
            "vMax": values["v_max"],
        })
    else:
        snapshot_options["entireUVRange"] = entire_uv_range
    previous_selection = cmds.ls(selection=True, long=True) or []
    cmds.select(transform, replace=True)
    try:
        cmds.uvSnapshot(**snapshot_options)
    except RuntimeError as error:
        raise BridgeError(f"UV 快照导出失败：{error}") from error
    finally:
        if previous_selection:
            cmds.select(previous_selection, replace=True)
        else:
            cmds.select(clear=True)
    if not destination.is_file():
        raise BridgeError("Maya 未生成预期的 UV 快照文件。")
    return {
        "exported": str(destination),
        "mesh": transform,
        "uvSet": uv_set,
        "width": width,
        "height": height,
        "entireUVRange": entire_uv_range if not all(provided_range) else False,
    }


def _skin_joints(payload):
    transform = _payload_mesh_or_selection(payload, "蒙皮身体网格")
    cluster = _skin_cluster(transform)
    if not cluster:
        raise BridgeError(f"{transform} 没有 skinCluster。")
    influences = cmds.skinCluster(cluster, query=True, influence=True) or []
    joints = []
    for influence in influences:
        if not cmds.objExists(influence) or cmds.nodeType(influence) != "joint":
            continue
        long_name = (cmds.ls(influence, long=True) or [influence])[0]
        parents = cmds.listRelatives(long_name, parent=True, fullPath=True) or []
        children = cmds.listRelatives(long_name, children=True, type="joint", fullPath=True) or []
        position = cmds.xform(long_name, query=True, worldSpace=True, translation=True)
        joints.append({
            "joint": long_name,
            "shortName": long_name.rsplit("|", 1)[-1],
            "parent": parents[0] if parents else None,
            "children": children,
            "position": [float(value) for value in position],
        })
    return {"mesh": transform, "skinCluster": cluster, "jointCount": len(joints), "joints": joints}


def _bind_pose_diagnostics(payload):
    transform = _payload_mesh_or_selection(payload, "绑定姿势诊断网格")
    cluster = _skin_cluster(transform)
    if not cluster:
        raise BridgeError(f"{transform} 没有 skinCluster。")
    tolerance = payload.get("matrix_tolerance", 1e-5)
    if not isinstance(tolerance, (int, float)) or isinstance(tolerance, bool) or not 1e-8 <= float(tolerance) <= 0.01:
        raise BridgeError("matrix_tolerance 必须是 1e-8 到 0.01 之间的数字。")
    tolerance = float(tolerance)

    influences = []
    for influence in cmds.skinCluster(cluster, query=True, influence=True) or []:
        if cmds.objExists(influence) and cmds.nodeType(influence) in ("joint", "transform"):
            influences.append(_long_node_name(influence))
    influences = sorted(set(influences))
    if not influences:
        raise BridgeError(f"{cluster} 没有可读取的影响对象。")

    required_members = sorted({member for influence in influences for member in _dag_ancestors(influence)})
    connected_poses = _skin_cluster_pose_connections(cluster)
    bind_matrix_status = _skin_bind_matrix_status(cluster, influences, tolerance)
    bind_matrix_mismatches = [
        entry for entry in bind_matrix_status
        if not entry.get("verified") or not entry.get("atBindMatrix", False)
    ]

    pose_entries = []
    member_to_poses = {}
    for pose in _bind_pose_nodes():
        members = _dag_pose_members(pose)
        member_set = set(members)
        for member in members:
            member_to_poses.setdefault(member, []).append(pose)
        try:
            at_pose_mismatches = cmds.dagPose(pose, query=True, atPose=True) or []
            at_pose_mismatches = sorted({_long_node_name(value) for value in at_pose_mismatches if cmds.objExists(value)})
            at_pose_error = None
        except RuntimeError as error:
            at_pose_mismatches = []
            at_pose_error = str(error)
        missing_influences = sorted(set(influences) - member_set)
        missing_required = sorted(set(required_members) - member_set)
        pose_entries.append({
            "pose": pose,
            "connectedToSkinCluster": pose in connected_poses,
            "memberCount": len(members),
            "influenceOverlapCount": len(set(influences) & member_set),
            "requiredOverlapCount": len(set(required_members) & member_set),
            "members": members,
            "missingInfluences": missing_influences,
            "missingRequiredMembers": missing_required,
            "atPoseMismatches": at_pose_mismatches,
            "atPoseQueryError": at_pose_error,
        })

    recommended_pose = None
    if len(connected_poses) == 1:
        recommended_pose = connected_poses[0]
    elif pose_entries:
        ranked = sorted(
            pose_entries,
            key=lambda entry: (entry["influenceOverlapCount"], entry["requiredOverlapCount"]),
            reverse=True,
        )
        if len(ranked) == 1 or (
            ranked[0]["influenceOverlapCount"], ranked[0]["requiredOverlapCount"]
        ) != (
            ranked[1]["influenceOverlapCount"], ranked[1]["requiredOverlapCount"]
        ):
            recommended_pose = ranked[0]["pose"]

    issues = []
    if not connected_poses:
        issues.append("skinCluster 没有连接 bindPose")
    elif len(connected_poses) > 1:
        issues.append("skinCluster 连接了多个 bindPose")
    if bind_matrix_mismatches:
        issues.append("一个或多个影响对象不在 skinCluster 的真实绑定矩阵")

    repair_plan = None
    bind_pose_link_status = []
    if recommended_pose:
        entry = next((item for item in pose_entries if item["pose"] == recommended_pose), None)
        blockers = []
        if entry is None:
            blockers.append("推荐的 bindPose 不存在")
        else:
            bind_pose_link_status = _joint_bind_pose_link_status(
                cluster,
                recommended_pose,
                influences,
                tolerance,
            )
            if entry["atPoseQueryError"]:
                blockers.append("无法验证现有 bindPose 成员是否处于已记录姿势")
            elif entry["atPoseMismatches"]:
                blockers.append("现有 bindPose 成员没有全部处于已记录姿势")
            if bind_matrix_mismatches:
                blockers.append("影响对象没有全部处于 skinCluster 的真实绑定矩阵")
            conflicting = {
                member: sorted(pose for pose in member_to_poses.get(member, []) if pose != recommended_pose)
                for member in entry["missingRequiredMembers"]
                if any(pose != recommended_pose for pose in member_to_poses.get(member, []))
            }
            if conflicting:
                blockers.append("缺失成员已经属于其他 bindPose")
            if connected_poses and connected_poses != [recommended_pose]:
                blockers.append("skinCluster 当前连接与推荐 bindPose 冲突")
            link_blockers = [
                f"{item['joint']}：{'；'.join(item['blockers'])}"
                for item in bind_pose_link_status
                if not item["connectedToTarget"] and item["blockers"]
            ]
            if link_blockers:
                blockers.append("joint.bindPose 连接检查失败：" + " | ".join(link_blockers))
            missing_links = sorted(
                item["joint"] for item in bind_pose_link_status
                if not item["connectedToTarget"]
            )
            target_world_matrices = {
                item["joint"]: item["targetWorldMatrix"]
                for item in bind_pose_link_status
                if not item["connectedToTarget"] and item["targetWorldMatrix"]
            }
            repair_plan = {
                "pose": recommended_pose,
                "repairMode": "connectJointBindPoseLinks",
                "expectedMissingMembers": missing_links,
                "targetWorldMatrices": target_world_matrices,
                "connectSkinCluster": not connected_poses,
                "conflictingMemberships": conflicting,
                "blockers": blockers,
                "repairable": bool(missing_links or not connected_poses) and not blockers,
            }
            if entry["missingRequiredMembers"]:
                issues.append(f"{recommended_pose} 缺少 {len(entry['missingRequiredMembers'])} 个影响对象或父级成员")
            if missing_links:
                issues.append(f"{recommended_pose} 缺少 {len(missing_links)} 个 joint.bindPose 到 worldMatrix 的连接")
    elif pose_entries:
        issues.append("多个 bindPose 候选得分相同，无法安全自动选择")
    else:
        issues.append("场景中没有 bindPose 节点")

    pose_graph = None
    if recommended_pose:
        recommended_entry = next(
            (item for item in pose_entries if item["pose"] == recommended_pose),
            None,
        )
        if recommended_entry is not None:
            pose_graph = _dag_pose_graph_details(
                recommended_pose,
                required_members,
                recommended_entry["missingRequiredMembers"],
            )

    return {
        "mesh": transform,
        "skinCluster": cluster,
        "matrixTolerance": tolerance,
        "influenceCount": len(influences),
        "influences": influences,
        "requiredMemberCount": len(required_members),
        "requiredMembers": required_members,
        "skinClusterBindPoses": connected_poses,
        "bindMatrixStatus": bind_matrix_status,
        "bindMatrixMismatches": bind_matrix_mismatches,
        "bindPoses": pose_entries,
        "recommendedPose": recommended_pose,
        "recommendedPoseGraph": pose_graph,
        "jointBindPoseLinkStatus": bind_pose_link_status,
        "issues": issues,
        "repairPlan": repair_plan,
    }


def _repair_bind_pose(payload):
    if payload.get("confirm_current_pose_is_bind_pose") is not True:
        raise BridgeError("confirm_current_pose_is_bind_pose 必须明确为 true。")
    pose_value = payload.get("pose")
    if not isinstance(pose_value, str) or not cmds.objExists(pose_value) or cmds.nodeType(pose_value) != "dagPose":
        raise BridgeError(f"pose 必须是现有 dagPose：{pose_value}")
    pose = _long_node_name(pose_value)
    expected = payload.get("expected_missing_members")
    if not isinstance(expected, list) or any(not isinstance(value, str) or not value for value in expected):
        raise BridgeError("expected_missing_members 必须是诊断结果返回的字符串数组。")
    expected_members = []
    for value in expected:
        if not cmds.objExists(value):
            raise BridgeError(f"预期缺失成员不存在：{value}")
        member = _existing_transform(value, "预期缺失成员")
        if member not in expected_members:
            expected_members.append(member)
    expected_members = sorted(expected_members)
    connect_skin_cluster = payload.get("connect_skin_cluster", False)
    if not isinstance(connect_skin_cluster, bool):
        raise BridgeError("connect_skin_cluster 必须是布尔值。")

    diagnostic_payload = {"mesh": payload.get("mesh")}
    if "matrix_tolerance" in payload:
        diagnostic_payload["matrix_tolerance"] = payload["matrix_tolerance"]
    before = _bind_pose_diagnostics(diagnostic_payload)
    plan = before.get("repairPlan")
    if not plan or plan.get("pose") != pose:
        raise BridgeError("诊断结果没有把该 pose 识别为唯一安全候选；拒绝修改。")
    current_missing = sorted(plan.get("expectedMissingMembers") or [])
    if expected_members != current_missing:
        raise BridgeError("场景状态已变化，expected_missing_members 与当前诊断不一致；请重新诊断。")
    if plan.get("blockers"):
        raise BridgeError("bindPose 修复被安全检查阻止：" + "；".join(plan["blockers"]))
    if bool(plan.get("connectSkinCluster")) != connect_skin_cluster:
        required = "true" if plan.get("connectSkinCluster") else "false"
        raise BridgeError(f"connect_skin_cluster 必须与诊断修复计划一致：{required}。")
    if not plan.get("repairable"):
        raise BridgeError("当前诊断没有可执行的 bindPose 修复。")

    tracked_nodes = before["requiredMembers"]
    matrices_before = {
        node: _matrix_values(cmds.getAttr(f"{node}.worldMatrix[0]"), f"{node}.worldMatrix[0]")
        for node in tracked_nodes
    }
    cluster = before["skinCluster"]
    previous_selection = cmds.ls(selection=True, long=True) or []
    cmds.undoInfo(openChunk=True, chunkName="MayaCodexBridgeRepairBindPose")
    attempted_change = False
    operation_error = None
    try:
        if expected_members:
            attempted_change = True
            targets = plan.get("targetWorldMatrices") or {}
            for member in expected_members:
                target = targets.get(member)
                if not target:
                    raise BridgeError(f"诊断结果没有提供 {member} 的目标 worldMatrix。")
                cmds.connectAttr(f"{member}.bindPose", target, force=False)
        if connect_skin_cluster:
            attempted_change = True
            cmds.connectAttr(f"{pose}.message", f"{cluster}.bindPose", force=False)
    except Exception as error:
        operation_error = error
    finally:
        try:
            if previous_selection:
                cmds.select(previous_selection, replace=True)
            else:
                cmds.select(clear=True)
        except Exception as error:
            if operation_error is None:
                operation_error = error
        finally:
            cmds.undoInfo(closeChunk=True)
    if operation_error is not None:
        if attempted_change:
            cmds.undo()
        raise BridgeError(f"bindPose 修复失败，已尝试撤销：{operation_error}") from operation_error

    try:
        matrices_after = {
            node: _matrix_values(cmds.getAttr(f"{node}.worldMatrix[0]"), f"{node}.worldMatrix[0]")
            for node in tracked_nodes
        }
        moved = [node for node in tracked_nodes if _matrix_delta(matrices_before[node], matrices_after[node]) > before["matrixTolerance"]]
        after = _bind_pose_diagnostics(diagnostic_payload)
        after_plan = after.get("repairPlan") or {}
        remaining = sorted(after_plan.get("expectedMissingMembers") or [])
    except Exception as error:
        cmds.undo()
        raise BridgeError(f"bindPose 修复后的验证失败，已撤销：{error}") from error
    if moved or remaining or after["bindMatrixMismatches"] or pose not in after["skinClusterBindPoses"]:
        cmds.undo()
        details = []
        if moved:
            details.append(f"检测到 {len(moved)} 个 DAG 节点矩阵变化")
        if remaining:
            details.append(f"仍缺少 {len(remaining)} 个 joint.bindPose 连接")
        if after["bindMatrixMismatches"]:
            details.append("仍有影响对象不在真实绑定矩阵")
        if pose not in after["skinClusterBindPoses"]:
            details.append("skinCluster 仍未连接目标 bindPose")
        raise BridgeError("bindPose 修复验证失败，已撤销：" + "；".join(details))

    return {
        "mesh": before["mesh"],
        "skinCluster": cluster,
        "pose": pose,
        "addedMembers": [],
        "connectedJointBindPoseLinks": expected_members,
        "connectedSkinCluster": connect_skin_cluster,
        "jointMatricesChanged": False,
        "weightsChanged": False,
        "remainingMissingMembers": remaining,
        "verified": True,
    }


def _create_mesh(payload):
    name = _safe_name(payload.get("name"), "新网格名称")
    vertices = payload.get("vertices")
    faces = payload.get("faces")
    if not isinstance(vertices, list) or not 3 <= len(vertices) <= MAX_VERTICES:
        raise BridgeError(f"vertices 必须包含 3 到 {MAX_VERTICES} 个顶点。")
    if not isinstance(faces, list) or not 1 <= len(faces) <= MAX_FACES:
        raise BridgeError(f"faces 必须包含 1 到 {MAX_FACES} 个面。")
    points = om2.MPointArray()
    for index, vertex in enumerate(vertices):
        try:
            x, y, z = _number_vector(vertex, f"vertices[{index}]")
        except BridgeError as error:
            raise BridgeError(str(error)) from error
        points.append(om2.MPoint(x, y, z))
    counts = om2.MIntArray()
    connects = om2.MIntArray()
    for face_index, face in enumerate(faces):
        if not isinstance(face, list) or len(face) < 3:
            raise BridgeError(f"faces[{face_index}] 至少需要 3 个顶点索引。")
        counts.append(len(face))
        for vertex_index in face:
            if not isinstance(vertex_index, int) or isinstance(vertex_index, bool) or not 0 <= vertex_index < len(vertices):
                raise BridgeError(f"faces[{face_index}] 包含无效顶点索引：{vertex_index}")
            connects.append(vertex_index)
    mesh_fn = om2.MFnMesh()
    shape_object = mesh_fn.create(points, counts, connects)
    created_name = om2.MFnDependencyNode(shape_object).name()
    if cmds.nodeType(created_name) == "transform":
        transform = created_name
    else:
        transforms = cmds.listRelatives(created_name, parent=True, fullPath=True) or []
        if not transforms:
            raise BridgeError("Maya 创建网格后未返回 transform。")
        transform = transforms[0]
    transform = cmds.rename(transform, name)
    transform = (cmds.ls(transform, long=True) or [transform])[0]
    cmds.polySoftEdge(transform, angle=180, constructionHistory=False)
    parent = payload.get("parent")
    if parent is not None:
        parent = _existing_transform(parent, "父对象")
        transform = cmds.parent(transform, parent, absolute=True)[0]
        transform = (cmds.ls(transform, long=True) or [transform])[0]
    return {"created": transform, "vertices": len(vertices), "faces": len(faces)}


def _create_group(payload):
    name = _safe_name(payload.get("name"), "组名称")
    group = cmds.group(empty=True, name=name)
    return {"created": (cmds.ls(group, long=True) or [group])[0]}


def _delete_failed_tuxedo_draft(payload):
    if payload.get("confirm") is not True:
        raise BridgeError("删除失败草稿需要 confirm=true。")
    expected_faces = [988, 224, 208, 224, 208, 80, 48, 48, 32, 32, 6, 6, 6, 6, 6, 6]
    verified = []
    for index, face_count in enumerate(expected_faces, start=1):
        short_name = f"polySurface{index}"
        matches = cmds.ls(short_name, long=True) or []
        if len(matches) != 1 or matches[0] != f"|{short_name}":
            raise BridgeError(f"失败草稿指纹不匹配：找不到唯一根对象 |{short_name}。不会删除任何内容。")
        transform = _mesh_transform(matches[0], "失败草稿对象")
        actual_faces = int(cmds.polyEvaluate(transform, face=True))
        if actual_faces != face_count or _skin_cluster(transform):
            raise BridgeError(f"失败草稿指纹不匹配：{transform} 面数或蒙皮状态不符。不会删除任何内容。")
        verified.append(transform)
    cmds.delete(verified)
    return {"deleted": verified, "count": len(verified)}


def _create_cube(name, group, center, scale, rotation=None):
    object_name = cmds.polyCube(width=1, height=1, depth=1, constructionHistory=False, name=name)[0]
    cmds.setAttr(f"{object_name}.translate", *center, type="double3")
    cmds.setAttr(f"{object_name}.scale", *scale, type="double3")
    if rotation:
        cmds.setAttr(f"{object_name}.rotate", *rotation, type="double3")
    cmds.parent(object_name, group, absolute=True)
    return (cmds.ls(object_name, long=True) or [object_name])[0]


def _create_tuxedo_blockout(payload):
    character_value = payload.get("character")
    if character_value is None:
        selected = _selection_meshes()
        if len(selected) != 1:
            raise BridgeError("请选中且只选中一个角色 polygon mesh，或明确提供 character。")
        character = selected[0]
    else:
        character = _mesh_transform(character_value, "角色")
    group_name = _safe_name(payload.get("name", "tuxedo_blockout"), "燕尾服组名称")
    front_axis = payload.get("front_axis", "+Z")
    if front_axis not in ("+Z", "-Z"):
        raise BridgeError("front_axis 只能是 +Z 或 -Z。")
    front_sign = 1.0 if front_axis == "+Z" else -1.0
    bounds = _mesh_bounds(character)
    x_size, y_size, z_size = bounds["size"]
    x_center, y_center, z_center = bounds["center"]
    minimum_y, maximum_y = bounds["min"][1], bounds["max"][1]
    group = cmds.group(empty=True, name=group_name)
    group = (cmds.ls(group, long=True) or [group])[0]

    # This is intentionally a blockout: all parts remain separate and editable
    # before modelling them to the selected character's topology.
    jacket_center_y = minimum_y + y_size * 0.58
    jacket_height = y_size * 0.46
    shell_depth = z_size * 0.72
    front_z = z_center + front_sign * z_size * 0.39
    back_z = z_center - front_sign * z_size * 0.39
    pieces = []
    pieces.append(_create_cube("tuxedo_jacket", group, [x_center, jacket_center_y, z_center], [x_size * 1.10, jacket_height, shell_depth]))
    pieces.append(_create_cube("tuxedo_vest", group, [x_center, jacket_center_y, front_z], [x_size * 0.70, jacket_height * 0.78, z_size * 0.05]))
    pieces.append(_create_cube("tuxedo_shirt_front", group, [x_center, jacket_center_y + jacket_height * 0.02, front_z + front_sign * z_size * 0.055], [x_size * 0.43, jacket_height * 0.70, z_size * 0.035]))
    lapel_rotation = [0.0, 0.0, -18.0]
    pieces.append(_create_cube("tuxedo_lapel_L", group, [x_center - x_size * 0.20, jacket_center_y + jacket_height * 0.20, front_z + front_sign * z_size * 0.09], [x_size * 0.17, jacket_height * 0.55, z_size * 0.04], lapel_rotation))
    pieces.append(_create_cube("tuxedo_lapel_R", group, [x_center + x_size * 0.20, jacket_center_y + jacket_height * 0.20, front_z + front_sign * z_size * 0.09], [x_size * 0.17, jacket_height * 0.55, z_size * 0.04], [0.0, 0.0, 18.0]))
    tail_y = minimum_y + y_size * 0.27
    pieces.append(_create_cube("tuxedo_tail_L", group, [x_center - x_size * 0.23, tail_y, back_z], [x_size * 0.27, y_size * 0.40, z_size * 0.13]))
    pieces.append(_create_cube("tuxedo_tail_R", group, [x_center + x_size * 0.23, tail_y, back_z], [x_size * 0.27, y_size * 0.40, z_size * 0.13]))
    bow_center_y = minimum_y + y_size * 0.78
    for suffix, direction in (("L", -1.0), ("R", 1.0)):
        bow = cmds.polySphere(radius=1, subdivisionsAxis=12, subdivisionsHeight=8, constructionHistory=False, name=f"tuxedo_bow_{suffix}")[0]
        cmds.setAttr(f"{bow}.translate", x_center + direction * x_size * 0.11, bow_center_y, front_z + front_sign * z_size * 0.12, type="double3")
        cmds.setAttr(f"{bow}.scale", x_size * 0.16, y_size * 0.06, z_size * 0.08, type="double3")
        cmds.parent(bow, group, absolute=True)
        pieces.append((cmds.ls(bow, long=True) or [bow])[0])
    knot = cmds.polySphere(radius=1, subdivisionsAxis=12, subdivisionsHeight=8, constructionHistory=False, name="tuxedo_bow_knot")[0]
    cmds.setAttr(f"{knot}.translate", x_center, bow_center_y, front_z + front_sign * z_size * 0.13, type="double3")
    cmds.setAttr(f"{knot}.scale", x_size * 0.055, y_size * 0.07, z_size * 0.075, type="double3")
    cmds.parent(knot, group, absolute=True)
    pieces.append((cmds.ls(knot, long=True) or [knot])[0])
    return {"character": character, "group": group, "parts": pieces, "note": "已创建可编辑的初始燕尾服块面。请先检查角色朝向、比例和穿插，再用 maya_create_mesh 制作贴合拓扑。"}


def _assign_material(payload):
    material = _safe_name(payload.get("material"), "材质名称")
    objects = payload.get("objects")
    if not isinstance(objects, list) or not objects:
        raise BridgeError("objects 必须包含至少一个网格。")
    meshes = [_mesh_transform(value, "材质对象") for value in objects]
    color = _number_vector(payload.get("color"), "color", 0.0, 1.0)
    if cmds.objExists(material):
        if cmds.nodeType(material) != "lambert":
            raise BridgeError(f"同名节点 {material} 已存在，且不是 Lambert 材质。")
    else:
        material = cmds.shadingNode("lambert", asShader=True, name=material)
    cmds.setAttr(f"{material}.color", *color, type="double3")
    shading_group = f"{material}SG"
    if not cmds.objExists(shading_group):
        shading_group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=shading_group)
        cmds.connectAttr(f"{material}.outColor", f"{shading_group}.surfaceShader", force=True)
    cmds.sets(meshes, edit=True, forceElement=shading_group)
    return {"material": material, "shadingGroup": shading_group, "objects": meshes, "color": color}


def _incoming_connection(destination):
    connections = cmds.listConnections(destination, source=True, destination=False, plugs=True) or []
    return connections[0] if connections else None


def _require_available_connection(source, destination):
    existing = _incoming_connection(destination)
    if existing and existing != source:
        raise BridgeError(f"属性 {destination} 已由其他节点连接：{existing}")


def _connect_if_needed(source, destination):
    if _incoming_connection(destination) != source:
        cmds.connectAttr(source, destination, force=False)


def _assign_file_texture(payload):
    objects = payload.get("objects")
    if not isinstance(objects, list) or not objects:
        raise BridgeError("objects 必须包含至少一个网格。")
    meshes = [_mesh_transform(value, "贴图对象") for value in objects]
    material = _safe_name(payload.get("material"), "材质名称")
    file_node = _safe_name(payload.get("file_node", f"{material}_file"), "文件贴图节点名称")
    place_node = _safe_name(f"{file_node}_place2d", "2D 放置节点名称")
    texture_path = _safe_texture_file(payload.get("texture_path"))
    color_space = payload.get("color_space")
    if color_space is not None and (not isinstance(color_space, str) or not color_space.strip() or len(color_space) > 128):
        raise BridgeError("color_space 必须是 1 到 128 个字符的 Maya 色彩空间名称。")
    if color_space is not None:
        color_space = color_space.strip()
        available_color_spaces = cmds.colorManagementPrefs(query=True, inputSpaceNames=True) or []
        if color_space not in available_color_spaces:
            raise BridgeError(f"Maya 当前 OCIO 配置中没有输入色彩空间 {color_space!r}。可用值：{available_color_spaces}")

    material_exists = cmds.objExists(material)
    if material_exists and cmds.nodeType(material) != "lambert":
        raise BridgeError(f"同名节点 {material} 已存在，且不是 Lambert 材质。")
    file_exists = cmds.objExists(file_node)
    if file_exists:
        if cmds.nodeType(file_node) != "file":
            raise BridgeError(f"同名节点 {file_node} 已存在，且不是 file 贴图节点。")
        existing_path = cmds.getAttr(f"{file_node}.fileTextureName") or ""
        if existing_path and Path(existing_path).expanduser().resolve() != texture_path:
            raise BridgeError(f"文件节点 {file_node} 已指向其他贴图，Bridge 不会覆盖：{existing_path}")
    place_exists = cmds.objExists(place_node)
    if place_exists and cmds.nodeType(place_node) != "place2dTexture":
        raise BridgeError(f"同名节点 {place_node} 已存在，且不是 place2dTexture。")

    shading_group = f"{material}SG"
    if cmds.objExists(shading_group) and cmds.nodeType(shading_group) != "shadingEngine":
        raise BridgeError(f"同名节点 {shading_group} 已存在，且不是 shadingEngine。")
    if material_exists:
        _require_available_connection(f"{file_node}.outColor", f"{material}.color")
    if cmds.objExists(shading_group):
        _require_available_connection(f"{material}.outColor", f"{shading_group}.surfaceShader")
    if file_exists:
        for source_attr, destination_attr in PLACE2D_CONNECTIONS:
            _require_available_connection(f"{place_node}.{source_attr}", f"{file_node}.{destination_attr}")

    created = []
    if not material_exists:
        material = cmds.shadingNode("lambert", asShader=True, name=material)
        created.append(material)
    if not cmds.objExists(shading_group):
        shading_group = cmds.sets(renderable=True, noSurfaceShader=True, empty=True, name=shading_group)
        created.append(shading_group)
    if not file_exists:
        file_node = cmds.shadingNode("file", asTexture=True, isColorManaged=True, name=file_node)
        created.append(file_node)
    if not place_exists:
        place_node = cmds.shadingNode("place2dTexture", asUtility=True, name=place_node)
        created.append(place_node)

    _require_available_connection(f"{material}.outColor", f"{shading_group}.surfaceShader")
    _require_available_connection(f"{file_node}.outColor", f"{material}.color")
    for source_attr, destination_attr in PLACE2D_CONNECTIONS:
        _require_available_connection(f"{place_node}.{source_attr}", f"{file_node}.{destination_attr}")

    cmds.setAttr(f"{file_node}.fileTextureName", str(texture_path), type="string")
    if color_space is not None:
        try:
            cmds.setAttr(f"{file_node}.colorSpace", color_space, type="string")
        except RuntimeError as error:
            raise BridgeError(f"无法把色彩空间设置为 {color_space!r}；请使用当前 Maya OCIO 配置中存在的名称。原始错误：{error}") from error
    _connect_if_needed(f"{material}.outColor", f"{shading_group}.surfaceShader")
    _connect_if_needed(f"{file_node}.outColor", f"{material}.color")
    for source_attr, destination_attr in PLACE2D_CONNECTIONS:
        _connect_if_needed(f"{place_node}.{source_attr}", f"{file_node}.{destination_attr}")
    cmds.sets(meshes, edit=True, forceElement=shading_group)
    return {
        "material": material,
        "shadingGroup": shading_group,
        "fileNode": file_node,
        "place2dTexture": place_node,
        "texturePath": str(texture_path),
        "colorSpace": cmds.getAttr(f"{file_node}.colorSpace"),
        "objects": meshes,
        "createdNodes": created,
    }


def _set_transform(payload):
    transform = _existing_transform(payload.get("object"), "对象")
    changed = {}
    for key, attribute in (("translate", "translate"), ("rotate", "rotate"), ("scale", "scale")):
        if key in payload:
            value = _number_vector(payload[key], key)
            if key == "scale" and any(item <= 0.0 for item in value):
                raise BridgeError("scale 的每一项都必须大于 0。")
            cmds.setAttr(f"{transform}.{attribute}", *value, type="double3")
            changed[key] = value
    if not changed:
        raise BridgeError("请至少提供 translate、rotate 或 scale 中的一项。")
    return {"object": transform, "changed": changed}


def _parent(payload):
    children = payload.get("children")
    if not isinstance(children, list) or not children:
        raise BridgeError("children 必须包含至少一个 transform。")
    parent = _existing_transform(payload.get("parent"), "父对象")
    resolved = [_existing_transform(child, "子对象") for child in children]
    parented = cmds.parent(resolved, parent, absolute=True)
    return {"parent": parent, "children": cmds.ls(parented, long=True) or parented}


def _bind_skin(payload):
    meshes = payload.get("meshes")
    joints = payload.get("joints")
    if not isinstance(meshes, list) or not meshes or not isinstance(joints, list) or not joints:
        raise BridgeError("meshes 与 joints 都必须至少包含一项。")
    resolved_meshes = [_mesh_transform(mesh, "服装网格") for mesh in meshes]
    resolved_joints = [_existing_transform(joint, "骨骼") for joint in joints]
    if any(cmds.nodeType(joint) != "joint" for joint in resolved_joints):
        raise BridgeError("joints 中每一项都必须是 Maya joint。")
    maximum = payload.get("max_influences", 4)
    if not isinstance(maximum, int) or isinstance(maximum, bool) or not 1 <= maximum <= 8:
        raise BridgeError("max_influences 必须是 1 到 8 的整数。")
    created = []
    for mesh in resolved_meshes:
        if _skin_cluster(mesh):
            raise BridgeError(f"{mesh} 已有 skinCluster；桥不会覆盖现有蒙皮。")
        short_name = mesh.rsplit("|", 1)[-1]
        cluster = cmds.skinCluster(resolved_joints, mesh, toSelectedBones=True, bindMethod=0, skinMethod=0, normalizeWeights=1, maximumInfluences=maximum, obeyMaxInfluences=True, name=f"{short_name}_skinCluster")[0]
        created.append({"mesh": mesh, "skinCluster": cluster})
    return {"created": created, "joints": resolved_joints}


def _copy_skin_weights(payload):
    source = _mesh_transform(payload.get("source_mesh"), "源角色网格")
    source_cluster = _skin_cluster(source)
    if not source_cluster:
        raise BridgeError(f"源角色网格 {source} 没有 skinCluster。")
    targets = payload.get("target_meshes")
    if not isinstance(targets, list) or not targets:
        raise BridgeError("target_meshes 必须包含至少一个已蒙皮服装网格。")
    copied = []
    for target_value in targets:
        target = _mesh_transform(target_value, "目标服装网格")
        target_cluster = _skin_cluster(target)
        if not target_cluster:
            raise BridgeError(f"目标服装网格 {target} 没有 skinCluster；请先调用 maya_bind_skin。")
        cmds.copySkinWeights(sourceSkin=source_cluster, destinationSkin=target_cluster, noMirror=True, surfaceAssociation="closestPoint", influenceAssociation=["oneToOne", "closestJoint"], normalize=True)
        copied.append({"mesh": target, "skinCluster": target_cluster})
    return {"source": source, "sourceSkinCluster": source_cluster, "copied": copied}


def _export_fbx(payload):
    """导出受控 FBX（兼容静态模型与烘焙动画片段，并自动拦截混入的预览相机/灯光/辅助物）。"""
    filename = payload.get("filename")
    requested = payload.get("objects")
    if requested is None:
        objects = [_existing_transform(value, "导出对象") for value in (cmds.ls(selection=True, long=True) or [])]
    elif isinstance(requested, list) and requested:
        objects = [_existing_transform(value, "导出对象") for value in requested]
    else:
        raise BridgeError("objects 为空；请提供至少一个 transform，或先在 Maya 中选中对象。")

    include_animation = payload.get("include_animation", False)
    bake_animation = payload.get("bake_animation", False)
    input_connections = payload.get("input_connections", False)
    reject_preview_nodes = payload.get("reject_preview_nodes", True)
    allow_preview_names = payload.get("allow_preview_names", False)
    for flag_name, flag_val in (
        ("include_animation", include_animation),
        ("bake_animation", bake_animation),
        ("input_connections", input_connections),
        ("reject_preview_nodes", reject_preview_nodes),
        ("allow_preview_names", allow_preview_names),
    ):
        if not isinstance(flag_val, bool):
            raise BridgeError(f"{flag_name} 必须是布尔值。")

    bake_step = payload.get("bake_step", 1)
    if not isinstance(bake_step, int) or isinstance(bake_step, bool) or not 1 <= bake_step <= 60:
        raise BridgeError("bake_step 必须是 1 到 60 的整数。")

    frame_start = payload.get("frame_start")
    frame_end = payload.get("frame_end")
    if bake_animation:
        include_animation = True
    if include_animation:
        if frame_start is None and hasattr(cmds, "playbackOptions"):
            frame_start = float(cmds.playbackOptions(query=True, minTime=True))
        if frame_end is None and hasattr(cmds, "playbackOptions"):
            frame_end = float(cmds.playbackOptions(query=True, maxTime=True))
        if frame_start is not None:
            frame_start = _finite_number(frame_start, "frame_start")
        if frame_end is not None:
            frame_end = _finite_number(frame_end, "frame_end")
        if frame_start is not None and frame_end is not None and frame_start > frame_end:
            raise BridgeError("frame_start 不能大于 frame_end。")

    if reject_preview_nodes:
        forbidden = _scan_forbidden_export_nodes(objects, allow_preview_names=allow_preview_names)
        if forbidden:
            raise BridgeError(
                "导出对象层级中检测到预览相机、灯光或预览占位节点，已按交付隔离规范拒绝导出："
                + "；".join(forbidden)
            )

    destination = _safe_export_destination(filename, ".fbx")
    if destination.exists():
        raise BridgeError(f"导出文件已存在，Bridge 不会覆盖：{destination}")
    try:
        cmds.loadPlugin("fbxmaya", quiet=True)
    except RuntimeError as error:
        raise BridgeError("无法加载 Maya FBX 插件 fbxmaya。请在 Plug-in Manager 中启用 FBX。") from error

    previous_selection = cmds.ls(selection=True, long=True) or []
    cmds.select(objects, replace=True)
    escaped = str(destination).replace("\\", "\\\\").replace('"', '\\"')
    try:
        # 仅当启用动画参数或环境支持 FBX 选项命令时写入安全导出配置，避免把相机/灯光与控制器输入连接带入游戏交付包
        if include_animation or "input_connections" in payload:
            fbx_setup_cmds = [
                "FBXExportCameras -v false;",
                "FBXExportLights -v false;",
                "FBXExportSkins -v true;",
                "FBXExportShapes -v true;",
                f"FBXExportInputConnections -v {'true' if input_connections else 'false'};",
            ]
            if include_animation:
                fbx_setup_cmds.append("FBXExportAnimationOnly -v false;")
                if bake_animation and frame_start is not None and frame_end is not None:
                    fbx_setup_cmds.extend([
                        "FBXExportBakeComplexAnimation -v true;",
                        f"FBXExportBakeComplexStart -v {int(round(frame_start))};",
                        f"FBXExportBakeComplexEnd -v {int(round(frame_end))};",
                        f"FBXExportBakeComplexStep -v {bake_step};",
                    ])
                else:
                    fbx_setup_cmds.append("FBXExportBakeComplexAnimation -v false;")
            for fbx_cmd in fbx_setup_cmds:
                try:
                    mel.eval(fbx_cmd)
                except RuntimeError:
                    pass
        mel.eval(f'FBXExport -f "{escaped}" -s;')
    except RuntimeError as error:
        raise BridgeError(f"FBX 导出失败：{error}") from error
    finally:
        if previous_selection:
            cmds.select(previous_selection, replace=True)
        else:
            cmds.select(clear=True)
    result = {
        "exported": str(destination),
        "objects": objects,
        "includeAnimation": include_animation,
        "bakeAnimation": bake_animation,
        "inputConnections": input_connections,
    }
    if include_animation and frame_start is not None and frame_end is not None:
        result["frameRange"] = [frame_start, frame_end]
    return result


# ==============================================================================
# 角色动画制作、空间轨迹诊断、双速 Playblast 审片与独立复导核验模块 (v0.3.0)
# ==============================================================================

TIME_UNIT_TO_FPS = {
    "game": 15.0,
    "film": 24.0,
    "pal": 25.0,
    "ntsc": 30.0,
    "show": 48.0,
    "palf": 50.0,
    "ntscf": 60.0,
    "sec": 1.0,
    "millisec": 1000.0,
}
FPS_TO_TIME_UNIT = {
    15: "game",
    24: "film",
    25: "pal",
    30: "ntsc",
    48: "show",
    50: "palf",
    60: "ntscf",
}
ROTATE_ORDER_NAMES = ("xyz", "yzx", "zxy", "xzy", "yxz", "zyx")
VALID_TANGENT_TYPES = {"auto", "spline", "clamped", "linear", "flat", "step", "stepnext", "plateau", "fixed"}
VALID_INFINITY_TYPES = {"constant", "linear", "cycle", "cycleRelative", "oscillate"}
FORBIDDEN_LIGHT_SHAPE_TYPES = {
    "light",
    "ambientlight",
    "directionallight",
    "pointlight",
    "spotlight",
    "arealight",
    "volumelight",
    "aiarealight",
    "aiskydomelight",
    "aimishlight",
    "aiphotometriclight",
}
PREVIEW_NAME_PATTERNS = re.compile(
    r"(?:^|[|_:])(?:__maya_bridge_review_cam__|preview(?:_|$)|ref_board|reference_board|blackboard_preview|pupil_placeholder|title_card|review_cam)",
    re.IGNORECASE,
)


def _finite_number(value, label, minimum=None, maximum=None):
    """校验并返回有限浮点数。"""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
        raise BridgeError(f"{label} 必须是有限数字。")
    result = float(value)
    if minimum is not None and result < minimum:
        raise BridgeError(f"{label} 不能小于 {minimum}。")
    if maximum is not None and result > maximum:
        raise BridgeError(f"{label} 不能大于 {maximum}。")
    return result


def _safe_subdir_destination(subdir, filename, suffix):
    """在配置的 export_root 指定安全子目录下构造不覆盖的目标路径。"""
    if not isinstance(filename, str) or not filename or Path(filename).name != filename:
        raise BridgeError("filename 只能是简单文件名，不能包含路径分隔符。")
    if not filename.lower().endswith(suffix.lower()):
        filename = f"{filename}{suffix}"
    if not re.fullmatch(rf"[A-Za-z0-9_.-]+{re.escape(suffix)}", filename, flags=re.IGNORECASE):
        raise BridgeError(f"filename 只能包含字母、数字、下划线、连字符和点，并以 {suffix} 结束。")
    config = _load_config()
    export_root = Path(config["export_root"]).resolve()
    target_dir = (export_root / subdir).resolve()
    if os.path.commonpath([str(export_root), str(target_dir)]) != str(export_root):
        raise BridgeError("子目录超出安全导出目录。")
    target_dir.mkdir(parents=True, exist_ok=True)
    destination = (target_dir / filename).resolve()
    if os.path.commonpath([str(target_dir), str(destination)]) != str(target_dir):
        raise BridgeError("导出文件路径超出安全导出目录。")
    return destination


def _parse_time_unit_fps(unit):
    """将 Maya 时间单位字符串解析为浮点 FPS。"""
    if not isinstance(unit, str):
        return 24.0
    lowered = unit.strip().lower()
    if lowered in TIME_UNIT_TO_FPS:
        return TIME_UNIT_TO_FPS[lowered]
    matched = re.fullmatch(r"(\d+(?:\.\d+)?)fps", lowered)
    if matched:
        return float(matched.group(1))
    return 24.0


def _fps_to_maya_unit(fps_value):
    """将目标 FPS 转换为 Maya currentUnit 支持的时间单位标识。"""
    fps_num = _finite_number(fps_value, "fps", minimum=1.0, maximum=1000.0)
    rounded = int(round(fps_num))
    if abs(fps_num - rounded) > 1e-4:
        raise BridgeError("Maya 仅支持整数帧率单位（如 24、25、30、60、120）。")
    if rounded in FPS_TO_TIME_UNIT:
        return FPS_TO_TIME_UNIT[rounded]
    return f"{rounded}fps"


@contextmanager
def _without_undo_and_restore_time(target_frame=None):
    """只读评估辅助上下文：临时关闭 Undo 栈记录，强制刷新指定帧的依赖图（DG），退出时恢复原时间帧。"""
    has_undo = hasattr(cmds, "undoInfo")
    has_time = hasattr(cmds, "currentTime")
    prev_undo_state = None
    original_time = None
    if has_undo:
        try:
            prev_undo_state = bool(cmds.undoInfo(query=True, stateWithoutFlush=True))
            cmds.undoInfo(stateWithoutFlush=False)
        except Exception:
            prev_undo_state = None
    try:
        if target_frame is not None and has_time:
            original_time = float(cmds.currentTime(query=True))
            cmds.currentTime(float(target_frame), edit=True, update=True)
        yield
    finally:
        if original_time is not None and has_time:
            try:
                cmds.currentTime(original_time, edit=True, update=True)
            except Exception:
                pass
        if prev_undo_state is not None and has_undo:
            try:
                cmds.undoInfo(stateWithoutFlush=prev_undo_state)
            except Exception:
                pass


@contextmanager
def _atomic_undo_chunk(chunk_name):
    """写入型工具原子级 Undo Chunk：支持用户在 Maya 中按一次 Cmd+Z 回退整批操作，异常时自动回滚已发生的变更。"""
    state = {"mutated": False}
    has_undo = hasattr(cmds, "undoInfo")
    if has_undo:
        cmds.undoInfo(openChunk=True, chunkName=chunk_name)
    failed = False
    try:
        yield state
    except Exception:
        failed = True
        raise
    finally:
        if has_undo:
            try:
                cmds.undoInfo(closeChunk=True)
            except Exception:
                pass
            if failed and state["mutated"] and hasattr(cmds, "undo"):
                try:
                    cmds.undo()
                except Exception:
                    pass


def _scan_forbidden_export_nodes(objects, allow_preview_names=False):
    """扫描待导出对象及其全部子层级，拦截混入的相机、灯光和预览占位物。"""
    issues = []
    visited = set()
    candidates = list(objects)
    if hasattr(cmds, "listRelatives"):
        for obj in objects:
            descendants = cmds.listRelatives(obj, allDescendents=True, fullPath=True) or []
            candidates.extend(descendants)
    for node in candidates:
        if node in visited or not cmds.objExists(node):
            continue
        visited.add(node)
        ntype = str(cmds.nodeType(node) or "")
        lowered_type = ntype.lower()
        if lowered_type == "camera":
            issues.append(f"{node} (camera)")
            continue
        if lowered_type in FORBIDDEN_LIGHT_SHAPE_TYPES or (lowered_type.endswith("light") and lowered_type not in ("lightlinker", "lightlist")):
            issues.append(f"{node} ({ntype})")
            continue
        if not allow_preview_names and PREVIEW_NAME_PATTERNS.search(node):
            issues.append(f"{node} (预览辅助命名)")
    return issues


def _transform_point_by_row_matrix(point3, mat16):
    """按 Maya 行主序 4x4 矩阵（v' = v * M）将局部三维点变换到目标空间。"""
    px, py, pz = float(point3[0]), float(point3[1]), float(point3[2])
    return [
        px * mat16[0] + py * mat16[4] + pz * mat16[8] + mat16[12],
        px * mat16[1] + py * mat16[5] + pz * mat16[9] + mat16[13],
        px * mat16[2] + py * mat16[6] + pz * mat16[10] + mat16[14],
    ]


def _matrix_to_translation_and_quaternion(mat16):
    """从 Maya 行主序 4x4 变换矩阵提取平移向量与去除缩放后的单位四元数 [qx, qy, qz, qw]。"""
    translation = [float(mat16[12]), float(mat16[13]), float(mat16[14])]
    r0 = [float(mat16[0]), float(mat16[1]), float(mat16[2])]
    r1 = [float(mat16[4]), float(mat16[5]), float(mat16[6])]
    r2 = [float(mat16[8]), float(mat16[9]), float(mat16[10])]

    def _norm(vec):
        return math.sqrt(vec[0] * vec[0] + vec[1] * vec[1] + vec[2] * vec[2])

    s0, s1, s2 = _norm(r0), _norm(r1), _norm(r2)
    if s0 < 1e-10 or s1 < 1e-10 or s2 < 1e-10:
        return translation, [0.0, 0.0, 0.0, 1.0]
    x_axis = [r0[0] / s0, r0[1] / s0, r0[2] / s0]
    y_axis = [r1[0] / s1, r1[1] / s1, r1[2] / s1]
    z_axis = [r2[0] / s2, r2[1] / s2, r2[2] / s2]
    # 若存在负缩放镜像，修正第三轴手性以提取合法正交旋转矩阵
    det = (
        x_axis[0] * (y_axis[1] * z_axis[2] - y_axis[2] * z_axis[1])
        - x_axis[1] * (y_axis[0] * z_axis[2] - y_axis[2] * z_axis[0])
        + x_axis[2] * (y_axis[0] * z_axis[1] - y_axis[1] * z_axis[0])
    )
    if det < 0.0:
        z_axis = [-z_axis[0], -z_axis[1], -z_axis[2]]

    # 行主序基向量转列主序旋转矩阵元素 M_ij（供标准 Shepperd 四元数公式使用）
    m00, m01, m02 = x_axis[0], y_axis[0], z_axis[0]
    m10, m11, m12 = x_axis[1], y_axis[1], z_axis[1]
    m20, m21, m22 = x_axis[2], y_axis[2], z_axis[2]
    trace = m00 + m11 + m22
    if trace > 0.0:
        s = math.sqrt(trace + 1.0) * 2.0
        qw = 0.25 * s
        qx = (m21 - m12) / s
        qy = (m02 - m20) / s
        qz = (m10 - m01) / s
    elif m00 > m11 and m00 > m22:
        s = math.sqrt(1.0 + m00 - m11 - m22) * 2.0
        qw = (m21 - m12) / s
        qx = 0.25 * s
        qy = (m01 + m10) / s
        qz = (m02 + m20) / s
    elif m11 > m22:
        s = math.sqrt(1.0 + m11 - m00 - m22) * 2.0
        qw = (m02 - m20) / s
        qx = (m01 + m10) / s
        qy = 0.25 * s
        qz = (m12 + m21) / s
    else:
        s = math.sqrt(1.0 + m22 - m00 - m11) * 2.0
        qw = (m10 - m01) / s
        qx = (m02 + m20) / s
        qy = (m12 + m21) / s
        qz = 0.25 * s
    q_len = math.sqrt(qx * qx + qy * qy + qz * qz + qw * qw)
    if q_len < 1e-12:
        return translation, [0.0, 0.0, 0.0, 1.0]
    return translation, [qx / q_len, qy / q_len, qz / q_len, qw / q_len]


def _quat_dot(q1, q2):
    return float(q1[0] * q2[0] + q1[1] * q2[1] + q1[2] * q2[2] + q1[3] * q2[3])


def _quat_angle_deg(q1, q2):
    clamped = min(1.0, max(0.0, abs(_quat_dot(q1, q2))))
    return math.degrees(2.0 * math.acos(clamped))


def _dist3(a, b):
    dx, dy, dz = a[0] - b[0], a[1] - b[1], a[2] - b[2]
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def _rotate_order_name(node):
    if cmds.objExists(f"{node}.rotateOrder"):
        try:
            idx = int(cmds.getAttr(f"{node}.rotateOrder"))
            if 0 <= idx < len(ROTATE_ORDER_NAMES):
                return ROTATE_ORDER_NAMES[idx]
        except Exception:
            pass
    return "xyz"


def _get_time_info(payload):
    """查询时间轴、播放范围、帧率以及可选的音游 BPM 节拍帧映射。"""
    unit = cmds.currentUnit(query=True, time=True)
    fps = _parse_time_unit_fps(unit)
    current = float(cmds.currentTime(query=True))
    play_min = float(cmds.playbackOptions(query=True, minTime=True))
    play_max = float(cmds.playbackOptions(query=True, maxTime=True))
    anim_start = float(cmds.playbackOptions(query=True, animationStartTime=True))
    anim_end = float(cmds.playbackOptions(query=True, animationEndTime=True))
    play_speed = float(cmds.playbackOptions(query=True, playbackSpeed=True))
    result = {
        "currentTime": current,
        "timeUnit": unit,
        "fps": fps,
        "playbackMin": play_min,
        "playbackMax": play_max,
        "animationStart": anim_start,
        "animationEnd": anim_end,
        "playbackSpeed": play_speed,
    }
    if payload.get("bpm") is not None:
        bpm = _finite_number(payload["bpm"], "bpm", minimum=1.0, maximum=999.0)
        beats_per_bar = payload.get("beats_per_bar", 4)
        if not isinstance(beats_per_bar, int) or isinstance(beats_per_bar, bool) or not 1 <= beats_per_bar <= 32:
            raise BridgeError("beats_per_bar 必须是 1 到 32 的整数。")
        beat_start_frame = _finite_number(payload.get("beat_origin_frame", play_min), "beat_origin_frame")
        frames_per_beat = (fps * 60.0) / bpm
        frames_per_bar = frames_per_beat * beats_per_bar
        beat_markers = []
        beat_index = 0
        while beat_index < 2000:
            exact_frame = beat_start_frame + beat_index * frames_per_beat
            if exact_frame > play_max + 1e-6:
                break
            if exact_frame >= play_min - 1e-6:
                beat_markers.append({
                    "beatIndex": beat_index,
                    "bar": (beat_index // beats_per_bar) + 1,
                    "beatInBar": (beat_index % beats_per_bar) + 1,
                    "exactFrame": round(exact_frame, 4),
                    "nearestFrame": int(round(exact_frame)),
                })
            beat_index += 1
        result["rhythmGrid"] = {
            "bpm": bpm,
            "beatsPerBar": beats_per_bar,
            "beatOriginFrame": beat_start_frame,
            "framesPerBeat": round(frames_per_beat, 6),
            "framesPerBar": round(frames_per_bar, 6),
            "beatMarkers": beat_markers,
        }
    return result


def _set_time_info(payload):
    """修改当前帧、播放滑块起止区间或场景帧率（包裹在单步 Undo Chunk 中）。"""
    has_any = any(
        key in payload
        for key in ("current_time", "playback_min", "playback_max", "animation_start", "animation_end", "fps")
    )
    if not has_any:
        raise BridgeError("请至少提供 current_time、playback_min、playback_max、animation_start、animation_end 或 fps 之一。")
    update_keys = payload.get("update_animation_keys", False)
    if not isinstance(update_keys, bool):
        raise BridgeError("update_animation_keys 必须是布尔值。")

    p_min = _finite_number(payload["playback_min"], "playback_min") if "playback_min" in payload else None
    p_max = _finite_number(payload["playback_max"], "playback_max") if "playback_max" in payload else None
    a_start = _finite_number(payload["animation_start"], "animation_start") if "animation_start" in payload else None
    a_end = _finite_number(payload["animation_end"], "animation_end") if "animation_end" in payload else None
    c_time = _finite_number(payload["current_time"], "current_time") if "current_time" in payload else None
    target_unit = _fps_to_maya_unit(payload["fps"]) if "fps" in payload else None

    cur_p_min = float(cmds.playbackOptions(query=True, minTime=True))
    cur_p_max = float(cmds.playbackOptions(query=True, maxTime=True))
    eff_min = p_min if p_min is not None else cur_p_min
    eff_max = p_max if p_max is not None else cur_p_max
    if eff_min > eff_max:
        raise BridgeError("playback_min 不能大于 playback_max。")
    if a_start is not None and a_end is not None and a_start > a_end:
        raise BridgeError("animation_start 不能大于 animation_end。")

    with _atomic_undo_chunk("MayaCodexBridgeSetTimeInfo") as state:
        state["mutated"] = True
        if target_unit is not None:
            cmds.currentUnit(time=target_unit, updateAnimation=update_keys)
        playback_kwargs = {}
        if p_min is not None:
            playback_kwargs["minTime"] = p_min
        if p_max is not None:
            playback_kwargs["maxTime"] = p_max
        if a_start is not None:
            playback_kwargs["animationStartTime"] = a_start
        if a_end is not None:
            playback_kwargs["animationEndTime"] = a_end
        if playback_kwargs:
            cmds.playbackOptions(**playback_kwargs)
        if c_time is not None:
            cmds.currentTime(c_time, edit=True, update=True)
    return _get_time_info({})


def _connected_anim_curves(node, attribute=None):
    """获取节点或特定属性上直接或通过 animBlendNode 连接的 animCurve 节点。"""
    target = f"{node}.{attribute}" if attribute else node
    direct = cmds.listConnections(target, source=True, destination=False, type="animCurve") or []
    if direct:
        return sorted(set(direct))
    # 兼容使用了 Animation Layer (animBlendNode*) 的控制器属性
    history = cmds.listHistory(target, pruneDagObjects=True) or []
    curves = cmds.ls(history, type="animCurve") or []
    return sorted(set(curves))


def _node_constraints(node):
    """查询驱动或关联到当前节点的约束与 IK 句柄。"""
    constraint_types = (
        "parentConstraint",
        "orientConstraint",
        "pointConstraint",
        "aimConstraint",
        "scaleConstraint",
        "poleVectorConstraint",
        "ikHandle",
    )
    found = set()
    for ctype in constraint_types:
        incoming = cmds.listConnections(node, source=True, destination=False, type=ctype) or []
        found.update(incoming)
    return sorted(found)


def _list_rig_controls(payload):
    """扫描场景或指定根节点下的 NURBS 控制器曲线与骨骼链，返回旋转顺序、可动画通道与约束状态。"""
    root = payload.get("root")
    namespace = payload.get("namespace")
    include_joints = payload.get("include_joints", True)
    include_nurbs = payload.get("include_nurbs_controls", True)
    only_animated = payload.get("only_animated", False)
    limit = payload.get("limit", 300)

    for bname, bval in (
        ("include_joints", include_joints),
        ("include_nurbs_controls", include_nurbs),
        ("only_animated", only_animated),
    ):
        if not isinstance(bval, bool):
            raise BridgeError(f"{bname} 必须是布尔值。")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
        raise BridgeError("limit 必须是 1 到 1000 的整数。")
    if namespace is not None and (not isinstance(namespace, str) or not namespace.strip()):
        raise BridgeError("namespace 必须是非空字符串。")
    ns_prefix = f"{namespace.strip().strip(':')}:" if namespace else None

    root_long = _existing_transform(root, "root 节点") if root is not None else None

    nurbs_transforms = set()
    if include_nurbs:
        for shape in cmds.ls(type="nurbsCurve", long=True, noIntermediate=True) or []:
            parents = cmds.listRelatives(shape, parent=True, fullPath=True) or []
            if parents:
                nurbs_transforms.add(parents[0])

    joint_nodes = set()
    if include_joints:
        for jnt in cmds.ls(type="joint", long=True) or []:
            joint_nodes.add(jnt)

    candidates = sorted(nurbs_transforms | joint_nodes)
    entries = []
    for node in candidates:
        if root_long and not (node == root_long or node.startswith(f"{root_long}|")):
            continue
        short_name = node.rsplit("|", 1)[-1]
        if ns_prefix and not short_name.startswith(ns_prefix):
            continue
        keyable = cmds.listAttr(node, keyable=True) or []
        animated_attrs = [attr for attr in keyable if _connected_anim_curves(node, attr)]
        if only_animated and not animated_attrs:
            continue
        parents = cmds.listRelatives(node, parent=True, fullPath=True) or []
        world_pos = [float(v) for v in (cmds.xform(node, query=True, worldSpace=True, translation=True) or [0.0, 0.0, 0.0])]
        kind = "nurbsControl" if node in nurbs_transforms else ("joint" if node in joint_nodes else "transform")
        entries.append({
            "node": node,
            "shortName": short_name,
            "kind": kind,
            "parent": parents[0] if parents else None,
            "rotateOrder": _rotate_order_name(node),
            "keyableAttributes": keyable,
            "animatedAttributes": animated_attrs,
            "constraints": _node_constraints(node),
            "worldPosition": world_pos,
        })
        if len(entries) >= limit:
            break
    return {
        "totalMatched": len(entries),
        "limit": limit,
        "root": root_long,
        "namespace": namespace,
        "controls": entries,
    }


def _resolve_target_objects(payload, key="objects", allow_selection=True, label="控制器或关节"):
    """解析请求中的对象数组，必要时回退到当前选中对象。"""
    raw = payload.get(key)
    if raw is None:
        if not allow_selection:
            raise BridgeError(f"必须明确提供 {key} 数组。")
        selected = cmds.ls(selection=True, long=True) or []
        if not selected:
            raise BridgeError(f"未提供 {key} 且当前 Maya 未选中任何{label}。")
        return [_existing_transform(item, label) for item in selected]
    if not isinstance(raw, list) or not raw:
        raise BridgeError(f"{key} 必须是至少包含一项的非空数组。")
    return [_existing_transform(item, label) for item in raw]


def _query_attr_metadata(node, attr):
    """安全查询单个属性的当前值、默认值、类型、锁定与上下限信息。"""
    plug = f"{node}.{attr}"
    if not cmds.objExists(plug):
        return None
    try:
        val = cmds.getAttr(plug)
    except Exception:
        return None
    if isinstance(val, list) and len(val) == 1 and isinstance(val[0], (tuple, list)):
        val = list(val[0])
    try:
        attr_type = cmds.getAttr(plug, type=True)
    except Exception:
        attr_type = "unknown"
    locked = False
    keyable = False
    try:
        locked = bool(cmds.getAttr(plug, lock=True))
        keyable = bool(cmds.getAttr(plug, keyable=True))
    except Exception:
        pass
    default_val = None
    min_val = None
    max_val = None
    if hasattr(cmds, "attributeQuery"):
        try:
            defaults = cmds.attributeQuery(attr, node=node, listDefault=True)
            if defaults:
                default_val = defaults[0] if len(defaults) == 1 else list(defaults)
        except Exception:
            pass
        try:
            if cmds.attributeQuery(attr, node=node, minExists=True):
                mins = cmds.attributeQuery(attr, node=node, minimum=True)
                if mins:
                    min_val = float(mins[0])
            if cmds.attributeQuery(attr, node=node, maxExists=True):
                maxs = cmds.attributeQuery(attr, node=node, maximum=True)
                if maxs:
                    max_val = float(maxs[0])
        except Exception:
            pass
    incoming = _incoming_connection(plug)
    curves = _connected_anim_curves(node, attr)
    return {
        "name": attr,
        "type": attr_type,
        "value": val,
        "defaultValue": default_val,
        "locked": locked,
        "keyable": keyable,
        "min": min_val,
        "max": max_val,
        "incomingConnection": incoming,
        "animCurves": curves,
    }


def _get_channel_attributes(payload):
    """读取控制器/关节在当前或指定帧的可动画通道详情、局部/世界空间变换及四元数。"""
    objects = _resolve_target_objects(payload, allow_selection=True)
    frame = payload.get("frame")
    if frame is not None:
        frame = _finite_number(frame, "frame")
    include_non_keyable = payload.get("include_non_keyable", False)
    if not isinstance(include_non_keyable, bool):
        raise BridgeError("include_non_keyable 必须是布尔值。")

    results = []
    with _without_undo_and_restore_time(frame):
        eval_frame = float(cmds.currentTime(query=True)) if hasattr(cmds, "currentTime") else (frame or 0.0)
        for obj in objects:
            attrs = list(cmds.listAttr(obj, keyable=True) or [])
            cb_attrs = cmds.listAttr(obj, channelBox=True) or []
            for item in cb_attrs:
                if item not in attrs:
                    attrs.append(item)
            if include_non_keyable:
                for item in cmds.listAttr(obj, userDefined=True) or []:
                    if item not in attrs:
                        attrs.append(item)
            channel_entries = []
            for attr in attrs:
                meta = _query_attr_metadata(obj, attr)
                if meta is not None:
                    channel_entries.append(meta)
            world_mat = _matrix_values(cmds.getAttr(f"{obj}.worldMatrix[0]"), f"{obj}.worldMatrix[0]")
            local_mat = _matrix_values(cmds.getAttr(f"{obj}.matrix"), f"{obj}.matrix")
            world_pos, world_quat = _matrix_to_translation_and_quaternion(world_mat)
            local_pos, local_quat = _matrix_to_translation_and_quaternion(local_mat)
            results.append({
                "object": obj,
                "shortName": obj.rsplit("|", 1)[-1],
                "rotateOrder": _rotate_order_name(obj),
                "worldPosition": world_pos,
                "worldQuaternion": world_quat,
                "localPosition": local_pos,
                "localQuaternion": local_quat,
                "channels": channel_entries,
            })
    return {"frame": eval_frame, "objects": results}


def _validate_writable_plug(node, attr):
    """确认属性存在、未锁定且没有被非动画曲线/非动画层的外部约束硬锁占用。"""
    if not isinstance(attr, str) or not SAFE_NAME.fullmatch(attr):
        raise BridgeError(f"属性名称不合法：{attr!r}")
    plug = f"{node}.{attr}"
    if not cmds.objExists(plug):
        raise BridgeError(f"属性不存在：{plug}")
    try:
        if cmds.getAttr(plug, lock=True):
            raise BridgeError(f"属性已锁定，拒绝修改：{plug}")
    except BridgeError:
        raise
    except Exception:
        pass
    incoming = _incoming_connection(plug)
    if incoming:
        src_node = incoming.split(".", 1)[0]
        if cmds.objExists(src_node):
            src_type = str(cmds.nodeType(src_node) or "")
            if not (src_type.startswith("animCurve") or src_type.startswith("animBlendNode")):
                raise BridgeError(f"属性 {plug} 当前受 {src_node} ({src_type}) 驱动，拒绝直接改写。")
    return plug


def _set_attributes(payload):
    """批量修改控制器/关节的可动画通道或一键恢复默认值，可选同时落关键帧（单步 Undo Chunk）。"""
    edits = payload.get("edits")
    if not isinstance(edits, list) or not edits:
        raise BridgeError("edits 必须是至少包含一项的非空数组。")
    frame = payload.get("frame")
    if frame is not None:
        frame = _finite_number(frame, "frame")
    set_key = payload.get("set_keyframe", False)
    if not isinstance(set_key, bool):
        raise BridgeError("set_keyframe 必须是布尔值。")

    validated_plan = []
    for index, item in enumerate(edits):
        if not isinstance(item, dict):
            raise BridgeError(f"edits[{index}] 必须是对象。")
        obj = _existing_transform(item.get("object"), f"edits[{index}].object")
        attr_map = item.get("attributes") or {}
        reset_list = item.get("reset_to_default") or []
        if not isinstance(attr_map, dict):
            raise BridgeError(f"edits[{index}].attributes 必须是键值对象。")
        if not isinstance(reset_list, list):
            raise BridgeError(f"edits[{index}].reset_to_default 必须是属性名数组。")
        if not attr_map and not reset_list:
            raise BridgeError(f"edits[{index}] 必须提供 attributes 或 reset_to_default。")
        op_items = []
        for reset_attr in reset_list:
            plug = _validate_writable_plug(obj, reset_attr)
            default_val = 0.0
            if hasattr(cmds, "attributeQuery"):
                defaults = cmds.attributeQuery(reset_attr, node=obj, listDefault=True) or [0.0]
                default_val = defaults[0]
            op_items.append((reset_attr, plug, default_val))
        for attr_name, raw_val in attr_map.items():
            plug = _validate_writable_plug(obj, attr_name)
            if isinstance(raw_val, bool):
                parsed_val = bool(raw_val)
            elif isinstance(raw_val, (int, float)):
                parsed_val = _finite_number(raw_val, f"{obj}.{attr_name}")
            else:
                raise BridgeError(f"属性 {plug} 仅支持数值或布尔值：{raw_val!r}")
            op_items.append((attr_name, plug, parsed_val))
        validated_plan.append((obj, op_items))

    applied = []
    with _atomic_undo_chunk("MayaCodexBridgeSetAttributes") as state:
        state["mutated"] = True
        if frame is not None:
            cmds.currentTime(frame, edit=True, update=True)
        for obj, op_items in validated_plan:
            changed_attrs = {}
            for attr_name, plug, target_val in op_items:
                cmds.setAttr(plug, target_val)
                if set_key:
                    key_kwargs = {"attribute": attr_name}
                    if frame is not None:
                        key_kwargs["time"] = (frame, frame)
                    cmds.setKeyframe(obj, **key_kwargs)
                changed_attrs[attr_name] = cmds.getAttr(plug)
            applied.append({"object": obj, "changed": changed_attrs, "keyframed": set_key})
    return {"frame": float(cmds.currentTime(query=True)) if hasattr(cmds, "currentTime") else frame, "applied": applied}


def _validate_tangent_name(name, label):
    if name is None:
        return None
    if not isinstance(name, str) or name not in VALID_TANGENT_TYPES:
        raise BridgeError(f"{label} 必须是以下切线类型之一：{sorted(VALID_TANGENT_TYPES)}")
    return name


def _get_keyframes(payload):
    """查询指定对象与属性在帧区间内的全部关键帧时刻、数值及进出切线类型。"""
    objects = _resolve_target_objects(payload, allow_selection=True)
    attributes = payload.get("attributes")
    if attributes is not None:
        if not isinstance(attributes, list) or not attributes or any(not isinstance(a, str) for a in attributes):
            raise BridgeError("attributes 必须是非空字符串数组。")
    frame_start = _finite_number(payload["frame_start"], "frame_start") if "frame_start" in payload and payload["frame_start"] is not None else None
    frame_end = _finite_number(payload["frame_end"], "frame_end") if "frame_end" in payload and payload["frame_end"] is not None else None
    if frame_start is not None and frame_end is not None and frame_start > frame_end:
        raise BridgeError("frame_start 不能大于 frame_end。")
    time_range = (frame_start, frame_end) if (frame_start is not None and frame_end is not None) else None

    object_results = []
    for obj in objects:
        target_attrs = attributes if attributes is not None else (cmds.listAttr(obj, keyable=True) or [])
        tracks = []
        for attr in target_attrs:
            plug = f"{obj}.{attr}"
            if not cmds.objExists(plug):
                continue
            kf_kwargs = {"query": True, "timeChange": True, "valueChange": True}
            kt_kwargs = {"query": True, "inTangentType": True, "outTangentType": True}
            if time_range is not None:
                kf_kwargs["time"] = time_range
                kt_kwargs["time"] = time_range
            raw_tv = cmds.keyframe(plug, **kf_kwargs) or []
            if not raw_tv:
                continue
            in_tans = cmds.keyTangent(plug, **kt_kwargs) or []
            # Maya keyframe 同时查询 timeChange 与 valueChange 时返回 [t0, v0, t1, v1, ...]
            keys = []
            pair_count = len(raw_tv) // 2
            for idx in range(pair_count):
                in_tan = in_tans[idx * 2] if len(in_tans) >= (idx + 1) * 2 else None
                out_tan = in_tans[idx * 2 + 1] if len(in_tans) >= (idx + 1) * 2 else None
                keys.append({
                    "time": float(raw_tv[idx * 2]),
                    "value": float(raw_tv[idx * 2 + 1]),
                    "inTangentType": in_tan,
                    "outTangentType": out_tan,
                })
            tracks.append({"attribute": attr, "keyCount": len(keys), "keys": keys})
        object_results.append({"object": obj, "trackCount": len(tracks), "tracks": tracks})
    return {"objects": object_results}


def _set_keyframes(payload):
    """支持多对象、多属性、多时刻批量打关键帧并设置切线类型（原子级单步 Undo Chunk）。"""
    keyframes = payload.get("keyframes")
    if not isinstance(keyframes, list) or not 1 <= len(keyframes) <= 10000:
        raise BridgeError("keyframes 必须包含 1 到 10000 条关键帧定义。")
    default_in = _validate_tangent_name(payload.get("default_in_tangent"), "default_in_tangent")
    default_out = _validate_tangent_name(payload.get("default_out_tangent"), "default_out_tangent")

    parsed = []
    for index, entry in enumerate(keyframes):
        if not isinstance(entry, dict):
            raise BridgeError(f"keyframes[{index}] 必须是对象。")
        obj = _existing_transform(entry.get("object"), f"keyframes[{index}].object")
        attr = entry.get("attribute")
        plug = _validate_writable_plug(obj, attr)
        time_val = _finite_number(entry.get("time"), f"keyframes[{index}].time")
        val = entry.get("value")
        if isinstance(val, bool):
            num_val = 1.0 if val else 0.0
        else:
            num_val = _finite_number(val, f"keyframes[{index}].value")
        in_tan = _validate_tangent_name(entry.get("in_tangent", default_in), f"keyframes[{index}].in_tangent")
        out_tan = _validate_tangent_name(entry.get("out_tangent", default_out), f"keyframes[{index}].out_tangent")
        parsed.append((obj, attr, plug, time_val, num_val, in_tan, out_tan))

    with _atomic_undo_chunk("MayaCodexBridgeSetKeyframes") as state:
        state["mutated"] = True
        for obj, attr, plug, time_val, num_val, in_tan, out_tan in parsed:
            cmds.setKeyframe(obj, attribute=attr, time=(time_val, time_val), value=num_val)
            if in_tan or out_tan:
                tan_kwargs = {"edit": True, "time": (time_val, time_val)}
                if in_tan:
                    # Maya keyTangent 使用 step 表示阶梯出切线，inTangentType 若为 step 自动归一为 clamped/flat
                    tan_kwargs["inTangentType"] = "clamped" if in_tan == "step" else in_tan
                if out_tan:
                    tan_kwargs["outTangentType"] = out_tan
                cmds.keyTangent(plug, **tan_kwargs)
        if hasattr(cmds, "currentTime"):
            cmds.currentTime(float(cmds.currentTime(query=True)), edit=True, update=True)

    touched_objects = sorted({item[0] for item in parsed})
    return {
        "keyframeCount": len(parsed),
        "touchedObjects": touched_objects,
    }


def _delete_keyframes(payload):
    """在明确限定的对象与帧区间内删除关键帧（拒绝无边界全场景清理）。"""
    objects = _resolve_target_objects(payload, allow_selection=False)
    frame_start = _finite_number(payload.get("frame_start"), "frame_start")
    frame_end = _finite_number(payload.get("frame_end"), "frame_end")
    if frame_start > frame_end:
        raise BridgeError("frame_start 不能大于 frame_end。")
    attributes = payload.get("attributes")
    if attributes is not None:
        if not isinstance(attributes, list) or not attributes or any(not isinstance(a, str) for a in attributes):
            raise BridgeError("attributes 必须是非空字符串数组。")

    deleted_summary = []
    with _atomic_undo_chunk("MayaCodexBridgeDeleteKeyframes") as state:
        state["mutated"] = True
        for obj in objects:
            if attributes is not None:
                for attr in attributes:
                    plug = _validate_writable_plug(obj, attr)
                    count = cmds.cutKey(plug, time=(frame_start, frame_end), clear=True) or 0
                    deleted_summary.append({"target": plug, "deletedKeys": int(count)})
            else:
                count = cmds.cutKey(obj, time=(frame_start, frame_end), clear=True) or 0
                deleted_summary.append({"target": obj, "deletedKeys": int(count)})
        if hasattr(cmds, "currentTime"):
            cmds.currentTime(float(cmds.currentTime(query=True)), edit=True, update=True)
    return {
        "frameRange": [frame_start, frame_end],
        "results": deleted_summary,
    }


def _read_single_anim_curve(curve):
    """读取单条 animCurve 节点的完整切线、角度、权重和前后循环（Infinity）配置。"""
    times = cmds.keyframe(curve, query=True, timeChange=True) or []
    values = cmds.keyframe(curve, query=True, valueChange=True) or []
    in_types = cmds.keyTangent(curve, query=True, inTangentType=True) or []
    out_types = cmds.keyTangent(curve, query=True, outTangentType=True) or []
    in_angles = cmds.keyTangent(curve, query=True, inAngle=True) or []
    out_angles = cmds.keyTangent(curve, query=True, outAngle=True) or []
    in_weights = cmds.keyTangent(curve, query=True, inWeight=True) or []
    out_weights = cmds.keyTangent(curve, query=True, outWeight=True) or []
    locks = cmds.keyTangent(curve, query=True, lock=True) or []
    weighted = cmds.keyTangent(curve, query=True, weightedTangents=True)
    is_weighted = bool(weighted[0]) if isinstance(weighted, list) and weighted else bool(weighted)

    pre_inf = "constant"
    post_inf = "constant"
    for attr_name, target_var in (("preInfinity", "pre"), ("postInfinity", "post")):
        if cmds.objExists(f"{curve}.{attr_name}"):
            try:
                inf_val = cmds.getAttr(f"{curve}.{attr_name}", asString=True)
                if target_var == "pre":
                    pre_inf = str(inf_val)
                else:
                    post_inf = str(inf_val)
            except Exception:
                pass

    keys = []
    for idx, t_val in enumerate(times):
        keys.append({
            "time": float(t_val),
            "value": float(values[idx]) if idx < len(values) else 0.0,
            "inTangentType": in_types[idx] if idx < len(in_types) else None,
            "outTangentType": out_types[idx] if idx < len(out_types) else None,
            "inAngle": float(in_angles[idx]) if idx < len(in_angles) else 0.0,
            "outAngle": float(out_angles[idx]) if idx < len(out_angles) else 0.0,
            "inWeight": float(in_weights[idx]) if idx < len(in_weights) else 1.0,
            "outWeight": float(out_weights[idx]) if idx < len(out_weights) else 1.0,
            "lock": bool(locks[idx]) if idx < len(locks) else True,
        })
    return {
        "curve": curve,
        "curveType": cmds.nodeType(curve),
        "preInfinity": pre_inf,
        "postInfinity": post_inf,
        "weightedTangents": is_weighted,
        "keyCount": len(keys),
        "keys": keys,
    }


def _get_anim_curves(payload):
    """读取指定对象的 Graph Editor 动画曲线详情（切线类型、角度、权重与循环模式）。"""
    objects = _resolve_target_objects(payload, allow_selection=True)
    attributes = payload.get("attributes")
    if attributes is not None:
        if not isinstance(attributes, list) or not attributes or any(not isinstance(a, str) for a in attributes):
            raise BridgeError("attributes 必须是非空字符串数组。")

    results = []
    for obj in objects:
        target_attrs = attributes if attributes is not None else (cmds.listAttr(obj, keyable=True) or [])
        attr_curves = []
        for attr in target_attrs:
            curves = _connected_anim_curves(obj, attr)
            if not curves:
                continue
            attr_curves.append({
                "attribute": attr,
                "curves": [_read_single_anim_curve(c) for c in curves],
            })
        results.append({"object": obj, "attributes": attr_curves})
    return {"objects": results}


def _set_anim_curve_tangents(payload):
    """精细调整 Graph Editor 曲线进出切线、断裂权重/角度以及前后循环（pre/postInfinity）模式。"""
    objects = _resolve_target_objects(payload, allow_selection=False)
    attributes = payload.get("attributes")
    if not isinstance(attributes, list) or not attributes or any(not isinstance(a, str) for a in attributes):
        raise BridgeError("attributes 必须是非空属性名称数组。")

    in_tan = _validate_tangent_name(payload.get("in_tangent_type"), "in_tangent_type")
    out_tan = _validate_tangent_name(payload.get("out_tangent_type"), "out_tangent_type")
    in_angle = _finite_number(payload["in_angle"], "in_angle", -89.9, 89.9) if "in_angle" in payload and payload["in_angle"] is not None else None
    out_angle = _finite_number(payload["out_angle"], "out_angle", -89.9, 89.9) if "out_angle" in payload and payload["out_angle"] is not None else None
    in_weight = _finite_number(payload["in_weight"], "in_weight", 0.0001, 1000.0) if "in_weight" in payload and payload["in_weight"] is not None else None
    out_weight = _finite_number(payload["out_weight"], "out_weight", 0.0001, 1000.0) if "out_weight" in payload and payload["out_weight"] is not None else None
    lock_tangents = payload.get("lock_tangents")
    weighted_tangents = payload.get("weighted_tangents")
    if lock_tangents is not None and not isinstance(lock_tangents, bool):
        raise BridgeError("lock_tangents 必须是布尔值。")
    if weighted_tangents is not None and not isinstance(weighted_tangents, bool):
        raise BridgeError("weighted_tangents 必须是布尔值。")

    pre_inf = payload.get("pre_infinity")
    post_inf = payload.get("post_infinity")
    if pre_inf is not None and pre_inf not in VALID_INFINITY_TYPES:
        raise BridgeError(f"pre_infinity 必须是 {sorted(VALID_INFINITY_TYPES)} 之一。")
    if post_inf is not None and post_inf not in VALID_INFINITY_TYPES:
        raise BridgeError(f"post_infinity 必须是 {sorted(VALID_INFINITY_TYPES)} 之一。")

    frame_start = _finite_number(payload["frame_start"], "frame_start") if "frame_start" in payload and payload["frame_start"] is not None else None
    frame_end = _finite_number(payload["frame_end"], "frame_end") if "frame_end" in payload and payload["frame_end"] is not None else None
    if frame_start is not None and frame_end is not None and frame_start > frame_end:
        raise BridgeError("frame_start 不能大于 frame_end。")
    time_range = (frame_start, frame_end) if (frame_start is not None and frame_end is not None) else None

    updated = []
    with _atomic_undo_chunk("MayaCodexBridgeSetCurveTangents") as state:
        state["mutated"] = True
        for obj in objects:
            for attr in attributes:
                plug = _validate_writable_plug(obj, attr)
                curves = _connected_anim_curves(obj, attr)
                if not curves:
                    continue
                for curve in curves:
                    if weighted_tangents is not None:
                        cmds.keyTangent(curve, edit=True, weightedTangents=weighted_tangents)
                    if lock_tangents is not None:
                        lt_kwargs = {"edit": True, "lock": lock_tangents}
                        if time_range is not None:
                            lt_kwargs["time"] = time_range
                        cmds.keyTangent(curve, **lt_kwargs)
                    edit_kwargs = {"edit": True}
                    if time_range is not None:
                        edit_kwargs["time"] = time_range
                    if in_tan is not None:
                        edit_kwargs["inTangentType"] = "clamped" if in_tan == "step" else in_tan
                    if out_tan is not None:
                        edit_kwargs["outTangentType"] = out_tan
                    if in_angle is not None:
                        edit_kwargs["inAngle"] = in_angle
                    if out_angle is not None:
                        edit_kwargs["outAngle"] = out_angle
                    if in_weight is not None:
                        edit_kwargs["inWeight"] = in_weight
                    if out_weight is not None:
                        edit_kwargs["outWeight"] = out_weight
                    if len(edit_kwargs) > 1:
                        cmds.keyTangent(curve, **edit_kwargs)
                    if pre_inf is not None:
                        cmds.setInfinity(curve, preInfinite=pre_inf)
                    if post_inf is not None:
                        cmds.setInfinity(curve, postInfinite=post_inf)
                    updated.append({"object": obj, "attribute": attr, "curve": curve})
        if hasattr(cmds, "currentTime"):
            cmds.currentTime(float(cmds.currentTime(query=True)), edit=True, update=True)
    return {"updatedCount": len(updated), "updated": updated}


def _max_euler_jump(curves):
    """计算一组旋转曲线相邻关键帧的最大欧拉角跳变幅度。"""
    max_jump = 0.0
    for curve in curves:
        vals = cmds.keyframe(curve, query=True, valueChange=True) or []
        for idx in range(1, len(vals)):
            max_jump = max(max_jump, abs(float(vals[idx]) - float(vals[idx - 1])))
    return round(max_jump, 4)


def _euler_filter(payload):
    """对指定控制器或骨骼的三轴旋转曲线执行 Euler Filter 滤波，消除烘焙/大角度旋转导致的 180°/360° 翻转跳帧。"""
    objects = _resolve_target_objects(payload, allow_selection=False)
    filtered_entries = []
    with _atomic_undo_chunk("MayaCodexBridgeEulerFilter") as state:
        state["mutated"] = True
        for obj in objects:
            rot_curves = []
            for axis_attr in ("rotateX", "rotateY", "rotateZ"):
                rot_curves.extend(_connected_anim_curves(obj, axis_attr))
            rot_curves = sorted(set(rot_curves))
            if not rot_curves:
                filtered_entries.append({"object": obj, "filtered": False, "reason": "没有旋转动画曲线"})
                continue
            before_jump = _max_euler_jump(rot_curves)
            cmds.filterCurve(*rot_curves, filter="euler")
            after_jump = _max_euler_jump(rot_curves)
            filtered_entries.append({
                "object": obj,
                "filtered": True,
                "curves": rot_curves,
                "maxJumpBeforeDeg": before_jump,
                "maxJumpAfterDeg": after_jump,
            })
        if hasattr(cmds, "currentTime"):
            cmds.currentTime(float(cmds.currentTime(query=True)), edit=True, update=True)
    return {"results": filtered_entries}


def _bake_animation(payload):
    """将 IK/父子约束/驱动结果在指定帧区间烘焙为显式关键帧，并可选择烘焙后自动执行欧拉滤波。"""
    objects = _resolve_target_objects(payload, allow_selection=False)
    frame_start = _finite_number(payload.get("frame_start"), "frame_start")
    frame_end = _finite_number(payload.get("frame_end"), "frame_end")
    if frame_start > frame_end:
        raise BridgeError("frame_start 不能大于 frame_end。")
    sample_by = _finite_number(payload.get("sample_by", 1.0), "sample_by", minimum=0.01, maximum=60.0)
    smart_bake = payload.get("smart_bake", False)
    preserve_outside_keys = payload.get("preserve_outside_keys", True)
    apply_euler_filter = payload.get("apply_euler_filter", True)
    delete_constraints = payload.get("delete_constraints_after_bake", False)
    for bname, bval in (
        ("smart_bake", smart_bake),
        ("preserve_outside_keys", preserve_outside_keys),
        ("apply_euler_filter", apply_euler_filter),
        ("delete_constraints_after_bake", delete_constraints),
    ):
        if not isinstance(bval, bool):
            raise BridgeError(f"{bname} 必须是布尔值。")
    attributes = payload.get("attributes")
    if attributes is not None:
        if not isinstance(attributes, list) or not attributes or any(not isinstance(a, str) for a in attributes):
            raise BridgeError("attributes 必须是非空属性名称数组。")

    deleted_constraints = []
    with _atomic_undo_chunk("MayaCodexBridgeBakeAnimation") as state:
        state["mutated"] = True
        bake_kwargs = {
            "simulation": True,
            "time": (frame_start, frame_end),
            "sampleBy": sample_by,
            "preserveOutsideKeys": preserve_outside_keys,
            "sparseAnimCurveBake": False,
            "removeBakedAttributeFromLayer": False,
            "bakeOnOverrideLayer": False,
            "minimizeRotation": apply_euler_filter,
        }
        if smart_bake:
            bake_kwargs["smart"] = True
        if attributes:
            bake_kwargs["attribute"] = attributes
        cmds.bakeResults(objects, **bake_kwargs)
        if apply_euler_filter:
            for obj in objects:
                rcurves = []
                for axis_attr in ("rotateX", "rotateY", "rotateZ"):
                    rcurves.extend(_connected_anim_curves(obj, axis_attr))
                if rcurves:
                    cmds.filterCurve(*sorted(set(rcurves)), filter="euler")
        if delete_constraints:
            for obj in objects:
                for cnode in _node_constraints(obj):
                    if cmds.objExists(cnode) and cmds.nodeType(cnode).endswith("Constraint"):
                        cmds.delete(cnode)
                        deleted_constraints.append(cnode)
    return {
        "bakedObjects": objects,
        "frameRange": [frame_start, frame_end],
        "sampleBy": sample_by,
        "eulerFiltered": apply_euler_filter,
        "deletedConstraints": sorted(set(deleted_constraints)),
    }


def _resolve_camera(camera_value):
    """验证并返回相机的 (transform_long_path, shape_long_path)。"""
    if not isinstance(camera_value, str) or not cmds.objExists(camera_value):
        raise BridgeError(f"相机不存在：{camera_value}")
    ntype = cmds.nodeType(camera_value)
    if ntype == "camera":
        shape = _long_node_name(camera_value)
        parents = cmds.listRelatives(shape, parent=True, fullPath=True) or []
        if not parents:
            raise BridgeError(f"相机 shape 缺少父级 transform：{camera_value}")
        return parents[0], shape
    transform = _existing_transform(camera_value, "相机")
    shapes = cmds.listRelatives(transform, shapes=True, noIntermediate=True, fullPath=True) or []
    cam_shapes = [s for s in shapes if cmds.nodeType(s) == "camera"]
    if not cam_shapes:
        raise BridgeError(f"对象不包含 camera shape：{camera_value}")
    return transform, cam_shapes[0]


def _evaluate_tracked_point_spec(spec, index):
    """在当前已刷新的帧状态下，解析追踪点规格（关节/局部偏移点如棒尖/变形网格顶点/世界坐标）并返回 (world_pos, world_quat, local_quat)。"""
    if not isinstance(spec, dict):
        raise BridgeError(f"追踪点定义 [{index}] 必须是对象。")
    label = spec.get("label")
    if not isinstance(label, str) or not label.strip():
        raise BridgeError(f"追踪点定义 [{index}] 必须提供非空字符串 label。")
    label = label.strip()

    if "world_point" in spec and spec["world_point"] is not None:
        wp = _number_vector(spec["world_point"], f"points[{index}].world_point")
        return label, wp, None, None

    if "mesh" in spec and spec["mesh"] is not None:
        mesh_t = _mesh_transform(spec["mesh"], f"points[{index}].mesh")
        v_idx = spec.get("vertex_index")
        if not isinstance(v_idx, int) or isinstance(v_idx, bool) or v_idx < 0:
            raise BridgeError(f"points[{index}].vertex_index 必须是非负整数。")
        mesh_fn = _mesh_function(mesh_t)
        pts = mesh_fn.getPoints(om2.MSpace.kWorld)
        if v_idx >= len(pts):
            raise BridgeError(f"顶点索引 {v_idx} 超出网格 {mesh_t} 顶点总数 {len(pts)}。")
        pt = pts[v_idx]
        return label, [float(pt.x), float(pt.y), float(pt.z)], None, None

    obj = _existing_transform(spec.get("object"), f"points[{index}].object")
    world_mat = _matrix_values(cmds.getAttr(f"{obj}.worldMatrix[0]"), f"{obj}.worldMatrix[0]")
    local_mat = _matrix_values(cmds.getAttr(f"{obj}.matrix"), f"{obj}.matrix")
    world_pos, world_quat = _matrix_to_translation_and_quaternion(world_mat)
    _local_pos, local_quat = _matrix_to_translation_and_quaternion(local_mat)
    if "local_offset" in spec and spec["local_offset"] is not None:
        offset = _number_vector(spec["local_offset"], f"points[{index}].local_offset")
        world_pos = _transform_point_by_row_matrix(offset, world_mat)
    return label, world_pos, world_quat, local_quat


def _project_world_point(world_pt, cam_inv_mat, cam_params, width, height):
    """将世界三维坐标精确投影到 Maya 相机二维屏幕像素空间（遵循 Maya filmFit 画门裁切规则）。"""
    cam_pt = _transform_point_by_row_matrix(world_pt, cam_inv_mat)
    cx, cy, cz = cam_pt[0], cam_pt[1], cam_pt[2]
    depth = -cz
    img_aspect = float(width) / float(height)

    if cam_params["isOrtho"]:
        half_w = max(cam_params["orthoWidth"] * 0.5 * cam_params["overscan"], 1e-8)
        half_h = max(half_w / img_aspect, 1e-8)
        ndc_x = cx / half_w
        ndc_y = cy / half_h
        in_front = True
        px_per_world_unit = float(width) / (2.0 * half_w)
    else:
        if depth <= 1e-6:
            return {
                "world": [round(v, 5) for v in world_pt],
                "cameraSpace": [round(cx, 5), round(cy, 5), round(cz, 5)],
                "depth": round(depth, 5),
                "inFront": False,
                "inFrustum": False,
                "ndc": None,
                "pixel": None,
                "screenHorizontalZone": "behind_camera",
                "pixelsPerLateralUnit": 0.0,
            }
        in_front = True
        h_ap = cam_params["hApertureMm"]
        v_ap = cam_params["vApertureMm"]
        focal = max(cam_params["focalLengthMm"], 1e-4)
        film_aspect = h_ap / max(v_ap, 1e-6)
        fit = cam_params["filmFit"]
        if fit == "horizontal" or (fit == "fill" and img_aspect > film_aspect) or (fit == "overscan" and img_aspect < film_aspect):
            eff_h = h_ap
            eff_v = h_ap / img_aspect
        else:
            eff_v = v_ap
            eff_h = v_ap * img_aspect
        tan_half_h = max((eff_h * 0.5 * cam_params["overscan"]) / focal, 1e-8)
        tan_half_v = max((eff_v * 0.5 * cam_params["overscan"]) / focal, 1e-8)
        ndc_x = ((cx / depth) - (cam_params["hOffsetMm"] / focal)) / tan_half_h
        ndc_y = ((cy / depth) - (cam_params["vOffsetMm"] / focal)) / tan_half_v
        px_per_world_unit = (float(width) * 0.5) / (depth * tan_half_h)

    px = (ndc_x + 1.0) * 0.5 * float(width)
    py = (1.0 - ndc_y) * 0.5 * float(height)
    in_frustum = in_front and (-1.0 <= ndc_x <= 1.0) and (-1.0 <= ndc_y <= 1.0)
    zone = "left" if ndc_x < -0.08 else ("right" if ndc_x > 0.08 else "center")
    return {
        "world": [round(v, 5) for v in world_pt],
        "cameraSpace": [round(cx, 5), round(cy, 5), round(cz, 5)],
        "depth": round(depth, 5),
        "inFront": in_front,
        "inFrustum": in_frustum,
        "ndc": [round(ndc_x, 5), round(ndc_y, 5)],
        "pixel": [round(px, 2), round(py, 2)],
        "screenHorizontalZone": zone,
        "pixelsPerLateralUnit": px_per_world_unit,
    }


def _read_camera_params(cam_shape):
    """读取当前帧相机的光学属性参数。"""
    return {
        "isOrtho": bool(cmds.camera(cam_shape, query=True, orthographic=True)),
        "orthoWidth": float(cmds.camera(cam_shape, query=True, orthographicWidth=True) or 30.0),
        "focalLengthMm": float(cmds.camera(cam_shape, query=True, focalLength=True) or 35.0),
        "hApertureMm": float(cmds.camera(cam_shape, query=True, horizontalFilmAperture=True) or 1.41732) * 25.4,
        "vApertureMm": float(cmds.camera(cam_shape, query=True, verticalFilmAperture=True) or 0.94488) * 25.4,
        "hOffsetMm": float(cmds.camera(cam_shape, query=True, horizontalFilmOffset=True) or 0.0) * 25.4,
        "vOffsetMm": float(cmds.camera(cam_shape, query=True, verticalFilmOffset=True) or 0.0) * 25.4,
        "filmFit": str(cmds.camera(cam_shape, query=True, filmFit=True) or "fill").lower(),
        "overscan": float(cmds.camera(cam_shape, query=True, overscan=True) or 1.0),
    }


def _project_to_camera(payload):
    """将关节、局部偏移点（如道具棒尖/握柄）、网格顶点或三维点投影到指定相机画面像素空间，核算画面左右、视线关系、像素位移与透视缩短比。"""
    cam_transform, cam_shape = _resolve_camera(payload.get("camera", "persp"))
    points_spec = payload.get("points")
    if not isinstance(points_spec, list) or not 1 <= len(points_spec) <= 200:
        raise BridgeError("points 必须包含 1 到 200 个追踪点定义。")

    width = payload.get("width", 1920)
    height = payload.get("height", 1080)
    if not isinstance(width, int) or isinstance(width, bool) or not 64 <= width <= 8192:
        raise BridgeError("width 必须是 64 到 8192 的整数。")
    if not isinstance(height, int) or isinstance(height, bool) or not 64 <= height <= 8192:
        raise BridgeError("height 必须是 64 到 8192 的整数。")

    raw_frames = payload.get("frames")
    if raw_frames is None:
        frames = [float(cmds.currentTime(query=True))]
    else:
        if not isinstance(raw_frames, list) or not 1 <= len(raw_frames) <= 240:
            raise BridgeError("frames 必须是包含 1 到 240 个帧号的数组。")
        frames = [_finite_number(f, "frame") for f in raw_frames]

    segments_spec = payload.get("segments") or []
    if not isinstance(segments_spec, list):
        raise BridgeError("segments 必须是二维标签对数组，例如 [['stick_butt', 'stick_tip']]。")
    for idx, pair in enumerate(segments_spec):
        if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(s, str) for s in pair):
            raise BridgeError(f"segments[{idx}] 必须是两个点 label 组成的数组。")

    frame_entries = []
    pixel_history = {}
    with _without_undo_and_restore_time(frames[0]):
        for frame in frames:
            if hasattr(cmds, "currentTime"):
                cmds.currentTime(frame, edit=True, update=True)
            cam_inv = _matrix_values(
                cmds.getAttr(f"{cam_transform}.worldInverseMatrix[0]"),
                f"{cam_transform}.worldInverseMatrix[0]",
            )
            cam_params = _read_camera_params(cam_shape)
            projected_map = {}
            for idx, spec in enumerate(points_spec):
                label, world_pt, _wq, _lq = _evaluate_tracked_point_spec(spec, idx)
                proj = _project_world_point(world_pt, cam_inv, cam_params, width, height)
                projected_map[label] = proj
                if proj["pixel"] is not None:
                    pixel_history.setdefault(label, []).append(proj["pixel"])

            segment_reports = []
            for start_label, end_label in segments_spec:
                if start_label not in projected_map or end_label not in projected_map:
                    raise BridgeError(f"segments 引用了未定义的点 label：{start_label!r} -> {end_label!r}")
                pa = projected_map[start_label]
                pb = projected_map[end_label]
                world_len = _dist3(pa["world"], pb["world"])
                if pa["pixel"] is not None and pb["pixel"] is not None:
                    dx_px = pb["pixel"][0] - pa["pixel"][0]
                    dy_px = pb["pixel"][1] - pa["pixel"][1]
                    px_len = math.sqrt(dx_px * dx_px + dy_px * dy_px)
                    # 屏幕角度：0° 向画面右，+90° 向画面上，-90° 向画面下
                    angle_deg = math.degrees(math.atan2(-dy_px, dx_px))
                    avg_scale = 0.5 * (pa["pixelsPerLateralUnit"] + pb["pixelsPerLateralUnit"])
                    unforeshortened_px = max(world_len * avg_scale, 1e-6)
                    foreshortening = min(1.0, px_len / unforeshortened_px)
                else:
                    px_len = None
                    angle_deg = None
                    foreshortening = None
                depth_delta = pb["depth"] - pa["depth"]
                segment_reports.append({
                    "from": start_label,
                    "to": end_label,
                    "worldLength": round(world_len, 5),
                    "screenPixelLength": round(px_len, 2) if px_len is not None else None,
                    "screenAngleDeg": round(angle_deg, 2) if angle_deg is not None else None,
                    "depthDelta": round(depth_delta, 5),
                    "pointsAwayFromCamera": depth_delta > 0.0,
                    "foreshorteningRatio": round(foreshortening, 4) if foreshortening is not None else None,
                    "severeForeshorteningWarning": bool(foreshortening is not None and foreshortening < 0.35),
                })

            # 移除内部辅助比例字段保持输出精炼
            cleaned_points = {
                lbl: {k: v for k, v in data.items() if k != "pixelsPerLateralUnit"}
                for lbl, data in projected_map.items()
            }
            frame_entries.append({
                "frame": frame,
                "points": cleaned_points,
                "segments": segment_reports,
            })

    pixel_motion_summary = {}
    for label, pts in pixel_history.items():
        if len(pts) >= 2:
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            span_x = max(xs) - min(xs)
            span_y = max(ys) - min(ys)
            path_px = sum(
                math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1])
                for i in range(1, len(pts))
            )
            pixel_motion_summary[label] = {
                "spanPixels": [round(span_x, 2), round(span_y, 2)],
                "diagonalSpanPixels": round(math.hypot(span_x, span_y), 2),
                "totalPathPixels": round(path_px, 2),
            }

    return {
        "camera": cam_transform,
        "resolution": [width, height],
        "frames": frame_entries,
        "pixelMotionSummary": pixel_motion_summary,
    }


def _write_trajectory_svg(destination, width, height, target_reports):
    """将多目标的二维屏幕轨迹导出为带帧号与异常高亮的 SVG 辅助诊断图。"""
    palette = ["#ff595e", "#1982c4", "#8ac926", "#ffca3a", "#6a4c93", "#ff924c"]
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#141820"/>',
        '<text x="20" y="32" fill="#cdd6f4" font-family="monospace" font-size="16">Maya Codex Bridge - 屏幕空间逐帧运动轨迹诊断（仅辅助排障，不替代连续播放审片）</text>',
    ]
    for idx, report in enumerate(target_reports):
        color = palette[idx % len(palette)]
        screen_pts = [s["pixel"] for s in report.get("samples", []) if s.get("pixel") is not None]
        if len(screen_pts) >= 2:
            poly = " ".join(f"{p[0]:.1f},{p[1]:.1f}" for p in screen_pts)
            lines.append(f'<polyline fill="none" stroke="{color}" stroke-width="2.2" points="{poly}"/>')
        spike_frames = {item["frame"] for item in report.get("velocitySpikes", [])}
        for sample in report.get("samples", []):
            px = sample.get("pixel")
            if px is None:
                continue
            radius = 5.5 if sample["frame"] in spike_frames else 2.5
            fill = "#ff0055" if sample["frame"] in spike_frames else color
            lines.append(f'<circle cx="{px[0]:.1f}" cy="{px[1]:.1f}" r="{radius}" fill="{fill}"/>')
        lines.append(
            f'<text x="20" y="{60 + idx * 22}" fill="{color}" font-family="monospace" font-size="14">● {report["label"]}</text>'
        )
    lines.append("</svg>\n")
    destination.write_text("\n".join(lines), encoding="utf-8")


def _analyze_motion_trajectories(payload):
    """逐帧强制刷新 DG 采样多个追踪点的空间弧线、速度尖峰、方向突变、保持段画圆、支撑脚滑移、循环连续性与四元数跨半球翻转。"""
    targets = payload.get("targets")
    if not isinstance(targets, list) or not 1 <= len(targets) <= 64:
        raise BridgeError("targets 必须包含 1 到 64 个追踪目标。")
    frame_start = _finite_number(payload.get("frame_start"), "frame_start")
    frame_end = _finite_number(payload.get("frame_end"), "frame_end")
    if frame_start >= frame_end:
        raise BridgeError("frame_start 必须小于 frame_end。")
    step = _finite_number(payload.get("step", 1.0), "step", minimum=0.1, maximum=30.0)
    sample_count = int(math.floor((frame_end - frame_start) / step)) + 1
    if sample_count > 600:
        raise BridgeError(f"单次轨迹采样帧数超过安全上限 600（当前请求 {sample_count} 帧）。")
    frames = [round(frame_start + idx * step, 5) for idx in range(sample_count)]
    if abs(frames[-1] - frame_end) > 1e-4:
        frames.append(frame_end)

    camera_val = payload.get("camera")
    cam_transform = cam_shape = None
    if camera_val is not None:
        cam_transform, cam_shape = _resolve_camera(camera_val)
    width = payload.get("width", 1920)
    height = payload.get("height", 1080)
    if not isinstance(width, int) or isinstance(width, bool) or not 64 <= width <= 8192:
        raise BridgeError("width 必须是 64 到 8192 的整数。")
    if not isinstance(height, int) or isinstance(height, bool) or not 64 <= height <= 8192:
        raise BridgeError("height 必须是 64 到 8192 的整数。")

    check_cycle = payload.get("check_cycle", False)
    include_samples = payload.get("include_samples", True)
    if not isinstance(check_cycle, bool) or not isinstance(include_samples, bool):
        raise BridgeError("check_cycle 与 include_samples 必须是布尔值。")

    svg_dest = None
    if payload.get("export_svg_filename") is not None:
        if cam_transform is None:
            raise BridgeError("导出屏幕轨迹 SVG (export_svg_filename) 时必须指定 camera。")
        svg_dest = _safe_subdir_destination("previews", payload["export_svg_filename"], ".svg")
        if svg_dest.exists():
            raise BridgeError(f"轨迹 SVG 已存在，Bridge 不会覆盖：{svg_dest}")

    raw_tracks = {idx: [] for idx in range(len(targets))}
    with _without_undo_and_restore_time(frames[0]):
        for frame in frames:
            if hasattr(cmds, "currentTime"):
                cmds.currentTime(frame, edit=True, update=True)
            cam_inv = None
            cam_params = None
            if cam_transform is not None:
                cam_inv = _matrix_values(
                    cmds.getAttr(f"{cam_transform}.worldInverseMatrix[0]"),
                    f"{cam_transform}.worldInverseMatrix[0]",
                )
                cam_params = _read_camera_params(cam_shape)
            for idx, spec in enumerate(targets):
                label, world_pt, world_quat, local_quat = _evaluate_tracked_point_spec(spec, idx)
                px = None
                if cam_inv is not None:
                    proj = _project_world_point(world_pt, cam_inv, cam_params, width, height)
                    px = proj["pixel"]
                raw_tracks[idx].append({
                    "frame": frame,
                    "label": label,
                    "world": world_pt,
                    "pixel": px,
                    "worldQuat": world_quat,
                    "localQuat": local_quat,
                })

    reports = []
    for idx, spec in enumerate(targets):
        samples = raw_tracks[idx]
        label = samples[0]["label"]
        speeds = []
        displacements = []
        for s_i in range(1, len(samples)):
            p0 = samples[s_i - 1]["world"]
            p1 = samples[s_i]["world"]
            vec = [p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]]
            dist = math.sqrt(vec[0] * vec[0] + vec[1] * vec[1] + vec[2] * vec[2])
            speeds.append(dist)
            displacements.append(vec)

        moving_speeds = [sp for sp in speeds if sp > 1e-4]
        median_speed = statistics.median(moving_speeds) if moving_speeds else 0.0
        spike_threshold = max(median_speed * 2.5, 1e-3) if median_speed > 0.0 else float("inf")

        velocity_spikes = []
        direction_reversals = []
        for s_i, sp in enumerate(speeds):
            if sp > spike_threshold and len(moving_speeds) >= 3:
                velocity_spikes.append({
                    "frame": samples[s_i + 1]["frame"],
                    "stepDistance": round(sp, 5),
                    "ratioToMedian": round(sp / max(median_speed, 1e-8), 2),
                })
            if s_i >= 1 and speeds[s_i - 1] > 1e-4 and sp > 1e-4:
                v_prev = displacements[s_i - 1]
                v_curr = displacements[s_i]
                cos_val = (v_prev[0] * v_curr[0] + v_prev[1] * v_curr[1] + v_prev[2] * v_curr[2]) / (speeds[s_i - 1] * sp)
                cos_val = min(1.0, max(-1.0, cos_val))
                turn_deg = math.degrees(math.acos(cos_val))
                if turn_deg >= 120.0:
                    direction_reversals.append({
                        "frame": samples[s_i]["frame"],
                        "turnAngleDeg": round(turn_deg, 2),
                    })

        # 检测保持段过冲“画小圆”：6 帧滑窗内首尾净位移极小，但内部累计路径长度 > 3.2 倍净位移且存在可感知晃动
        hold_micro_circles = []
        win = 6
        if len(samples) > win:
            for start_i in range(0, len(samples) - win):
                sub = samples[start_i:start_i + win + 1]
                net_disp = _dist3(sub[0]["world"], sub[-1]["world"])
                sub_path = sum(_dist3(sub[k - 1]["world"], sub[k]["world"]) for k in range(1, len(sub)))
                if sub_path > 0.02 and sub_path > max(net_disp * 3.2, net_disp + 0.015):
                    center = [
                        sum(item["world"][axis] for item in sub) / len(sub)
                        for axis in range(3)
                    ]
                    radius = max(_dist3(item["world"], center) for item in sub)
                    hold_micro_circles.append({
                        "frameRange": [sub[0]["frame"], sub[-1]["frame"]],
                        "pathLength": round(sub_path, 5),
                        "netDisplacement": round(net_disp, 5),
                        "wobbleRadius": round(radius, 5),
                    })

        # 支撑期接触点滑移检查（如支撑脚掌接触区间）
        contact_reports = []
        for c_range in spec.get("contact_ranges") or []:
            if not isinstance(c_range, list) or len(c_range) != 2:
                raise BridgeError(f"{label} 的 contact_ranges 项必须是 [start, end] 数组。")
            c_start = _finite_number(c_range[0], "contact_start")
            c_end = _finite_number(c_range[1], "contact_end")
            c_samples = [s for s in samples if c_start - 1e-5 <= s["frame"] <= c_end + 1e-5]
            if c_samples:
                anchor = c_samples[0]["world"]
                max_drift = max(_dist3(s["world"], anchor) for s in c_samples)
                max_vertical_delta = max(abs(s["world"][1] - anchor[1]) for s in c_samples)
                worst_frame = max(c_samples, key=lambda s: _dist3(s["world"], anchor))["frame"]
                contact_reports.append({
                    "frameRange": [c_start, c_end],
                    "anchorWorld": [round(v, 5) for v in anchor],
                    "maxDriftDistance": round(max_drift, 5),
                    "maxVerticalDelta": round(max_vertical_delta, 5),
                    "worstFrame": worst_frame,
                })

        # 四元数半球翻转（dot < 0）与单帧大角度翻转检查
        quat_flips = []
        if samples[0]["localQuat"] is not None:
            for s_i in range(1, len(samples)):
                q_prev = samples[s_i - 1]["localQuat"]
                q_curr = samples[s_i]["localQuat"]
                dot_val = _quat_dot(q_prev, q_curr)
                ang_deg = _quat_angle_deg(q_prev, q_curr)
                if dot_val < -1e-4 or ang_deg > 90.0:
                    quat_flips.append({
                        "frame": samples[s_i]["frame"],
                        "quaternionDot": round(dot_val, 5),
                        "hemisphereFlip": dot_val < -1e-4,
                        "angularStepDeg": round(ang_deg, 2),
                    })

        cycle_report = None
        if check_cycle and len(samples) >= 3:
            pos_delta = _dist3(samples[0]["world"], samples[-1]["world"])
            v_start = displacements[0]
            v_end = displacements[-1]
            vel_delta = _dist3(v_start, v_end)
            rot_delta_deg = (
                _quat_angle_deg(samples[0]["localQuat"], samples[-1]["localQuat"])
                if samples[0]["localQuat"] is not None
                else 0.0
            )
            duplicate_stall = (pos_delta < 1e-4 and rot_delta_deg < 0.05 and (speeds[0] > 1e-3 or speeds[-1] > 1e-3))
            cycle_report = {
                "positionDelta": round(pos_delta, 5),
                "velocityVectorDelta": round(vel_delta, 5),
                "rotationDeltaDeg": round(rot_delta_deg, 3),
                "duplicateBoundaryFrameWarning": duplicate_stall,
                "note": "若引擎按首尾闭环循环播放且首尾帧完全相同，循环交界处会多停一拍；请按目标引擎切片规范确认是否裁掉尾重复帧。" if duplicate_stall else "首尾无静态重复帧或整体处于静止保持。",
            }

        entry_report = {
            "label": label,
            "sampleCount": len(samples),
            "totalPathLength": round(sum(speeds), 5),
            "medianStepSpeed": round(median_speed, 5),
            "velocitySpikes": velocity_spikes,
            "directionReversals": direction_reversals,
            "holdMicroCircles": hold_micro_circles[:12],
            "contactDrift": contact_reports,
            "quaternionContinuityIssues": quat_flips,
            "cycleReport": cycle_report,
        }
        if include_samples:
            entry_report["samples"] = [
                {
                    "frame": s["frame"],
                    "world": [round(v, 5) for v in s["world"]],
                    "pixel": s["pixel"],
                }
                for s in samples
            ]
        else:
            entry_report["_internal_samples"] = samples
        reports.append(entry_report)

    if svg_dest is not None:
        svg_input = [
            {"label": r["label"], "samples": r.get("samples") or r.get("_internal_samples", []), "velocitySpikes": r["velocitySpikes"]}
            for r in reports
        ]
        _write_trajectory_svg(svg_dest, width, height, svg_input)

    for r in reports:
        r.pop("_internal_samples", None)

    result = {
        "frameRange": [frame_start, frame_end],
        "step": step,
        "targets": reports,
    }
    if svg_dest is not None:
        result["exportedTrajectorySvg"] = str(svg_dest)
    return result


def _closest_point_on_triangle(p, a, b, c):
    """纯 Python 精确计算三维点 p 到三角形 (a, b, c) 的最近点与外法线，作为离线测试与小网格兜底加速。"""
    ab = [b[0] - a[0], b[1] - a[1], b[2] - a[2]]
    ac = [c[0] - a[0], c[1] - a[1], c[2] - a[2]]
    normal = [
        ab[1] * ac[2] - ab[2] * ac[1],
        ab[2] * ac[0] - ab[0] * ac[2],
        ab[0] * ac[1] - ab[1] * ac[0],
    ]
    n_len = math.sqrt(normal[0] * normal[0] + normal[1] * normal[1] + normal[2] * normal[2])
    unit_n = [normal[0] / n_len, normal[1] / n_len, normal[2] / n_len] if n_len > 1e-12 else [0.0, 1.0, 0.0]

    ap = [p[0] - a[0], p[1] - a[1], p[2] - a[2]]
    d1 = ab[0] * ap[0] + ab[1] * ap[1] + ab[2] * ap[2]
    d2 = ac[0] * ap[0] + ac[1] * ap[1] + ac[2] * ap[2]
    if d1 <= 0.0 and d2 <= 0.0:
        return a, unit_n

    bp = [p[0] - b[0], p[1] - b[1], p[2] - b[2]]
    d3 = ab[0] * bp[0] + ab[1] * bp[1] + ab[2] * bp[2]
    d4 = ac[0] * bp[0] + ac[1] * bp[1] + ac[2] * bp[2]
    if d3 >= 0.0 and d4 <= d3:
        return b, unit_n

    vc = d1 * d4 - d3 * d2
    if vc <= 0.0 and d1 >= 0.0 and d3 <= 0.0:
        v = d1 / max(d1 - d3, 1e-12)
        return [a[0] + v * ab[0], a[1] + v * ab[1], a[2] + v * ab[2]], unit_n

    cp = [p[0] - c[0], p[1] - c[1], p[2] - c[2]]
    d5 = ab[0] * cp[0] + ab[1] * cp[1] + ab[2] * cp[2]
    d6 = ac[0] * cp[0] + ac[1] * cp[1] + ac[2] * cp[2]
    if d6 >= 0.0 and d5 <= d6:
        return c, unit_n

    vb = d5 * d2 - d1 * d6
    if vb <= 0.0 and d2 >= 0.0 and d6 <= 0.0:
        w = d2 / max(d2 - d6, 1e-12)
        return [a[0] + w * ac[0], a[1] + w * ac[1], a[2] + w * ac[2]], unit_n

    va = d3 * d6 - d5 * d4
    if va <= 0.0 and (d4 - d3) >= 0.0 and (d5 - d6) >= 0.0:
        w = (d4 - d3) / max((d4 - d3) + (d5 - d6), 1e-12)
        return [b[0] + w * (c[0] - b[0]), b[1] + w * (c[1] - b[1]), b[2] + w * (c[2] - b[2])], unit_n

    denom = 1.0 / max(va + vb + vc, 1e-12)
    v = vb * denom
    w = vc * denom
    return [a[0] + ab[0] * v + ac[0] * w, a[1] + ab[1] * v + ac[1] * w, a[2] + ab[2] * v + ac[2] * w], unit_n


def _evaluate_mesh_clearance_single_frame(mesh_a, mesh_b, vertex_indices_a, region_bounds):
    """在当前已刷新帧下计算变形网格 mesh_a 顶点到 mesh_b 表面的最小间隙与穿模深度。"""
    fn_a = _mesh_function(mesh_a)
    fn_b = _mesh_function(mesh_b)
    pts_a = fn_a.getPoints(om2.MSpace.kWorld)
    if vertex_indices_a is not None:
        selected_indices = vertex_indices_a
    else:
        selected_indices = list(range(len(pts_a)))
    if len(selected_indices) > 25000:
        raise BridgeError(f"单帧留缝检查顶点数超过安全上限 25000（当前 {len(selected_indices)}），请提供 vertex_indices_a 或 region_bounds 聚焦握持/接触区域。")

    use_intersector = hasattr(om2, "MMeshIntersector") and hasattr(om2, "MSelectionList")
    intersector = None
    b_world_mat = None
    b_world_inv = None
    triangles_b = None

    if use_intersector:
        try:
            sel = om2.MSelectionList()
            sel.add(mesh_b)
            dag_b = sel.getDagPath(0)
            if dag_b.node().hasFn(om2.MFn.kTransform):
                dag_b.extendToShape()
            b_world_mat = dag_b.inclusiveMatrix()
            b_world_inv = dag_b.inclusiveMatrixInverse()
            intersector = om2.MMeshIntersector()
            intersector.create(dag_b.node(), b_world_mat)
        except Exception:
            intersector = None

    if intersector is None:
        pts_b = [[float(p.x), float(p.y), float(p.z)] for p in fn_b.getPoints(om2.MSpace.kWorld)]
        counts_b, connects_b = fn_b.getVertices()
        triangles_b = []
        cursor = 0
        for count in counts_b:
            cnt = int(count)
            face_ids = [int(connects_b[cursor + k]) for k in range(cnt)]
            cursor += cnt
            for k in range(1, cnt - 1):
                triangles_b.append((pts_b[face_ids[0]], pts_b[face_ids[k]], pts_b[face_ids[k + 1]]))

    min_signed_distance = float("inf")
    min_unsigned_distance = float("inf")
    penetration_count = 0
    max_penetration_depth = 0.0
    closest_pair = None
    tested_count = 0

    for v_idx in selected_indices:
        if v_idx < 0 or v_idx >= len(pts_a):
            raise BridgeError(f"vertex_indices_a 包含越界顶点索引：{v_idx}")
        pa_raw = pts_a[v_idx]
        pa = [float(pa_raw.x), float(pa_raw.y), float(pa_raw.z)]
        if region_bounds is not None:
            b_min, b_max = region_bounds
            if not (b_min[0] <= pa[0] <= b_max[0] and b_min[1] <= pa[1] <= b_max[1] and b_min[2] <= pa[2] <= b_max[2]):
                continue
        tested_count += 1

        if intersector is not None:
            local_pt = om2.MPoint(pa[0], pa[1], pa[2]) * b_world_inv
            on_mesh = intersector.getClosestPoint(local_pt)
            cp_world = om2.MPoint(on_mesh.point) * b_world_mat
            n_world = (om2.MVector(on_mesh.normal) * b_world_mat).normal()
            cp = [float(cp_world.x), float(cp_world.y), float(cp_world.z)]
            normal = [float(n_world.x), float(n_world.y), float(n_world.z)]
        else:
            best_dist = float("inf")
            cp = pa
            normal = [0.0, 1.0, 0.0]
            for tri_a, tri_b, tri_c in triangles_b:
                cand_cp, cand_n = _closest_point_on_triangle(pa, tri_a, tri_b, tri_c)
                d = _dist3(pa, cand_cp)
                if d < best_dist:
                    best_dist = d
                    cp = cand_cp
                    normal = cand_n

        diff = [pa[0] - cp[0], pa[1] - cp[1], pa[2] - cp[2]]
        unsigned_d = math.sqrt(diff[0] * diff[0] + diff[1] * diff[1] + diff[2] * diff[2])
        dot_n = diff[0] * normal[0] + diff[1] * normal[1] + diff[2] * normal[2]
        signed_d = unsigned_d if dot_n >= 0.0 else -unsigned_d

        if signed_d < -1e-4:
            penetration_count += 1
            max_penetration_depth = max(max_penetration_depth, -signed_d)
        if signed_d < min_signed_distance:
            min_signed_distance = signed_d
            closest_pair = {
                "vertexIndexA": v_idx,
                "pointOnA": [round(v, 5) for v in pa],
                "closestPointOnB": [round(v, 5) for v in cp],
                "signedDistance": round(signed_d, 5),
            }
        min_unsigned_distance = min(min_unsigned_distance, unsigned_d)

    return {
        "testedVertices": tested_count,
        "minSignedClearance": round(min_signed_distance, 5) if tested_count else None,
        "minSurfaceDistance": round(min_unsigned_distance, 5) if tested_count else None,
        "penetrationVertexCount": penetration_count,
        "maxPenetrationDepth": round(max_penetration_depth, 5),
        "closestPair": closest_pair,
    }


def _check_mesh_clearance(payload):
    """跨帧刷新 DG 检测两个变形蒙皮/道具网格（例如教学棒与手指/手掌/头肩）之间的最小表面留缝与穿插深度。"""
    mesh_a = _mesh_transform(payload.get("mesh_a"), "mesh_a")
    mesh_b = _mesh_transform(payload.get("mesh_b"), "mesh_b")
    if mesh_a == mesh_b:
        raise BridgeError("mesh_a 与 mesh_b 不能是同一个网格。")
    raw_frames = payload.get("frames")
    if raw_frames is None:
        frames = [float(cmds.currentTime(query=True))]
    else:
        if not isinstance(raw_frames, list) or not 1 <= len(raw_frames) <= 120:
            raise BridgeError("frames 必须是包含 1 到 120 个帧号的数组。")
        frames = [_finite_number(f, "frame") for f in raw_frames]

    v_indices = payload.get("vertex_indices_a")
    if v_indices is not None:
        if not isinstance(v_indices, list) or not v_indices or any(not isinstance(i, int) or isinstance(i, bool) or i < 0 for i in v_indices):
            raise BridgeError("vertex_indices_a 必须是非负整数数组。")

    region_bounds = None
    if payload.get("region_min") is not None or payload.get("region_max") is not None:
        r_min = _number_vector(payload.get("region_min"), "region_min")
        r_max = _number_vector(payload.get("region_max"), "region_max")
        if any(r_min[i] > r_max[i] for i in range(3)):
            raise BridgeError("region_min 每一轴都不能大于 region_max。")
        region_bounds = (r_min, r_max)

    frame_reports = []
    with _without_undo_and_restore_time(frames[0]):
        for frame in frames:
            if hasattr(cmds, "currentTime"):
                cmds.currentTime(frame, edit=True, update=True)
            rep = _evaluate_mesh_clearance_single_frame(mesh_a, mesh_b, v_indices, region_bounds)
            rep["frame"] = frame
            frame_reports.append(rep)

    any_penetration = any(r["penetrationVertexCount"] > 0 for r in frame_reports)
    return {
        "meshA": mesh_a,
        "meshB": mesh_b,
        "hasPenetration": any_penetration,
        "frames": frame_reports,
    }


def _snapshot_animation(payload):
    """将指定控制器/骨骼的全部可动画通道值与完整动画曲线无损备份到 export_root/snapshots/（不覆盖已有快照），用于副本安全迭代。"""
    destination = _safe_subdir_destination("snapshots", payload.get("filename"), ".anim.json")
    if destination.exists():
        raise BridgeError(f"动画快照已存在，Bridge 不会覆盖：{destination}")
    if payload.get("objects") is not None:
        objects = _resolve_target_objects(payload, allow_selection=False)
    elif payload.get("root") is not None:
        listed = _list_rig_controls({"root": payload["root"], "limit": 1000})
        objects = [item["node"] for item in listed["controls"]]
        if not objects:
            raise BridgeError("指定 root 下未找到任何控制器或骨骼。")
    else:
        objects = _resolve_target_objects(payload, allow_selection=True)

    snapshot_objects = {}
    total_curves = 0
    total_keys = 0
    for obj in objects:
        keyable = cmds.listAttr(obj, keyable=True) or []
        attr_records = {}
        for attr in keyable:
            plug = f"{obj}.{attr}"
            if not cmds.objExists(plug):
                continue
            try:
                static_val = cmds.getAttr(plug)
            except Exception:
                continue
            if isinstance(static_val, list):
                continue
            curves = _connected_anim_curves(obj, attr)
            curve_data = None
            if len(curves) == 1:
                curve_data = _read_single_anim_curve(curves[0])
                total_curves += 1
                total_keys += curve_data["keyCount"]
            attr_records[attr] = {
                "staticValue": static_val,
                "curve": curve_data,
            }
        snapshot_objects[obj] = attr_records

    time_meta = _get_time_info({})
    bundle = {
        "schemaVersion": "maya-codex-bridge-anim-snapshot/1.0",
        "bridgeVersion": PLUGIN_VERSION,
        "timeInfo": time_meta,
        "objects": snapshot_objects,
    }
    destination.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "snapshot": str(destination),
        "objectCount": len(snapshot_objects),
        "curveCount": total_curves,
        "keyframeCount": total_keys,
    }


def _diff_or_restore_animation(payload):
    """对比当前动画与历史快照（验证未授权修改的已通过片段零污染），或一键无损恢复快照数据。"""
    mode = payload.get("mode", "diff")
    if mode not in ("diff", "restore"):
        raise BridgeError("mode 只能是 'diff' 或 'restore'。")
    snapshot_path = _safe_subdir_destination("snapshots", payload.get("filename"), ".anim.json")
    if not snapshot_path.is_file():
        raise BridgeError(f"找不到指定的动画快照文件：{snapshot_path}")
    bundle = json.loads(snapshot_path.read_text(encoding="utf-8"))
    if bundle.get("schemaVersion") != "maya-codex-bridge-anim-snapshot/1.0":
        raise BridgeError("动画快照版本不受支持。")
    saved_objects = bundle.get("objects") or {}

    filter_objects = None
    if payload.get("objects") is not None:
        filter_objects = set(_resolve_target_objects(payload, allow_selection=False))

    tolerance = _finite_number(payload.get("tolerance", 1e-4), "tolerance", minimum=1e-8, maximum=1.0)
    protected_ranges = payload.get("protected_frame_ranges") or []
    if not isinstance(protected_ranges, list):
        raise BridgeError("protected_frame_ranges 必须是 [[start, end], ...] 数组。")
    parsed_ranges = []
    for item in protected_ranges:
        if not isinstance(item, list) or len(item) != 2:
            raise BridgeError("protected_frame_ranges 中每一项都必须是 [start, end]。")
        r0 = _finite_number(item[0], "range_start")
        r1 = _finite_number(item[1], "range_end")
        if r0 > r1:
            raise BridgeError("protected_frame_ranges 要求 start <= end。")
        parsed_ranges.append((r0, r1))

    if mode == "diff":
        differences = []
        protected_violations = []
        for obj, attrs in saved_objects.items():
            if filter_objects is not None and obj not in filter_objects:
                continue
            if not cmds.objExists(obj):
                differences.append({"object": obj, "issue": "对象在当前场景中已不存在"})
                continue
            for attr, record in attrs.items():
                plug = f"{obj}.{attr}"
                if not cmds.objExists(plug):
                    continue
                saved_curve = record.get("curve")
                curr_curves = _connected_anim_curves(obj, attr)
                curr_curve = _read_single_anim_curve(curr_curves[0]) if len(curr_curves) == 1 else None
                if saved_curve is None and curr_curve is None:
                    curr_val = cmds.getAttr(plug)
                    if isinstance(curr_val, (int, float)) and isinstance(record["staticValue"], (int, float)):
                        if abs(float(curr_val) - float(record["staticValue"])) > tolerance:
                            diff_entry = {"plug": plug, "kind": "staticValueChanged", "saved": record["staticValue"], "current": curr_val}
                            differences.append(diff_entry)
                            if parsed_ranges:
                                protected_violations.append(diff_entry)
                    continue
                saved_keys = {round(k["time"], 4): k for k in (saved_curve["keys"] if saved_curve else [])}
                curr_keys = {round(k["time"], 4): k for k in (curr_curve["keys"] if curr_curve else [])}
                all_times = sorted(set(saved_keys) | set(curr_keys))
                changed_times = []
                for t_key in all_times:
                    sk = saved_keys.get(t_key)
                    ck = curr_keys.get(t_key)
                    is_changed = (
                        sk is None
                        or ck is None
                        or abs(float(sk["value"]) - float(ck["value"])) > tolerance
                        or sk.get("inTangentType") != ck.get("inTangentType")
                        or sk.get("outTangentType") != ck.get("outTangentType")
                    )
                    if is_changed:
                        changed_times.append(t_key)
                        if any(r0 - 1e-5 <= t_key <= r1 + 1e-5 for r0, r1 in parsed_ranges):
                            protected_violations.append({
                                "plug": plug,
                                "frame": t_key,
                                "savedKey": sk,
                                "currentKey": ck,
                            })
                if changed_times:
                    differences.append({"plug": plug, "kind": "keyframesChanged", "changedFrames": changed_times})
        return {
            "mode": "diff",
            "snapshot": str(snapshot_path),
            "differenceCount": len(differences),
            "differences": differences,
            "protectedRangesClean": len(protected_violations) == 0,
            "protectedViolations": protected_violations,
        }

    # mode == "restore"：在单个原子 Undo Chunk 中按快照无损还原曲线与静态通道值
    restored_plugs = []
    with _atomic_undo_chunk("MayaCodexBridgeRestoreAnimation") as state:
        state["mutated"] = True
        for obj, attrs in saved_objects.items():
            if filter_objects is not None and obj not in filter_objects:
                continue
            if not cmds.objExists(obj):
                continue
            for attr, record in attrs.items():
                try:
                    plug = _validate_writable_plug(obj, attr)
                except BridgeError:
                    continue
                saved_curve = record.get("curve")
                if parsed_ranges:
                    # 仅恢复指定保护帧区间内的关键帧
                    for r0, r1 in parsed_ranges:
                        cmds.cutKey(plug, time=(r0, r1), clear=True)
                        if saved_curve:
                            for key in saved_curve["keys"]:
                                if r0 - 1e-5 <= key["time"] <= r1 + 1e-5:
                                    cmds.setKeyframe(obj, attribute=attr, time=(key["time"], key["time"]), value=key["value"])
                                    cmds.keyTangent(
                                        plug,
                                        edit=True,
                                        time=(key["time"], key["time"]),
                                        inTangentType=key["inTangentType"] or "auto",
                                        outTangentType=key["outTangentType"] or "auto",
                                    )
                else:
                    cmds.cutKey(plug, clear=True)
                    if saved_curve and saved_curve["keys"]:
                        for key in saved_curve["keys"]:
                            cmds.setKeyframe(obj, attribute=attr, time=(key["time"], key["time"]), value=key["value"])
                        curves = _connected_anim_curves(obj, attr)
                        if curves:
                            cnode = curves[0]
                            cmds.keyTangent(cnode, edit=True, weightedTangents=bool(saved_curve.get("weightedTangents")))
                            for key in saved_curve["keys"]:
                                t_pair = (key["time"], key["time"])
                                cmds.keyTangent(cnode, edit=True, time=t_pair, lock=False)
                                kt_args = {"edit": True, "time": t_pair}
                                if key.get("inTangentType"):
                                    kt_args["inTangentType"] = key["inTangentType"]
                                if key.get("outTangentType"):
                                    kt_args["outTangentType"] = key["outTangentType"]
                                cmds.keyTangent(cnode, **kt_args)
                                if key.get("inTangentType") == "fixed" or key.get("outTangentType") == "fixed":
                                    cmds.keyTangent(
                                        cnode,
                                        edit=True,
                                        time=t_pair,
                                        inAngle=key.get("inAngle", 0.0),
                                        outAngle=key.get("outAngle", 0.0),
                                        inWeight=key.get("inWeight", 1.0),
                                        outWeight=key.get("outWeight", 1.0),
                                    )
                                cmds.keyTangent(cnode, edit=True, time=t_pair, lock=bool(key.get("lock", True)))
                            if saved_curve.get("preInfinity") in VALID_INFINITY_TYPES:
                                cmds.setInfinity(cnode, preInfinite=saved_curve["preInfinity"])
                            if saved_curve.get("postInfinity") in VALID_INFINITY_TYPES:
                                cmds.setInfinity(cnode, postInfinite=saved_curve["postInfinity"])
                    else:
                        cmds.setAttr(plug, record["staticValue"])
                restored_plugs.append(plug)
        if hasattr(cmds, "currentTime"):
            cmds.currentTime(float(cmds.currentTime(query=True)), edit=True, update=True)
    return {
        "mode": "restore",
        "snapshot": str(snapshot_path),
        "restoredPlugCount": len(restored_plugs),
    }


REVIEW_VIEW_ANGLES = {
    "front": (0.0, 4.0),
    "right_side": (90.0, 4.0),
    "side": (90.0, 4.0),
    "left_side": (-90.0, 4.0),
    "back": (180.0, 4.0),
    "top": (0.0, 88.0),
    "three_quarter": (36.0, 14.0),
    "oblique_side": (66.0, 10.0),
}


def _compute_focus_bounds(focus_objects):
    """计算一组目标对象（或场景全部可见网格）的联合世界包围盒，用于自动构建临时审片机位。"""
    targets = []
    if focus_objects:
        targets = [_existing_transform(item, "focus_objects") for item in focus_objects]
    else:
        selected = cmds.ls(selection=True, long=True) or []
        if selected:
            targets = selected
        else:
            for shape in cmds.ls(type="mesh", long=True, noIntermediate=True) or []:
                parents = cmds.listRelatives(shape, parent=True, fullPath=True) or []
                if parents:
                    targets.append(parents[0])
    if not targets:
        return [0.0, 90.0, 0.0], 120.0
    raw = cmds.exactWorldBoundingBox(*targets)
    center = [(raw[0] + raw[3]) * 0.5, (raw[1] + raw[4]) * 0.5, (raw[2] + raw[5]) * 0.5]
    radius = max(math.hypot(raw[3] - raw[0], math.hypot(raw[4] - raw[1], raw[5] - raw[2])) * 0.5, 5.0)
    return center, radius


@contextmanager
def _temporary_viewport_camera_context(camera_name, review_view, focus_objects, show_nurbs_curves, show_joints, show_wireframe):
    """在视口面板临时切换至目标相机或自动生成的非破坏性侧视/斜侧视审查机位，拍屏完成后无痕还原并销毁临时相机。"""
    temp_cam_transform = None
    active_panel = None
    prev_cam = None
    prev_editor_flags = {}

    if review_view is not None:
        if review_view not in REVIEW_VIEW_ANGLES:
            raise BridgeError(f"review_view 必须是 {sorted(REVIEW_VIEW_ANGLES)} 之一。")
        azim_deg, elev_deg = REVIEW_VIEW_ANGLES[review_view]
        center, radius = _compute_focus_bounds(focus_objects)
        created = cmds.camera(name="__maya_bridge_review_cam__", focalLength=50.0)
        temp_cam_transform = _long_node_name(created[0])
        fov_rad = math.radians(26.0)
        dist = (radius / math.sin(fov_rad * 0.5)) * 1.18
        azim = math.radians(azim_deg)
        elev = math.radians(elev_deg)
        cam_pos = [
            center[0] + dist * math.cos(elev) * math.sin(azim),
            center[1] + dist * math.sin(elev),
            center[2] + dist * math.cos(elev) * math.cos(azim),
        ]
        cmds.setAttr(f"{temp_cam_transform}.translate", *cam_pos, type="double3")
        cmds.setAttr(f"{temp_cam_transform}.rotate", -elev_deg, azim_deg, 0.0, type="double3")
        target_cam = temp_cam_transform
    else:
        target_cam, _cam_shape = _resolve_camera(camera_name or "persp")

    # 查找可用 modelPanel 以绑定拍屏机位与显示过滤开关
    if hasattr(cmds, "getPanel"):
        vis_panels = cmds.getPanel(visiblePanels=True) or []
        model_panels = set(cmds.getPanel(type="modelPanel") or [])
        for panel in vis_panels:
            if panel in model_panels:
                active_panel = panel
                break
        if active_panel is None and model_panels:
            active_panel = sorted(model_panels)[0]

    try:
        if active_panel and hasattr(cmds, "modelPanel") and hasattr(cmds, "modelEditor"):
            try:
                prev_cam = cmds.modelPanel(active_panel, query=True, camera=True)
                for flag in ("nurbsCurves", "joints", "wireframeOnShaded", "cameras", "locators", "displayLights"):
                    prev_editor_flags[flag] = cmds.modelEditor(active_panel, query=True, **{flag: True})
                if hasattr(cmds, "lookThru"):
                    cmds.lookThru(active_panel, target_cam)
                else:
                    cmds.modelPanel(active_panel, edit=True, camera=target_cam)
                cmds.modelEditor(
                    active_panel,
                    edit=True,
                    displayAppearance="smoothShaded",
                    displayTextures=True,
                    displayLights="default",
                    nurbsCurves=show_nurbs_curves,
                    joints=show_joints,
                    wireframeOnShaded=show_wireframe,
                    cameras=False,
                    locators=False,
                )
                if hasattr(cmds, "refresh"):
                    cmds.refresh(currentView=True, force=True)
            except Exception:
                pass
        yield target_cam, active_panel
    finally:
        if active_panel and prev_cam and hasattr(cmds, "modelEditor"):
            try:
                if hasattr(cmds, "lookThru"):
                    cmds.lookThru(active_panel, prev_cam)
                else:
                    cmds.modelPanel(active_panel, edit=True, camera=prev_cam)
                if prev_editor_flags:
                    cmds.modelEditor(active_panel, edit=True, **prev_editor_flags)
            except Exception:
                pass
        if temp_cam_transform and cmds.objExists(temp_cam_transform):
            try:
                cmds.delete(temp_cam_transform)
            except Exception:
                pass


def _png_is_all_black(png_path):
    """使用标准库快速检测 PNG 的 IDAT 解压扫描线是否全为纯黑像素（用于捕获 macOS Metal 后台离屏 FBO 黑屏问题）。"""
    try:
        raw = Path(png_path).read_bytes()
        if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return False
        pos = 8
        idat_chunks = []
        while pos + 8 <= len(raw):
            length = int.from_bytes(raw[pos:pos + 4], "big")
            tag = raw[pos + 4:pos + 8]
            chunk_data = raw[pos + 8:pos + 8 + length]
            pos += 12 + length
            if tag == b"IDAT":
                idat_chunks.append(chunk_data)
            elif tag == b"IEND":
                break
        if not idat_chunks:
            return False
        decompressed = zlib.decompress(b"".join(idat_chunks))
        return not any(b != 0 for b in decompressed)
    except Exception:
        return False


def _ogs_render_fallback(camera_name, frame_num, width, height, destination):
    """当 macOS Metal 后台 playblast 产出全黑帧时，自动回退使用 Maya Viewport 2.0 硬件渲染器 ogsRender 输出真实画面。"""
    if not hasattr(cmds, "ogsRender"):
        return False
    try:
        rendered = cmds.ogsRender(camera=camera_name, frame=float(frame_num), width=int(width), height=int(height))
        if rendered and Path(rendered).is_file():
            src_img = Path(rendered)
            if src_img.suffix.lower() == ".png":
                shutil.copy2(src_img, destination)
            else:
                subprocess.run(["/usr/bin/sips", "-s", "format", "png", str(src_img), "--out", str(destination)], check=True, capture_output=True, timeout=15)
            try:
                src_img.unlink()
            except OSError:
                pass
            return destination.is_file()
    except Exception:
        return False
    return False


def _capture_viewport(payload):
    """截取单帧视口 PNG 到 export_root/previews/（支持主镜头或自动构图的正/侧/斜侧视非破坏审片机位，含 macOS Metal 黑屏自动修复）。"""
    destination = _safe_subdir_destination("previews", payload.get("filename"), ".png")
    if destination.exists():
        raise BridgeError(f"视口截图已存在，Bridge 不会覆盖：{destination}")
    width = payload.get("width", 1280)
    height = payload.get("height", 720)
    if not isinstance(width, int) or isinstance(width, bool) or not 128 <= width <= 4096:
        raise BridgeError("width 必须是 128 到 4096 的整数。")
    if not isinstance(height, int) or isinstance(height, bool) or not 128 <= height <= 4096:
        raise BridgeError("height 必须是 128 到 4096 的整数。")

    frame = payload.get("frame")
    if frame is not None:
        frame = _finite_number(frame, "frame")
    review_view = payload.get("review_view")
    focus_objects = payload.get("focus_objects")
    if focus_objects is not None and (not isinstance(focus_objects, list) or any(not isinstance(s, str) for s in focus_objects)):
        raise BridgeError("focus_objects 必须是对象名称数组。")

    show_nurbs = bool(payload.get("show_nurbs_curves", False))
    show_joints = bool(payload.get("show_joints", False))
    show_wire = bool(payload.get("show_wireframe", False))
    show_ornaments = bool(payload.get("show_ornaments", False))
    use_offscreen = bool(payload.get("off_screen", sys.platform != "darwin"))
    used_fallback = False

    with _without_undo_and_restore_time(frame):
        capture_frame = float(cmds.currentTime(query=True))
        with _temporary_viewport_camera_context(
            payload.get("camera"),
            review_view,
            focus_objects,
            show_nurbs,
            show_joints,
            show_wire,
        ) as (used_cam, active_panel):
            pb_kwargs = {
                "frame": [capture_frame],
                "format": "image",
                "compression": "png",
                "completeFilename": str(destination),
                "widthHeight": [width, height],
                "percent": 100,
                "quality": 100,
                "viewer": False,
                "showOrnaments": show_ornaments,
                "offScreen": use_offscreen,
                "forceOverwrite": False,
            }
            if active_panel:
                pb_kwargs["editorPanelName"] = active_panel
            cmds.playblast(**pb_kwargs)
            if destination.is_file() and _png_is_all_black(destination):
                used_fallback = _ogs_render_fallback(used_cam, capture_frame, width, height, destination)
    if not destination.is_file():
        raise BridgeError("Maya playblast 未生成预期的视口截图文件。")
    return {
        "exported": str(destination),
        "camera": review_view or payload.get("camera", "persp"),
        "resolvedCamera": used_cam,
        "frame": capture_frame,
        "width": width,
        "height": height,
        "ogsHardwareFallback": used_fallback,
    }


def _find_ffmpeg_binary():
    """查找本机可用的 ffmpeg 可执行文件。"""
    env_bin = os.environ.get("FFMPEG_BINARY")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for candidate in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg", shutil.which("ffmpeg")):
        if candidate and Path(candidate).is_file():
            return str(candidate)
    return None


def _playblast_capture_frames_main_thread(payload):
    """在 Maya 主线程按源帧率逐帧（step=1，零丢帧、零插帧）拍出原始 PNG 序列供编码连续播放视频。"""
    prefix = payload.get("filename_prefix")
    if not isinstance(prefix, str) or not SAFE_NAME.fullmatch(prefix):
        raise BridgeError("filename_prefix 只能使用字母、数字和下划线，且以字母或下划线开头。")

    speeds = payload.get("speeds", [1.0, 0.5])
    if not isinstance(speeds, list) or not 1 <= len(speeds) <= 4:
        raise BridgeError("speeds 必须是包含 1 到 4 个播放倍速（如 [1.0, 0.5]）的数组。")
    parsed_speeds = [_finite_number(s, "speed", minimum=0.1, maximum=4.0) for s in speeds]

    width = payload.get("width", 1280)
    height = payload.get("height", 720)
    if not isinstance(width, int) or isinstance(width, bool) or not 128 <= width <= 4096:
        raise BridgeError("width 必须是 128 到 4096 的整数。")
    if not isinstance(height, int) or isinstance(height, bool) or not 128 <= height <= 4096:
        raise BridgeError("height 必须是 128 到 4096 的整数。")

    time_info = _get_time_info({})
    native_fps = time_info["fps"]
    f_start = int(round(_finite_number(payload.get("frame_start", time_info["playbackMin"]), "frame_start")))
    f_end = int(round(_finite_number(payload.get("frame_end", time_info["playbackMax"]), "frame_end")))
    if f_start >= f_end:
        raise BridgeError("frame_start 必须小于 frame_end。")
    if (f_end - f_start + 1) > 1800:
        raise BridgeError("单次 Playblast 帧数上限为 1800 帧。")

    keep_frames = payload.get("keep_frames", False)
    if not isinstance(keep_frames, bool):
        raise BridgeError("keep_frames 必须是布尔值。")

    ffmpeg_bin = _find_ffmpeg_binary()
    if ffmpeg_bin is None:
        raise BridgeError("未找到本机 ffmpeg，无法封装无插帧源帧率/半速 MP4 审片视频。请确认已安装 /opt/homebrew/bin/ffmpeg。")

    video_targets = []
    for spd in parsed_speeds:
        spd_tag = f"{spd:g}".replace(".", "p") + "x"
        out_mp4 = _safe_subdir_destination("previews", f"{prefix}_{spd_tag}.mp4", ".mp4")
        if out_mp4.exists():
            raise BridgeError(f"Playblast 视频文件已存在，Bridge 不会覆盖：{out_mp4}")
        video_targets.append((spd, out_mp4))

    previews_dir = video_targets[0][1].parent
    frames_dir = Path(tempfile.mkdtemp(prefix=f".pb_{prefix}_", dir=str(previews_dir)))
    base_pattern = frames_dir / "frame"

    review_view = payload.get("review_view")
    focus_objects = payload.get("focus_objects")
    show_nurbs = bool(payload.get("show_nurbs_curves", False))
    show_joints = bool(payload.get("show_joints", False))
    show_wire = bool(payload.get("show_wireframe", False))
    show_ornaments = bool(payload.get("show_ornaments", False))

    try:
        with _without_undo_and_restore_time(f_start):
            with _temporary_viewport_camera_context(
                payload.get("camera"),
                review_view,
                focus_objects,
                show_nurbs,
                show_joints,
                show_wire,
            ) as (used_cam, active_panel):
                pb_kwargs = {
                    "startTime": f_start,
                    "endTime": f_end,
                    "format": "image",
                    "compression": "png",
                    "filename": str(base_pattern),
                    "framePadding": 4,
                    "widthHeight": [width, height],
                    "percent": 100,
                    "quality": 100,
                    "viewer": False,
                    "showOrnaments": show_ornaments,
                    "offScreen": bool(payload.get("off_screen", sys.platform != "darwin")),
                    "clearCache": True,
                }
                if active_panel:
                    pb_kwargs["editorPanelName"] = active_panel
                cmds.playblast(**pb_kwargs)
                probe_pngs = sorted(frames_dir.glob("frame.*.png"))
                if probe_pngs and _png_is_all_black(probe_pngs[0]) and hasattr(cmds, "ogsRender"):
                    for idx, fn in enumerate(range(f_start, f_end + 1)):
                        target_png = probe_pngs[idx] if idx < len(probe_pngs) else (frames_dir / f"frame.{fn:04d}.png")
                        _ogs_render_fallback(used_cam, fn, width, height, target_png)
    except Exception:
        shutil.rmtree(frames_dir, ignore_errors=True)
        raise

    captured_pngs = sorted(frames_dir.glob("frame.*.png"))
    if not captured_pngs:
        shutil.rmtree(frames_dir, ignore_errors=True)
        raise BridgeError("Maya playblast 未生成序列帧图片。")

    return {
        "ffmpegBin": ffmpeg_bin,
        "framesDir": frames_dir,
        "capturedPngs": captured_pngs,
        "videoTargets": video_targets,
        "nativeFps": native_fps,
        "frameRange": [f_start, f_end],
        "resolution": [width, height],
        "keepFrames": keep_frames,
        "cameraLabel": review_view or payload.get("camera", "persp"),
    }


def _playblast_encode_videos_worker(capture_ctx):
    """在后台线程把原始逐帧 PNG 序列按实速（1.0x）与半速（0.5x）无重复插帧封装为 H.264 MP4，不阻塞 Maya 主界面。"""
    frames_dir = capture_ctx["framesDir"]
    captured_pngs = capture_ctx["capturedPngs"]
    ffmpeg_bin = capture_ctx["ffmpegBin"]
    native_fps = capture_ctx["nativeFps"]
    keep_frames = capture_ctx["keepFrames"]

    # 将可能含负数或非零起点的帧序列建立连续软链 seq_%05d.png，确保 ffmpeg 严格 1:1 顺序编码每一帧
    seq_dir = frames_dir / "seq"
    seq_dir.mkdir(exist_ok=True)
    for idx, src_png in enumerate(captured_pngs):
        os.symlink(src_png.name if src_png.parent == seq_dir else str(src_png), seq_dir / f"seq_{idx:05d}.png")

    exported_videos = []
    try:
        for spd, out_mp4 in capture_ctx["videoTargets"]:
            effective_fps = max(1.0, native_fps * spd)
            cmd = [
                ffmpeg_bin,
                "-y",
                "-framerate",
                f"{effective_fps:.6f}",
                "-i",
                str(seq_dir / "seq_%05d.png"),
                "-vf",
                "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "18",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
            if proc.returncode != 0 or not out_mp4.is_file():
                raise BridgeError(f"ffmpeg 封装 {spd}x 审片视频失败：{proc.stderr[-500:]}")
            exported_videos.append({
                "speed": spd,
                "fps": round(effective_fps, 4),
                "path": str(out_mp4),
            })
    finally:
        if not keep_frames:
            shutil.rmtree(frames_dir, ignore_errors=True)
        else:
            shutil.rmtree(seq_dir, ignore_errors=True)

    result = {
        "camera": capture_ctx["cameraLabel"],
        "nativeFps": native_fps,
        "frameRange": capture_ctx["frameRange"],
        "frameCount": len(captured_pngs),
        "interpolatedFrames": False,
        "resolution": capture_ctx["resolution"],
        "videos": exported_videos,
    }
    if keep_frames:
        result["rawFramesDirectory"] = str(frames_dir)
    return result


def _playblast(payload):
    """直接调用入口（用于离线测试或单线程模式）。"""
    capture_ctx = _playblast_capture_frames_main_thread(payload)
    return _playblast_encode_videos_worker(capture_ctx)


MAYAPY_VERIFY_SCRIPT = r'''
import json, math, sys
import maya.standalone
maya.standalone.initialize(name="python")
import maya.cmds as cmds

def mat_to_pos_quat(mat16):
    pos = [float(mat16[12]), float(mat16[13]), float(mat16[14])]
    r0 = [float(mat16[0]), float(mat16[1]), float(mat16[2])]
    r1 = [float(mat16[4]), float(mat16[5]), float(mat16[6])]
    r2 = [float(mat16[8]), float(mat16[9]), float(mat16[10])]
    s0 = math.sqrt(sum(v*v for v in r0))
    s1 = math.sqrt(sum(v*v for v in r1))
    s2 = math.sqrt(sum(v*v for v in r2))
    scale = [s0, s1, s2]
    if min(scale) < 1e-10:
        return pos, [0.0, 0.0, 0.0, 1.0], scale
    x = [v/s0 for v in r0]; y = [v/s1 for v in r1]; z = [v/s2 for v in r2]
    det = x[0]*(y[1]*z[2]-y[2]*z[1]) - x[1]*(y[0]*z[2]-y[2]*z[0]) + x[2]*(y[0]*z[1]-y[1]*z[0])
    if det < 0.0:
        z = [-v for v in z]
    m00,m01,m02 = x[0],y[0],z[0]; m10,m11,m12 = x[1],y[1],z[1]; m20,m21,m22 = x[2],y[2],z[2]
    tr = m00 + m11 + m22
    if tr > 0.0:
        s = math.sqrt(tr + 1.0) * 2.0
        qw, qx, qy, qz = 0.25*s, (m21-m12)/s, (m02-m20)/s, (m10-m01)/s
    elif m00 > m11 and m00 > m22:
        s = math.sqrt(1.0 + m00 - m11 - m22) * 2.0
        qw, qx, qy, qz = (m21-m12)/s, 0.25*s, (m01+m10)/s, (m02+m20)/s
    elif m11 > m22:
        s = math.sqrt(1.0 + m11 - m00 - m22) * 2.0
        qw, qx, qy, qz = (m02-m20)/s, (m01+m10)/s, 0.25*s, (m12+m21)/s
    else:
        s = math.sqrt(1.0 + m22 - m00 - m11) * 2.0
        qw, qx, qy, qz = (m10-m01)/s, (m02+m20)/s, (m12+m21)/s, 0.25*s
    ql = math.sqrt(qx*qx + qy*qy + qz*qz + qw*qw) or 1.0
    return pos, [qx/ql, qy/ql, qz/ql, qw/ql], scale

spec = json.loads(sys.stdin.read())
cmds.file(new=True, force=True)
cmds.loadPlugin("fbxmaya", quiet=True)
import maya.mel as mel
default_cams = set(cmds.ls(type="camera", long=True) or [])
default_lights = set(cmds.ls(lights=True, long=True) or [])
try:
    mel.eval("FBXImportSetMayaFrameRate -v true;")
    escaped_fbx = spec["fbxPath"].replace("\\", "\\\\").replace('"', '\\"')
    mel.eval(f'FBXImport -f "{escaped_fbx}";')
except Exception:
    cmds.file(spec["fbxPath"], open=True, type="FBX", ignoreVersion=True, force=True)

all_cams = set(cmds.ls(type="camera", long=True) or []) - default_cams
leaked_lights = sorted((set(cmds.ls(lights=True, long=True) or []) - default_lights))
joints = cmds.ls(type="joint", long=True) or []
meshes = [cmds.listRelatives(s, parent=True, fullPath=True)[0] for s in (cmds.ls(type="mesh", long=True, noIntermediate=True) or [])]

def strip_ns(long_name):
    short = long_name.rsplit("|", 1)[-1]
    return short.split(":")[-1]

joint_short_map = {strip_ns(j): j for j in joints}
mesh_short_map = {strip_ns(m): m for m in meshes}
all_short_map = dict(mesh_short_map)
all_short_map.update(joint_short_map)

anim_curves = cmds.ls(type="animCurve") or []
all_key_times = []
for c in anim_curves:
    ts = cmds.keyframe(c, query=True, timeChange=True) or []
    all_key_times.extend(ts)

key_span = [min(all_key_times), max(all_key_times)] if all_key_times else None
time_unit = cmds.currentUnit(query=True, time=True)

# 检查根骨骼比例是否为 1:1:1
root_joints = [j for j in joints if not (cmds.listRelatives(j, parent=True, type="joint") or [])]
non_unit_root_scales = []
for rj in root_joints:
    sc = cmds.getAttr(rj + ".scale")[0]
    if max(abs(sc[0]-1.0), abs(sc[1]-1.0), abs(sc[2]-1.0)) > 1e-3:
        non_unit_root_scales.append({"joint": strip_ns(rj), "scale": list(sc)})

# 逐帧检查重导入后关键骨骼四元数翻转（捕获烘焙引起的手腕/手指翻转）
quat_flip_issues = []
if key_span is not None:
    f0 = int(round(key_span[0]))
    f1 = int(round(key_span[1]))
    if f1 > f0 and (f1 - f0) <= 600:
        prev_quats = {}
        for f in range(f0, f1 + 1):
            cmds.currentTime(f, edit=True, update=True)
            for j_short, j_long in joint_short_map.items():
                lmat = cmds.getAttr(j_long + ".matrix")
                if isinstance(lmat[0], (list, tuple)):
                    lmat = lmat[0]
                _p, q, _s = mat_to_pos_quat(lmat)
                if j_short in prev_quats:
                    pq = prev_quats[j_short]
                    dot = sum(a*b for a, b in zip(pq, q))
                    ang = math.degrees(2.0 * math.acos(min(1.0, max(0.0, abs(dot)))))
                    if dot < -1e-4 or ang > 95.0:
                        quat_flip_issues.append({"joint": j_short, "frame": f, "dot": round(dot, 5), "stepAngleDeg": round(ang, 2)})
                prev_quats[j_short] = q

# 与源场景抽样参考变换比对
comparison_mismatches = []
for sample in spec.get("referenceSamples") or []:
    cmds.currentTime(float(sample["frame"]), edit=True, update=True)
    for node_short, ref in sample["nodes"].items():
        target = all_short_map.get(node_short)
        if not target:
            comparison_mismatches.append({"frame": sample["frame"], "node": node_short, "issue": "FBX 中未找到同名节点"})
            continue
        wmat = cmds.getAttr(target + ".worldMatrix[0]")
        if isinstance(wmat[0], (list, tuple)):
            wmat = wmat[0]
        pos, quat, _sc = mat_to_pos_quat(wmat)
        p_err = math.sqrt(sum((pos[i] - ref["worldPos"][i])**2 for i in range(3)))
        dot = min(1.0, max(0.0, abs(sum(quat[i] * ref["worldQuat"][i] for i in range(4)))))
        r_err = math.degrees(2.0 * math.acos(dot))
        if p_err > 0.05 or r_err > 1.0:
            comparison_mismatches.append({
                "frame": sample["frame"],
                "node": node_short,
                "positionError": round(p_err, 5),
                "rotationErrorDeg": round(r_err, 3),
            })

out = {
    "importedJointCount": len(joints),
    "importedJointNames": sorted(joint_short_map.keys()),
    "importedMeshNames": sorted(mesh_short_map.keys()),
    "leakedCameras": sorted(all_cams),
    "leakedLights": sorted(leaked_lights),
    "nonUnitRootScales": non_unit_root_scales,
    "timeUnit": time_unit,
    "animCurveCount": len(anim_curves),
    "keyframeSpan": key_span,
    "postImportQuaternionIssues": quat_flip_issues[:30],
    "referenceComparisonMismatches": comparison_mismatches[:30],
}
sys.stdout.write("MAYAPY_VERIFY_JSON:" + json.dumps(out, ensure_ascii=False) + "\n")
sys.stdout.flush()
maya.standalone.uninitialize()
'''


def _find_mayapy_binary():
    """查找本机 Maya 2027 的 mayapy 无头解释器路径。"""
    env_bin = os.environ.get("MAYAPY_BINARY")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    default_mac = Path("/Applications/Autodesk/maya2027/Maya.app/Contents/bin/mayapy")
    if default_mac.is_file():
        return str(default_mac)
    found = shutil.which("mayapy")
    return str(found) if found else None


def _verify_fbx_prepare_main_thread(payload):
    """在主线程解析待核验 FBX 文件路径，并按需采样源场景关键骨骼的世界变换基准数据。"""
    fbx_path = _safe_export_destination(payload.get("filename"), ".fbx")
    if not fbx_path.is_file():
        raise BridgeError(f"待复导验证的 FBX 文件不存在：{fbx_path}")

    expected_joints = payload.get("expected_joints") or []
    if not isinstance(expected_joints, list) or any(not isinstance(s, str) for s in expected_joints):
        raise BridgeError("expected_joints 必须是骨骼短名称字符串数组。")

    compare_nodes = payload.get("compare_with_live_nodes") or []
    if not isinstance(compare_nodes, list) or any(not isinstance(s, str) for s in compare_nodes):
        raise BridgeError("compare_with_live_nodes 必须是节点名称数组。")

    sample_frames = payload.get("sample_frames") or []
    if not isinstance(sample_frames, list) or len(sample_frames) > 60:
        raise BridgeError("sample_frames 最多包含 60 个抽样帧号。")
    parsed_frames = [_finite_number(f, "sample_frame") for f in sample_frames]

    reference_samples = []
    if compare_nodes:
        resolved = [_existing_transform(n, "比对节点") for n in compare_nodes]
        if not parsed_frames:
            parsed_frames = [float(cmds.currentTime(query=True))]
        with _without_undo_and_restore_time(parsed_frames[0]):
            for frame in parsed_frames:
                if hasattr(cmds, "currentTime"):
                    cmds.currentTime(frame, edit=True, update=True)
                node_map = {}
                for obj in resolved:
                    short = obj.rsplit("|", 1)[-1].split(":")[-1]
                    wmat = _matrix_values(cmds.getAttr(f"{obj}.worldMatrix[0]"), f"{obj}.worldMatrix[0]")
                    wpos, wquat = _matrix_to_translation_and_quaternion(wmat)
                    node_map[short] = {"worldPos": wpos, "worldQuat": wquat}
                reference_samples.append({"frame": frame, "nodes": node_map})

    return {
        "fbxPath": str(fbx_path),
        "expectedJoints": [j.split("|")[-1].split(":")[-1] for j in expected_joints],
        "referenceSamples": reference_samples,
    }


def _verify_fbx_run_worker(prep_ctx):
    """在独立 mayapy 无头子进程中真实重导入 FBX，绝不污染当前打开的 Maya 工作场景。"""
    mayapy_bin = _find_mayapy_binary()
    if mayapy_bin is None:
        raise BridgeError("未找到本机 mayapy，无法执行独立无头 FBX 复导验证。")

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PYTHONHOME", "PYTHONPATH", "QT_"))
    }
    proc = subprocess.run(
        [mayapy_bin, "-c", MAYAPY_VERIFY_SCRIPT],
        input=json.dumps({"fbxPath": prep_ctx["fbxPath"], "referenceSamples": prep_ctx["referenceSamples"]}, ensure_ascii=False),
        capture_output=True,
        text=True,
        env=clean_env,
        timeout=90,
        check=False,
    )
    marker = "MAYAPY_VERIFY_JSON:"
    json_line = None
    for line in (proc.stdout or "").splitlines():
        if marker in line:
            json_line = line.split(marker, 1)[1].strip()
            break
    if not json_line:
        raise BridgeError(f"mayapy 复导验证子进程执行失败 (exit={proc.returncode})：{(proc.stderr or proc.stdout)[-600:]}")

    report = json.loads(json_line)
    imported_set = set(report.get("importedJointNames") or [])
    missing_expected = [j for j in prep_ctx["expectedJoints"] if j not in imported_set]
    report["fbxPath"] = prep_ctx["fbxPath"]
    report["missingExpectedJoints"] = missing_expected
    report["passed"] = (
        not report["leakedCameras"]
        and not report["leakedLights"]
        and not report["nonUnitRootScales"]
        and not missing_expected
        and not report["postImportQuaternionIssues"]
        and not report["referenceComparisonMismatches"]
    )
    return report


def _verify_exported_fbx(payload):
    """直接调用入口（用于离线测试或单线程模式）。"""
    prep_ctx = _verify_fbx_prepare_main_thread(payload)
    return _verify_fbx_run_worker(prep_ctx)


def _save_scene_as(payload):
    """将当前场景另存为全新的 .mb 或 .ma 副本文件（严格拒绝覆盖任何已存在文件或当前打开的原场景文件）。"""
    raw_name = payload.get("filename")
    if not isinstance(raw_name, str) or not raw_name or Path(raw_name).name != raw_name:
        raise BridgeError("filename 只能是简单文件名（如 mokey_conduct_wave_idle.mb），不能包含路径分隔符。")
    lowered = raw_name.lower()
    if lowered.endswith(".mb"):
        file_type = "mayaBinary"
    elif lowered.endswith(".ma"):
        file_type = "mayaAscii"
    else:
        file_type = "mayaBinary"
        raw_name = f"{raw_name}.mb"

    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.(?:mb|ma)", raw_name, flags=re.IGNORECASE):
        raise BridgeError("filename 只能包含字母、数字、下划线、连字符和点，并以 .mb 或 .ma 结尾。")

    location = payload.get("location", "current_scene_dir")
    if location not in ("current_scene_dir", "export_root"):
        raise BridgeError("location 只能是 'current_scene_dir' 或 'export_root'。")

    current_scene = cmds.file(query=True, sceneName=True) or ""
    if location == "current_scene_dir" and current_scene and Path(current_scene).parent.is_dir():
        base_dir = Path(current_scene).parent.resolve()
    else:
        base_dir = Path(_load_config()["export_root"]).resolve()

    destination = (base_dir / raw_name).resolve()
    if os.path.commonpath([str(base_dir), str(destination)]) != str(base_dir):
        raise BridgeError("目标保存路径越出了允许的目录。")
    if destination.exists():
        raise BridgeError(f"目标场景文件已存在，Bridge 严禁覆盖已有场景：{destination}")
    if current_scene and Path(current_scene).resolve() == destination:
        raise BridgeError("目标文件与当前原场景路径相同，拒绝覆盖原文件。")

    cmds.file(rename=str(destination))
    saved = cmds.file(save=True, type=file_type)
    return {
        "savedScene": str(saved or destination),
        "previousScene": current_scene or "未保存场景",
        "fileType": file_type,
    }


def _undo_last_action(_payload):
    """安全触发一次 Maya Undo 回退上一步写入 Chunk。"""
    if bool(cmds.undoInfo(query=True, undoQueueEmpty=True)):
        raise BridgeError("当前 Maya Undo 队列为空，没有可撤销的操作。")
    undo_name = str(cmds.undoInfo(query=True, undoName=True) or "")
    cmds.undo()
    current = float(cmds.currentTime(query=True)) if hasattr(cmds, "currentTime") else 0.0
    return {"undone": undo_name, "currentTime": current}


# ==================== v0.4.0 显示层诊断修复、白名单导入、非破坏挂接、3D 生物力学校验与跨命名空间迁移 ====================

def _read_display_layer_state(layer):
    """读取单个 displayLayer 的可见性、播放隐藏状态、显示类型与成员数量。"""
    vis = True
    hide_on_playback = False
    display_type = 0
    if cmds.objExists(f"{layer}.visibility"):
        vis = bool(cmds.getAttr(f"{layer}.visibility"))
    if cmds.objExists(f"{layer}.hideOnPlayback"):
        hide_on_playback = bool(cmds.getAttr(f"{layer}.hideOnPlayback"))
    elif cmds.objExists(f"{layer}.playback"):
        hide_on_playback = not bool(cmds.getAttr(f"{layer}.playback"))
    if cmds.objExists(f"{layer}.displayType"):
        display_type = int(cmds.getAttr(f"{layer}.displayType"))
    members = []
    if hasattr(cmds, "editDisplayLayerMembers"):
        try:
            members = cmds.editDisplayLayerMembers(layer, query=True, fullNames=True) or []
        except Exception:
            members = []
    return {
        "layer": layer,
        "isDefault": layer == "defaultLayer",
        "visibility": vis,
        "hideOnPlayback": hide_on_playback,
        "playbackVisible": not hide_on_playback,
        "displayType": display_type,
        "memberCount": len(members),
    }


def _set_display_layers(payload):
    """读取或修复场景显示层（特别是开启播放期间可见性 P 列），可选关闭 macOS Metal GPU 变形覆盖并刷新播放缓存。"""
    enable_all_playback = payload.get("enable_all_playback", False)
    disable_gpu_override = payload.get("disable_gpu_override", False)
    flush_cache = payload.get("flush_playback_cache", False)
    edits = payload.get("edits") or []

    for flag_name, flag_val in (
        ("enable_all_playback", enable_all_playback),
        ("disable_gpu_override", disable_gpu_override),
        ("flush_playback_cache", flush_cache),
    ):
        if not isinstance(flag_val, bool):
            raise BridgeError(f"{flag_name} 必须是布尔值。")
    if not isinstance(edits, list):
        raise BridgeError("edits 必须是数组。")

    all_layers = sorted(cmds.ls(type="displayLayer") or [])
    validated_edits = []
    for idx, item in enumerate(edits):
        if not isinstance(item, dict):
            raise BridgeError(f"edits[{idx}] 必须是对象。")
        lname = item.get("layer")
        if not isinstance(lname, str) or lname not in all_layers:
            raise BridgeError(f"显示层不存在：{lname!r}")
        vis = item.get("visibility")
        if vis is not None and not isinstance(vis, bool):
            raise BridgeError(f"edits[{idx}].visibility 必须是布尔值。")
        hop = item.get("hide_on_playback")
        if hop is not None and not isinstance(hop, bool):
            raise BridgeError(f"edits[{idx}].hide_on_playback 必须是布尔值。")
        dtype = item.get("display_type")
        if dtype is not None and (not isinstance(dtype, int) or isinstance(dtype, bool) or dtype not in (0, 1, 2)):
            raise BridgeError(f"edits[{idx}].display_type 必须是 0 (Normal)、1 (Template) 或 2 (Reference)。")
        validated_edits.append((lname, vis, hop, dtype))

    modified_layers = []
    gpu_override_changed = False
    cache_flushed = False
    if enable_all_playback or validated_edits or disable_gpu_override or flush_cache:
        with _atomic_undo_chunk("MayaCodexBridgeSetDisplayLayers") as state:
            if enable_all_playback:
                for layer in all_layers:
                    if layer == "defaultLayer":
                        continue
                    if cmds.objExists(f"{layer}.hideOnPlayback") and bool(cmds.getAttr(f"{layer}.hideOnPlayback")):
                        state["mutated"] = True
                        cmds.setAttr(f"{layer}.hideOnPlayback", False)
                        modified_layers.append(layer)
                    if cmds.objExists(f"{layer}.playback") and not bool(cmds.getAttr(f"{layer}.playback")):
                        state["mutated"] = True
                        cmds.setAttr(f"{layer}.playback", True)
                        if layer not in modified_layers:
                            modified_layers.append(layer)
            for lname, vis, hop, dtype in validated_edits:
                if lname == "defaultLayer" and dtype is not None and dtype != 0:
                    raise BridgeError("拒绝修改 defaultLayer 的 display_type。")
                if vis is not None and cmds.objExists(f"{lname}.visibility"):
                    state["mutated"] = True
                    cmds.setAttr(f"{lname}.visibility", bool(vis))
                if hop is not None:
                    if cmds.objExists(f"{lname}.hideOnPlayback"):
                        state["mutated"] = True
                        cmds.setAttr(f"{lname}.hideOnPlayback", bool(hop))
                    if cmds.objExists(f"{lname}.playback"):
                        state["mutated"] = True
                        cmds.setAttr(f"{lname}.playback", not bool(hop))
                if dtype is not None and cmds.objExists(f"{lname}.displayType"):
                    state["mutated"] = True
                    cmds.setAttr(f"{lname}.displayType", int(dtype))
                if lname not in modified_layers:
                    modified_layers.append(lname)
            if disable_gpu_override and hasattr(cmds, "evaluator"):
                try:
                    if bool(cmds.evaluator(name="deformer", query=True, enable=True)):
                        cmds.evaluator(name="deformer", enable=False)
                        gpu_override_changed = True
                except Exception:
                    pass
            if flush_cache and hasattr(cmds, "cacheEvaluator"):
                try:
                    cmds.cacheEvaluator(flushCache="destroy")
                    cache_flushed = True
                except Exception:
                    pass

    eval_mode = "dg"
    if hasattr(cmds, "evaluationManager"):
        try:
            mode_res = cmds.evaluationManager(query=True, mode=True)
            eval_mode = mode_res[0] if isinstance(mode_res, (list, tuple)) and mode_res else str(mode_res)
        except Exception:
            pass
    gpu_enabled = False
    if hasattr(cmds, "evaluator"):
        try:
            gpu_enabled = bool(cmds.evaluator(name="deformer", query=True, enable=True))
        except Exception:
            pass

    return {
        "layers": [_read_display_layer_state(layer) for layer in all_layers],
        "modifiedLayers": modified_layers,
        "evaluationMode": eval_mode,
        "gpuDeformerOverrideEnabled": gpu_enabled,
        "gpuOverrideDisabledNow": gpu_override_changed,
        "playbackCacheFlushed": cache_flushed,
    }


def _allowed_fbx_import_roots():
    """汇总允许安全导入外部 .fbx 的白名单根目录（包含 export_root、asset_roots、texture_roots 及其所属项目 scenes 目录）。"""
    config = _load_config()
    roots = [Path(config["export_root"]).resolve()]
    for raw in config.get("asset_roots", []) + config.get("texture_roots", []):
        p = Path(raw).resolve()
        if p not in roots:
            roots.append(p)
        if p.name == "sourceimages":
            sibling_scenes = (p.parent / "scenes").resolve()
            if sibling_scenes.is_dir() and sibling_scenes not in roots:
                roots.append(sibling_scenes)
    current_scene = cmds.file(query=True, sceneName=True) or ""
    if current_scene:
        scene_dir = Path(current_scene).resolve().parent
        if scene_dir.is_dir() and scene_dir not in roots:
            roots.append(scene_dir)
    return roots


def _import_fbx(payload):
    """从受控白名单目录安全导入 .fbx 道具或动捕骨骼，自动清理潜在 script 节点并返回新增层级。"""
    raw_path = payload.get("file_path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise BridgeError("file_path 必须是允许目录内现有 .fbx 文件的绝对路径。")
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        raise BridgeError("file_path 必须是绝对路径。")
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as error:
        raise BridgeError(f"FBX 文件不存在或无法访问：{candidate}") from error
    if not resolved.is_file() or resolved.suffix.lower() != ".fbx":
        raise BridgeError(f"file_path 必须指向有效的 .fbx 文件：{resolved}")

    allowed_roots = _allowed_fbx_import_roots()
    if not any(os.path.commonpath([str(root), str(resolved)]) == str(root) for root in allowed_roots):
        raise BridgeError(f"FBX 文件不在允许的白名单目录内：{resolved}")

    use_namespace = payload.get("use_namespace", True)
    if not isinstance(use_namespace, bool):
        raise BridgeError("use_namespace 必须是布尔值。")
    raw_ns = payload.get("namespace")
    if use_namespace:
        if raw_ns is not None:
            ns_name = _safe_name(raw_ns, "namespace")
        else:
            cleaned = re.sub(r"[^A-Za-z0-9_]", "_", resolved.stem)
            if not cleaned or not (cleaned[0].isalpha() or cleaned[0] == "_"):
                cleaned = f"fbx_{cleaned}"
            ns_name = cleaned
    else:
        ns_name = ":"

    if hasattr(cmds, "pluginInfo") and hasattr(cmds, "loadPlugin"):
        try:
            if not cmds.pluginInfo("fbxmaya", query=True, loaded=True):
                cmds.loadPlugin("fbxmaya", quiet=True)
        except Exception:
            pass

    before_transforms = set(cmds.ls(type=("transform", "joint"), long=True) or [])
    before_scripts = set(cmds.ls(type="script") or [])
    removed_scripts = []

    with _atomic_undo_chunk("MayaCodexBridgeImportFbx") as state:
        state["mutated"] = True
        cmds.file(
            str(resolved),
            i=True,
            type="FBX",
            ignoreVersion=True,
            mergeNamespacesOnClash=not use_namespace,
            namespace=ns_name,
            options="v=0;",
            preserveReferences=True,
        )
        after_scripts = set(cmds.ls(type="script") or [])
        for scr in sorted(after_scripts - before_scripts):
            if cmds.objExists(scr):
                cmds.delete(scr)
                removed_scripts.append(scr)

    after_transforms = set(cmds.ls(type=("transform", "joint"), long=True) or [])
    added = sorted(after_transforms - before_transforms)
    added_set = set(added)
    root_transforms = []
    meshes = []
    joints = []
    for node in added:
        parents = cmds.listRelatives(node, parent=True, fullPath=True) or []
        if not parents or parents[0] not in added_set:
            root_transforms.append(node)
        if cmds.nodeType(node) == "joint":
            joints.append(node)
        else:
            shapes = cmds.listRelatives(node, shapes=True, noIntermediate=True, fullPath=True) or []
            if any(cmds.nodeType(sh) == "mesh" for sh in shapes):
                meshes.append(node)

    return {
        "importedPath": str(resolved),
        "namespace": None if ns_name == ":" else ns_name,
        "rootTransforms": root_transforms,
        "meshes": meshes,
        "joints": joints,
        "blockedScriptNodes": removed_scripts,
    }


def _euler_xyz_to_row_mat3(rx_deg, ry_deg, rz_deg):
    """按 Maya 默认 xyz 旋转顺序构建 3x3 行向量旋转矩阵（v' = v * Rx * Ry * Rz）。"""
    ax, ay, az = math.radians(rx_deg), math.radians(ry_deg), math.radians(rz_deg)
    cx, sx = math.cos(ax), math.sin(ax)
    cy, sy = math.cos(ay), math.sin(ay)
    cz, sz = math.cos(az), math.sin(az)
    rx = [[1.0, 0.0, 0.0], [0.0, cx, sx], [0.0, -sx, cx]]
    ry = [[cy, 0.0, -sy], [0.0, 1.0, 0.0], [sy, 0.0, cy]]
    rz = [[cz, sz, 0.0], [-sz, cz, 0.0], [0.0, 0.0, 1.0]]

    def _mul3(a, b):
        return [
            [
                a[r][0] * b[0][c] + a[r][1] * b[1][c] + a[r][2] * b[2][c]
                for c in range(3)
            ]
            for r in range(3)
        ]

    return _mul3(_mul3(rx, ry), rz)


def _orthonormal_world_row_mat4(node):
    """提取节点去除缩放后的正交化世界 4x4 行主序矩阵，确保道具挂接不发生剪切形变。"""
    mat16 = _matrix_values(cmds.getAttr(f"{node}.worldMatrix[0]"), f"{node}.worldMatrix[0]")
    tx, ty, tz = float(mat16[12]), float(mat16[13]), float(mat16[14])
    r0 = [float(mat16[0]), float(mat16[1]), float(mat16[2])]
    r1 = [float(mat16[4]), float(mat16[5]), float(mat16[6])]
    r2 = [float(mat16[8]), float(mat16[9]), float(mat16[10])]

    def _unit(v, fallback):
        n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
        return [v[0] / n, v[1] / n, v[2] / n] if n > 1e-10 else list(fallback)

    u0 = _unit(r0, [1.0, 0.0, 0.0])
    u1 = _unit(r1, [0.0, 1.0, 0.0])
    u2 = [
        u0[1] * u1[2] - u0[2] * u1[1],
        u0[2] * u1[0] - u0[0] * u1[2],
        u0[0] * u1[1] - u0[1] * u1[0],
    ]
    u2 = _unit(u2, [0.0, 0.0, 1.0])
    u1 = [
        u2[1] * u0[2] - u2[2] * u0[1],
        u2[2] * u0[0] - u2[0] * u0[2],
        u2[0] * u0[1] - u2[1] * u0[0],
    ]
    u1 = _unit(u1, [0.0, 1.0, 0.0])
    return [
        u0[0], u0[1], u0[2], 0.0,
        u1[0], u1[1], u1[2], 0.0,
        u2[0], u2[1], u2[2], 0.0,
        tx, ty, tz, 1.0,
    ]


def _mul_row_mat4(a16, b16):
    """计算两个 4x4 行主序矩阵乘积 A * B。"""
    out = [0.0] * 16
    for r in range(4):
        for c in range(4):
            out[r * 4 + c] = (
                a16[r * 4 + 0] * b16[0 * 4 + c]
                + a16[r * 4 + 1] * b16[1 * 4 + c]
                + a16[r * 4 + 2] * b16[2 * 4 + c]
                + a16[r * 4 + 3] * b16[3 * 4 + c]
            )
    return out


def _attach_prop(payload):
    """使用非破坏性 parentConstraint 将外部道具 transform 挂接到手腕关节或控制器，不污染导出骨骼树与 bindPose。"""
    mode = payload.get("mode", "attach")
    if mode not in ("attach", "detach"):
        raise BridgeError("mode 只能是 'attach' 或 'detach'。")
    prop = _existing_transform(payload.get("prop"), "道具对象")
    if cmds.nodeType(prop) == "joint":
        raise BridgeError(f"拒绝把骨骼关节当作外部道具挂接：{prop}")

    existing_constraints = []
    for ctype in ("parentConstraint", "pointConstraint", "orientConstraint"):
        found = cmds.listConnections(prop, source=True, destination=False, type=ctype) or []
        for item in found:
            if item not in existing_constraints:
                existing_constraints.append(item)

    if mode == "detach":
        removed = []
        with _atomic_undo_chunk("MayaCodexBridgeDetachProp") as state:
            for cnode in existing_constraints:
                if cmds.objExists(cnode):
                    state["mutated"] = True
                    cmds.delete(cnode)
                    removed.append(cnode)
        return {"mode": "detach", "prop": prop, "removedConstraints": removed}

    target = _existing_transform(payload.get("target"), "挂接目标控制器或骨骼")
    if target == prop or target.startswith(f"{prop}|"):
        raise BridgeError("挂接目标不能是道具自身或其子节点。")
    maintain_offset = payload.get("maintain_offset", False)
    if not isinstance(maintain_offset, bool):
        raise BridgeError("maintain_offset 必须是布尔值。")

    local_translate = _number_vector(payload.get("local_translate", [0.0, 0.0, 0.0]), "local_translate")
    local_rotate = _number_vector(payload.get("local_rotate", [0.0, 0.0, 0.0]), "local_rotate")
    local_scale = None
    if payload.get("local_scale") is not None:
        local_scale = _number_vector(payload["local_scale"], "local_scale")
        if any(v <= 0.0 for v in local_scale):
            raise BridgeError("local_scale 的每一项都必须大于 0。")

    with _atomic_undo_chunk("MayaCodexBridgeAttachProp") as state:
        state["mutated"] = True
        for cnode in existing_constraints:
            if cmds.objExists(cnode):
                cmds.delete(cnode)
        if not maintain_offset:
            rmat = _euler_xyz_to_row_mat3(local_rotate[0], local_rotate[1], local_rotate[2])
            local_mat16 = [
                rmat[0][0], rmat[0][1], rmat[0][2], 0.0,
                rmat[1][0], rmat[1][1], rmat[1][2], 0.0,
                rmat[2][0], rmat[2][1], rmat[2][2], 0.0,
                local_translate[0], local_translate[1], local_translate[2], 1.0,
            ]
            target_mat16 = _orthonormal_world_row_mat4(target)
            prop_world_mat16 = _mul_row_mat4(local_mat16, target_mat16)
            cmds.xform(prop, worldSpace=True, matrix=prop_world_mat16)
        if local_scale is not None:
            cmds.setAttr(f"{prop}.scale", *local_scale, type="double3")
        created_con = cmds.parentConstraint(target, prop, maintainOffset=True)[0]
        if hasattr(cmds, "currentTime"):
            cmds.currentTime(float(cmds.currentTime(query=True)), edit=True, update=True)

    world_pos, world_quat = _matrix_to_translation_and_quaternion(
        _matrix_values(cmds.getAttr(f"{prop}.worldMatrix[0]"), f"{prop}.worldMatrix[0]")
    )
    return {
        "mode": "attach",
        "prop": prop,
        "target": target,
        "constraint": created_con,
        "maintainOffset": maintain_offset,
        "localTranslate": local_translate,
        "localRotate": local_rotate,
        "worldPosition": world_pos,
        "worldQuaternion": world_quat,
    }


HUMAN_LIMB_CANDIDATES = {
    "pelvis": ("Root_M", "Hips", "Pelvis", "root", "pelvis"),
    "spine": ("Spine1_M", "Spine", "spine_01"),
    "chest": ("Chest_M", "Spine2", "Chest", "spine_02", "spine_03"),
    "neck": ("Neck_M", "Neck", "neck_01"),
    "head": ("Head_M", "Head", "head"),
    "clavicle_l": ("Scapula_L", "LeftShoulder", "Clavicle_L", "clavicle_l"),
    "upperarm_l": ("Shoulder_L", "LeftArm", "UpperArm_L", "upperarm_l"),
    "forearm_l": ("Elbow_L", "LeftForeArm", "LowerArm_L", "lowerarm_l"),
    "wrist_l": ("Wrist_L", "LeftHand", "Hand_L", "hand_l"),
    "midfinger_l": ("MiddleFinger1_L", "IndexFinger1_L", "LeftHandMiddle1", "middle_01_l"),
    "clavicle_r": ("Scapula_R", "RightShoulder", "Clavicle_R", "clavicle_r"),
    "upperarm_r": ("Shoulder_R", "RightArm", "UpperArm_R", "upperarm_r"),
    "forearm_r": ("Elbow_R", "RightForeArm", "LowerArm_R", "lowerarm_r"),
    "wrist_r": ("Wrist_R", "RightHand", "Hand_R", "hand_r"),
    "midfinger_r": ("MiddleFinger1_R", "IndexFinger1_R", "RightHandMiddle1", "middle_01_r"),
    "thigh_l": ("Hip_L", "LeftUpLeg", "Thigh_L", "thigh_l"),
    "shin_l": ("Knee_L", "LeftLeg", "Calf_L", "calf_l"),
    "ankle_l": ("Ankle_L", "LeftFoot", "Foot_L", "foot_l"),
    "toes_l": ("Toes_L", "LeftToeBase", "Ball_L", "ball_l"),
    "thigh_r": ("Hip_R", "RightUpLeg", "Thigh_R", "thigh_r"),
    "shin_r": ("Knee_R", "RightLeg", "Calf_R", "calf_r"),
    "ankle_r": ("Ankle_R", "RightFoot", "Foot_R", "foot_r"),
    "toes_r": ("Toes_R", "RightToeBase", "Ball_R", "ball_r"),
}


def _vec3_sub(a, b):
    return [a[0] - b[0], a[1] - b[1], a[2] - b[2]]


def _vec3_dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _vec3_cross(a, b):
    return [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]


def _vec3_unit(v):
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    return [v[0] / n, v[1] / n, v[2] / n] if n > 1e-10 else [0.0, 0.0, 0.0]


def _quat_conjugate(q):
    return [-q[0], -q[1], -q[2], q[3]]


def _quat_mul(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return [
        aw * bx + ax * bw + ay * bz - az * by,
        aw * by - ax * bz + ay * bw + az * bx,
        aw * bz + ax * by - ay * bx + az * bw,
        aw * bw - ax * bx - ay * by - az * bz,
    ]


def _quat_rotate_vec(q, v):
    """使用从行主序转列主序提取的标准单位四元数旋转三维向量 v' = q * v * q^*。"""
    qv = [v[0], v[1], v[2], 0.0]
    res = _quat_mul(_quat_mul(q, qv), _quat_conjugate(q))
    return [res[0], res[1], res[2]]


def _swing_twist_around_axis_deg(q_delta, axis_unit):
    """将相对四元数 q_delta 沿指定单位轴分解为轴向扭转角（Twist）与摆动角（Swing），单位为度。"""
    qx, qy, qz, qw = q_delta
    if qw < 0.0:
        qx, qy, qz, qw = -qx, -qy, -qz, -qw
    proj = qx * axis_unit[0] + qy * axis_unit[1] + qz * axis_unit[2]
    tx, ty, tz = axis_unit[0] * proj, axis_unit[1] * proj, axis_unit[2] * proj
    t_norm = math.sqrt(tx * tx + ty * ty + tz * tz + qw * qw)
    if t_norm < 1e-10:
        q_twist = [0.0, 0.0, 0.0, 1.0]
        twist_deg = 0.0
    else:
        q_twist = [tx / t_norm, ty / t_norm, tz / t_norm, qw / t_norm]
        twist_deg = math.degrees(2.0 * math.atan2(abs(proj), max(1e-12, qw)))
    q_swing = _quat_mul(q_delta, _quat_conjugate(q_twist))
    swing_w = min(1.0, max(0.0, abs(q_swing[3])))
    swing_deg = math.degrees(2.0 * math.acos(swing_w))
    return twist_deg, swing_deg


def _resolve_humanoid_skeleton_for_audit(root=None, namespace=None):
    """自动识别场景中的变形骨骼链（优先排除 MotionSystem 内部 IKX/FKX 辅助关节，锁定真实变形骨架）。"""
    root_long = _existing_transform(root, "root") if root is not None else None
    ns_prefix = f"{namespace.strip().strip(':')}:" if isinstance(namespace, str) and namespace.strip() else None

    all_joints = cmds.ls(type="joint", long=True) or []
    filtered = []
    for jnt in all_joints:
        if root_long and not (jnt == root_long or jnt.startswith(f"{root_long}|")):
            continue
        if "|MotionSystem|" in jnt or "|FitSkeleton|" in jnt:
            continue
        short = jnt.rsplit("|", 1)[-1]
        if ns_prefix and not short.startswith(ns_prefix):
            continue
        filtered.append(jnt)
    if not filtered:
        filtered = list(all_joints)

    by_canonical = {}
    for jnt in filtered:
        short = jnt.rsplit("|", 1)[-1]
        canonical = short.split(":")[-1]
        # 若同名存在多个，优先选择位于 DeformationSystem 下或路径最短的主骨骼
        prev = by_canonical.get(canonical)
        if prev is None or ("|DeformationSystem|" in jnt and "|DeformationSystem|" not in prev):
            by_canonical[canonical] = jnt

    resolved = {}
    for slot, aliases in HUMAN_LIMB_CANDIDATES.items():
        for alias in aliases:
            if alias in by_canonical:
                resolved[slot] = by_canonical[alias]
                break
    return resolved


def _try_bind_pose_world_state(joint_dag):
    """尝试从关联的 skinCluster.bindPreMatrix 反求关节真实 T-Pose 世界位置与四元数（无蒙皮时返回 None）。"""
    if not hasattr(cmds, "listConnections"):
        return None
    conns = cmds.listConnections(f"{joint_dag}.worldMatrix[0]", source=False, destination=True, plugs=True, type="skinCluster") or []
    for plug in conns:
        matched = re.search(r"^([^.]+)\.matrix\[(\d+)\]$", plug)
        if not matched:
            continue
        cluster, idx = matched.group(1), int(matched.group(2))
        bpm_plug = f"{cluster}.bindPreMatrix[{idx}]"
        if not cmds.objExists(bpm_plug):
            continue
        try:
            inv_mat = om2.MMatrix(_matrix_values(cmds.getAttr(bpm_plug), bpm_plug))
            world_mat = [float(v) for v in inv_mat.inverse()]
            return _matrix_to_translation_and_quaternion(world_mat)
        except Exception:
            continue
    return None


def _audit_biomechanics(payload):
    """跨帧执行 3D 灵长类/人形生物力学结构审计（只读）：检测肘膝单轴铰链违例、手腕拧麻花自旋、手臂反折背后、怪异仰头及质心失衡。"""
    time_info = _get_time_info({})
    f_start = _finite_number(payload.get("frame_start", time_info["playbackMin"]), "frame_start")
    f_end = _finite_number(payload.get("frame_end", time_info["playbackMax"]), "frame_end")
    step = _finite_number(payload.get("step", 1.0), "step", minimum=0.25, maximum=30.0)
    if f_start > f_end:
        raise BridgeError("frame_start 不能大于 frame_end。")

    max_wrist_twist = _finite_number(payload.get("max_wrist_twist_deg", 38.0), "max_wrist_twist_deg", minimum=5.0, maximum=180.0)
    max_wrist_swing = _finite_number(payload.get("max_wrist_swing_deg", 75.0), "max_wrist_swing_deg", minimum=10.0, maximum=180.0)
    max_elbow_flexion = _finite_number(payload.get("max_elbow_flexion_deg", 152.0), "max_elbow_flexion_deg", minimum=30.0, maximum=178.0)
    max_knee_flexion = _finite_number(payload.get("max_knee_flexion_deg", 152.0), "max_knee_flexion_deg", minimum=30.0, maximum=178.0)
    max_hyperext = _finite_number(payload.get("max_hyperextension_deg", 6.0), "max_hyperextension_deg", minimum=0.0, maximum=45.0)
    max_behind_chest_ratio = _finite_number(payload.get("max_behind_chest_ratio", 0.25), "max_behind_chest_ratio", minimum=-0.5, maximum=1.5)
    max_head_pitch = _finite_number(payload.get("max_head_pitch_deg", 40.0), "max_head_pitch_deg", minimum=5.0, maximum=120.0)

    resolved = _resolve_humanoid_skeleton_for_audit(payload.get("root"), payload.get("namespace"))
    required_core = ("pelvis", "chest", "head", "upperarm_l", "forearm_l", "wrist_l", "upperarm_r", "forearm_r", "wrist_r")
    missing_core = [k for k in required_core if k not in resolved]
    if missing_core:
        raise BridgeError(f"当前场景未能自动匹配以下核心人形骨骼槽位：{missing_core}。已识别：{resolved}")

    sample_frames = []
    cur = f_start
    while cur <= f_end + 1e-6 and len(sample_frames) < 2000:
        sample_frames.append(round(cur, 4))
        cur += step

    rest_frame = payload.get("rest_frame")
    if rest_frame is not None:
        rest_frame = _finite_number(rest_frame, "rest_frame")

    # 采集 T-Pose / 基准帧各骨骼的世界坐标与四元数，供无坐标系依赖的相对旋转分解
    rest_world = {}
    with _without_undo_and_restore_time(rest_frame if rest_frame is not None else 0.0):
        for slot, jdag in resolved.items():
            bp_state = None if rest_frame is not None else _try_bind_pose_world_state(jdag)
            if bp_state is not None:
                rest_world[slot] = bp_state
            else:
                mat = _matrix_values(cmds.getAttr(f"{jdag}.worldMatrix[0]"), f"{jdag}.worldMatrix[0]")
                rest_world[slot] = _matrix_to_translation_and_quaternion(mat)

    # 推断角色在基准姿态下的正面水平朝向（优先由双脚踝->脚趾矢量推导，回退为 +Z）
    rest_fwd = [0.0, 0.0, 1.0]
    if "ankle_l" in rest_world and "toes_l" in rest_world:
        foot_v = _vec3_sub(rest_world["toes_l"][0], rest_world["ankle_l"][0])
        foot_horiz = [foot_v[0], 0.0, foot_v[2]]
        if math.hypot(foot_horiz[0], foot_horiz[2]) > 1e-4:
            rest_fwd = _vec3_unit(foot_horiz)

    # 计算基准局部相对四元数 q_local_rest = q_parent_rest^* * q_child_rest 及基准局部前臂轴
    def _rest_rel_quat(parent_slot, child_slot):
        qp = rest_world[parent_slot][1]
        qc = rest_world[child_slot][1]
        return _quat_mul(_quat_conjugate(qp), qc)

    rest_wrist_rel = {
        "L": _rest_rel_quat("forearm_l", "wrist_l"),
        "R": _rest_rel_quat("forearm_r", "wrist_r"),
    }
    rest_forearm_axis_local = {}
    for side, fa_s, wr_s in (("L", "forearm_l", "wrist_l"), ("R", "forearm_r", "wrist_r")):
        fa_pos, fa_q = rest_world[fa_s]
        wr_pos, _ = rest_world[wr_s]
        fa_dir_world = _vec3_unit(_vec3_sub(wr_pos, fa_pos))
        # 转入 forearm 基准局部空间：v_local = q_fa^* * v_world * q_fa
        rest_forearm_axis_local[side] = _vec3_unit(_quat_rotate_vec(_quat_conjugate(fa_q), fa_dir_world))

    violations = {
        "wristRomViolations": [],
        "elbowHingeViolations": [],
        "kneeHingeViolations": [],
        "coronalDepthViolations": [],
        "headNeckViolations": [],
        "balanceWarnings": [],
    }
    stats = {
        "leftArm": {"maxWristTwistDeg": 0.0, "maxWristSwingDeg": 0.0, "minElbowBendDeg": 180.0, "maxElbowBendDeg": 0.0, "minChestForwardRatio": 99.0},
        "rightArm": {"maxWristTwistDeg": 0.0, "maxWristSwingDeg": 0.0, "minElbowBendDeg": 180.0, "maxElbowBendDeg": 0.0, "minChestForwardRatio": 99.0},
        "headNeck": {"maxAbsHeadWorldPitchDeg": 0.0, "maxHeadChestAngleDeg": 0.0},
    }

    with _without_undo_and_restore_time(sample_frames[0]):
        for fr in sample_frames:
            cmds.currentTime(fr, edit=True, update=True)
            cur_w = {}
            for slot, jdag in resolved.items():
                mat = _matrix_values(cmds.getAttr(f"{jdag}.worldMatrix[0]"), f"{jdag}.worldMatrix[0]")
                cur_w[slot] = _matrix_to_translation_and_quaternion(mat)

            # 1. 实时胸廓正面朝向与头部世界俯仰角检查
            chest_pos, chest_q = cur_w["chest"]
            q_chest_delta = _quat_mul(chest_q, _quat_conjugate(rest_world["chest"][1]))
            chest_fwd = _vec3_unit(_quat_rotate_vec(q_chest_delta, rest_fwd))

            head_pos, head_q = cur_w["head"]
            q_head_delta = _quat_mul(head_q, _quat_conjugate(rest_world["head"][1]))
            head_fwd = _vec3_unit(_quat_rotate_vec(q_head_delta, rest_fwd))
            head_pitch_deg = -math.degrees(math.asin(max(-1.0, min(1.0, head_fwd[1]))))
            head_chest_deg = _quat_angle_deg(
                _quat_mul(_quat_conjugate(chest_q), head_q),
                _rest_rel_quat("chest", "head"),
            )
            stats["headNeck"]["maxAbsHeadWorldPitchDeg"] = max(stats["headNeck"]["maxAbsHeadWorldPitchDeg"], abs(head_pitch_deg))
            stats["headNeck"]["maxHeadChestAngleDeg"] = max(stats["headNeck"]["maxHeadChestAngleDeg"], head_chest_deg)
            if abs(head_pitch_deg) > max_head_pitch or head_chest_deg > 72.0:
                violations["headNeckViolations"].append({
                    "frame": fr,
                    "headWorldPitchDeg": round(head_pitch_deg, 2),
                    "headToChestDeltaDeg": round(head_chest_deg, 2),
                })

            # 2. 左右上肢：肘部内角 + 手腕轴向自旋（防拧麻花）+ 胸廓冠状面 3D 深度（防反掰到后背）
            for side, label_key, up_s, fa_s, wr_s in (
                ("L", "leftArm", "upperarm_l", "forearm_l", "wrist_l"),
                ("R", "rightArm", "upperarm_r", "forearm_r", "wrist_r"),
            ):
                sh_p, _ = cur_w[up_s]
                el_p, el_q = cur_w[fa_s]
                wr_p, wr_q = cur_w[wr_s]

                v_up = _vec3_sub(el_p, sh_p)
                v_low = _vec3_sub(wr_p, el_p)
                len_up = math.sqrt(_vec3_dot(v_up, v_up))
                len_low = math.sqrt(_vec3_dot(v_low, v_low))
                arm_len = max(1e-5, len_up + len_low)
                cos_bend = max(-1.0, min(1.0, _vec3_dot(_vec3_unit(v_up), _vec3_unit(v_low))))
                # 伸直为 0°，折叠弯曲为正角度
                elbow_bend_deg = math.degrees(math.acos(cos_bend))
                stats[label_key]["minElbowBendDeg"] = min(stats[label_key]["minElbowBendDeg"], elbow_bend_deg)
                stats[label_key]["maxElbowBendDeg"] = max(stats[label_key]["maxElbowBendDeg"], elbow_bend_deg)
                if elbow_bend_deg > max_elbow_flexion:
                    violations["elbowHingeViolations"].append({
                        "frame": fr,
                        "side": side,
                        "issue": "elbowOverFlexion",
                        "bendDeg": round(elbow_bend_deg, 2),
                    })

                # 手腕相对前臂的轴向扭转（Twist）与屈伸偏摆（Swing）分解
                q_wr_rel_cur = _quat_mul(_quat_conjugate(el_q), wr_q)
                q_wr_change = _quat_mul(_quat_conjugate(rest_wrist_rel[side]), q_wr_rel_cur)
                twist_deg, swing_deg = _swing_twist_around_axis_deg(q_wr_change, rest_forearm_axis_local[side])
                stats[label_key]["maxWristTwistDeg"] = max(stats[label_key]["maxWristTwistDeg"], twist_deg)
                stats[label_key]["maxWristSwingDeg"] = max(stats[label_key]["maxWristSwingDeg"], swing_deg)
                if twist_deg > max_wrist_twist or swing_deg > max_wrist_swing:
                    violations["wristRomViolations"].append({
                        "frame": fr,
                        "side": side,
                        "wristAxialTwistDeg": round(twist_deg, 2),
                        "wristSwingDeg": round(swing_deg, 2),
                    })

                # 肩胛/胸廓冠状面 3D 深度检查：手腕相对胸心的前向投影比
                rel_wr = _vec3_sub(wr_p, chest_pos)
                fwd_ratio = _vec3_dot(rel_wr, chest_fwd) / arm_len
                stats[label_key]["minChestForwardRatio"] = min(stats[label_key]["minChestForwardRatio"], fwd_ratio)
                if fwd_ratio < -max_behind_chest_ratio:
                    violations["coronalDepthViolations"].append({
                        "frame": fr,
                        "side": side,
                        "wristForwardOverArmLen": round(fwd_ratio, 3),
                        "threshold": round(-max_behind_chest_ratio, 3),
                    })

            # 3. 双腿膝盖弯曲度与 3D 质心（COM）支撑面检查
            for side, th_s, sh_s, ak_s in (("L", "thigh_l", "shin_l", "ankle_l"), ("R", "thigh_r", "shin_r", "ankle_r")):
                if th_s in cur_w and sh_s in cur_w and ak_s in cur_w:
                    v1 = _vec3_unit(_vec3_sub(cur_w[sh_s][0], cur_w[th_s][0]))
                    v2 = _vec3_unit(_vec3_sub(cur_w[ak_s][0], cur_w[sh_s][0]))
                    knee_bend_deg = math.degrees(math.acos(max(-1.0, min(1.0, _vec3_dot(v1, v2)))))
                    if knee_bend_deg > max_knee_flexion:
                        violations["kneeHingeViolations"].append({
                            "frame": fr,
                            "side": side,
                            "bendDeg": round(knee_bend_deg, 2),
                        })

            if "ankle_l" in cur_w and "ankle_r" in cur_w:
                pel_p = cur_w["pelvis"][0]
                com = [
                    0.45 * pel_p[0] + 0.35 * chest_pos[0] + 0.20 * head_pos[0],
                    0.45 * pel_p[1] + 0.35 * chest_pos[1] + 0.20 * head_pos[1],
                    0.45 * pel_p[2] + 0.35 * chest_pos[2] + 0.20 * head_pos[2],
                ]
                al = cur_w["ankle_l"][0]
                ar = cur_w["ankle_r"][0]
                foot_span = max(0.25, math.hypot(al[0] - ar[0], al[2] - ar[2]))
                mid_x, mid_z = 0.5 * (al[0] + ar[0]), 0.5 * (al[2] + ar[2])
                com_offset = math.hypot(com[0] - mid_x, com[2] - mid_z)
                if com_offset > foot_span * 1.15:
                    violations["balanceWarnings"].append({
                        "frame": fr,
                        "comHorizontalOffset": round(com_offset, 3),
                        "footSpan": round(foot_span, 3),
                    })

    # 对每类违例按严重度截取前 25 条返回，保持报告精炼可读
    total_hard_violations = (
        len(violations["wristRomViolations"])
        + len(violations["elbowHingeViolations"])
        + len(violations["kneeHingeViolations"])
        + len(violations["coronalDepthViolations"])
        + len(violations["headNeckViolations"])
    )
    trimmed_violations = {k: v[:25] for k, v in violations.items()}
    violation_counts = {k: len(v) for k, v in violations.items()}
    rounded_stats = {
        group: {mk: round(mv, 3) for mk, mv in mdict.items()}
        for group, mdict in stats.items()
    }
    return {
        "passed": total_hard_violations == 0,
        "sampledFrameCount": len(sample_frames),
        "frameRange": [f_start, f_end],
        "resolvedSkeleton": resolved,
        "thresholds": {
            "maxWristTwistDeg": max_wrist_twist,
            "maxWristSwingDeg": max_wrist_swing,
            "maxElbowFlexionDeg": max_elbow_flexion,
            "maxKneeFlexionDeg": max_knee_flexion,
            "maxBehindChestRatio": max_behind_chest_ratio,
            "maxHeadPitchDeg": max_head_pitch,
        },
        "summaryMetrics": rounded_stats,
        "violationCounts": violation_counts,
        "violations": trimmed_violations,
    }


def _unwrap_angle_deg_series(values):
    """对连续帧欧拉角序列执行相邻帧最短路径解缠绕，消除 ±360° 跳变。"""
    if not values:
        return []
    out = [float(values[0])]
    for val in values[1:]:
        prev = out[-1]
        cand = float(val)
        while cand - prev > 180.0:
            cand -= 360.0
        while cand - prev < -180.0:
            cand += 360.0
        out.append(cand)
    return out


def _matches_any_pattern(name, patterns):
    return any(fnmatch.fnmatchcase(name, pat) for pat in patterns)


def _transfer_animation(payload):
    """在控制器绑定母场景与游戏导出/服装场景之间跨命名空间烘焙提取或无损投射骨骼动画（默认自动过滤 Tail* 与 hair* 动力学骨）。"""
    mode = payload.get("mode")
    if mode not in ("export_baked_skeleton", "apply_to_skeleton"):
        raise BridgeError("mode 必须是 'export_baked_skeleton' 或 'apply_to_skeleton'。")

    exclude_patterns = payload.get("exclude_patterns", ["Tail*", "hair*"])
    if not isinstance(exclude_patterns, list) or any(not isinstance(p, str) or not p for p in exclude_patterns):
        raise BridgeError("exclude_patterns 必须是非空通配符字符串数组（如 ['Tail*', 'hair*']）。")

    if mode == "export_baked_skeleton":
        destination = _safe_subdir_destination("snapshots", payload.get("filename"), ".anim.json")
        if destination.exists():
            raise BridgeError(f"目标动画快照已存在，Bridge 严禁覆盖：{destination}")
        skel_root = _existing_transform(payload.get("skeleton_root"), "skeleton_root")
        if cmds.nodeType(skel_root) != "joint":
            raise BridgeError(f"skeleton_root 必须是骨骼根节点（joint）：{skel_root}")

        time_info = _get_time_info({})
        f_start = int(round(_finite_number(payload.get("frame_start", time_info["playbackMin"]), "frame_start")))
        f_end = int(round(_finite_number(payload.get("frame_end", time_info["playbackMax"]), "frame_end")))
        if f_start >= f_end:
            raise BridgeError("frame_start 必须小于 frame_end。")

        descendants = cmds.listRelatives(skel_root, allDescendents=True, fullPath=True, type="joint") or []
        candidate_joints = [skel_root] + sorted(descendants)
        included_joints = []
        skipped_joints = []
        for jnt in candidate_joints:
            canonical = jnt.rsplit("|", 1)[-1].split(":")[-1]
            if _matches_any_pattern(canonical, exclude_patterns):
                skipped_joints.append(jnt)
            else:
                included_joints.append(jnt)

        frames = list(range(f_start, f_end + 1))
        sampled = {jnt: {"rotateX": [], "rotateY": [], "rotateZ": []} for jnt in included_joints}
        for attr_t in ("translateX", "translateY", "translateZ"):
            sampled[skel_root][attr_t] = []

        with _without_undo_and_restore_time(f_start):
            for fr in frames:
                cmds.currentTime(fr, edit=True, update=True)
                for attr_t in ("translateX", "translateY", "translateZ"):
                    sampled[skel_root][attr_t].append(float(cmds.getAttr(f"{skel_root}.{attr_t}")))
                for jnt in included_joints:
                    for attr_r in ("rotateX", "rotateY", "rotateZ"):
                        sampled[jnt][attr_r].append(float(cmds.getAttr(f"{jnt}.{attr_r}")))

        objects_out = {}
        canonical_map = {}
        total_keys = 0
        for jnt in included_joints:
            canonical = jnt.rsplit("|", 1)[-1].split(":")[-1]
            attr_records = {}
            for attr, series in sampled[jnt].items():
                clean_series = _unwrap_angle_deg_series(series) if attr.startswith("rotate") else series
                keys = [
                    {
                        "time": float(fr),
                        "value": round(float(val), 5),
                        "inTangentType": "auto",
                        "outTangentType": "auto",
                        "inAngle": 0.0,
                        "outAngle": 0.0,
                        "inWeight": 1.0,
                        "outWeight": 1.0,
                        "lock": True,
                    }
                    for fr, val in zip(frames, clean_series)
                ]
                total_keys += len(keys)
                attr_records[attr] = {
                    "staticValue": round(float(clean_series[0]), 5),
                    "curve": {
                        "curve": "bridge_transferred",
                        "curveType": "animCurveTA" if attr.startswith("rotate") else "animCurveTL",
                        "preInfinity": "constant",
                        "postInfinity": "constant",
                        "weightedTangents": False,
                        "keyCount": len(keys),
                        "keys": keys,
                    },
                }
            objects_out[jnt] = attr_records
            canonical_map[canonical] = attr_records

        bundle = {
            "schemaVersion": "maya-codex-bridge-anim-snapshot/1.0",
            "bridgeVersion": PLUGIN_VERSION,
            "timeInfo": time_info,
            "excludePatterns": exclude_patterns,
            "objects": objects_out,
            "canonicalJointMap": canonical_map,
        }
        destination.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {
            "mode": "export_baked_skeleton",
            "snapshot": str(destination),
            "exportedJointCount": len(included_joints),
            "excludedDynamicJointCount": len(skipped_joints),
            "frameRange": [f_start, f_end],
            "keyframeCount": total_keys,
        }

    # mode == "apply_to_skeleton"：按规范短骨骼名自动跨越命名空间无损写入目标场景变形骨架
    snapshot_path = _safe_subdir_destination("snapshots", payload.get("filename"), ".anim.json")
    if not snapshot_path.is_file():
        raise BridgeError(f"找不到指定的动画快照文件：{snapshot_path}")
    bundle = json.loads(snapshot_path.read_text(encoding="utf-8"))
    if bundle.get("schemaVersion") != "maya-codex-bridge-anim-snapshot/1.0":
        raise BridgeError("动画快照版本不受支持。")

    canonical_source = dict(bundle.get("canonicalJointMap") or {})
    if not canonical_source:
        for dag_key, rec in (bundle.get("objects") or {}).items():
            cname = dag_key.rsplit("|", 1)[-1].split(":")[-1]
            canonical_source[cname] = rec

    target_root = _existing_transform(payload["target_root"], "target_root") if payload.get("target_root") is not None else None
    raw_ns = payload.get("target_namespace")
    ns_prefix = f"{raw_ns.strip().strip(':')}:" if isinstance(raw_ns, str) and raw_ns.strip() else None

    scene_joints = cmds.ls(type="joint", long=True) or []
    target_by_canonical = {}
    for jnt in scene_joints:
        if "|MotionSystem|" in jnt or "|FitSkeleton|" in jnt:
            continue
        if target_root and not (jnt == target_root or jnt.startswith(f"{target_root}|")):
            continue
        short = jnt.rsplit("|", 1)[-1]
        if ns_prefix and not short.startswith(ns_prefix):
            continue
        canonical = short.split(":")[-1]
        if _matches_any_pattern(canonical, exclude_patterns):
            continue
        prev = target_by_canonical.get(canonical)
        if prev is None or ("|DeformationSystem|" in jnt and "|DeformationSystem|" not in prev):
            target_by_canonical[canonical] = jnt

    matched_joints = []
    restored_plugs = []
    with _atomic_undo_chunk("MayaCodexBridgeTransferAnimation") as state:
        state["mutated"] = True
        for canonical, attr_records in canonical_source.items():
            if _matches_any_pattern(canonical, exclude_patterns):
                continue
            dst_joint = target_by_canonical.get(canonical)
            if dst_joint is None:
                continue
            matched_joints.append(dst_joint)
            rot_curves = []
            for attr, record in attr_records.items():
                try:
                    plug = _validate_writable_plug(dst_joint, attr)
                except BridgeError:
                    continue
                cmds.cutKey(plug, clear=True)
                saved_curve = record.get("curve")
                if saved_curve and saved_curve.get("keys"):
                    for key in saved_curve["keys"]:
                        cmds.setKeyframe(dst_joint, attribute=attr, time=(key["time"], key["time"]), value=key["value"])
                    curves = _connected_anim_curves(dst_joint, attr)
                    if curves:
                        cmds.keyTangent(
                            curves[0],
                            edit=True,
                            inTangentType="auto",
                            outTangentType="auto",
                        )
                        if attr in ("rotateX", "rotateY", "rotateZ"):
                            rot_curves.append(curves[0])
                else:
                    cmds.setAttr(plug, record["staticValue"])
                restored_plugs.append(plug)
            if rot_curves and hasattr(cmds, "filterCurve"):
                try:
                    cmds.filterCurve(*rot_curves, filter="euler")
                except Exception:
                    pass
        if hasattr(cmds, "currentTime"):
            cmds.currentTime(float(cmds.currentTime(query=True)), edit=True, update=True)

    return {
        "mode": "apply_to_skeleton",
        "snapshot": str(snapshot_path),
        "matchedJointCount": len(matched_joints),
        "restoredPlugCount": len(restored_plugs),
        "excludePatterns": exclude_patterns,
    }


ACTION_HANDLERS = {
    "maya_status": _status,
    "maya_get_selection": _get_selection,
    "maya_scene_summary": _scene_summary,
    "maya_get_mesh_geometry": _mesh_geometry,
    "maya_get_skin_joints": _skin_joints,
    "maya_get_bind_pose_diagnostics": _bind_pose_diagnostics,
    "maya_repair_bind_pose": _repair_bind_pose,
    "maya_get_uvs": _get_uvs,
    "maya_set_uvs": _set_uvs,
    "maya_export_uv_snapshot": _export_uv_snapshot,
    "maya_create_mesh": _create_mesh,
    "maya_create_group": _create_group,
    "maya_delete_failed_tuxedo_draft": _delete_failed_tuxedo_draft,
    "maya_create_tuxedo_blockout": _create_tuxedo_blockout,
    "maya_assign_material": _assign_material,
    "maya_assign_file_texture": _assign_file_texture,
    "maya_set_transform": _set_transform,
    "maya_parent": _parent,
    "maya_bind_skin": _bind_skin,
    "maya_copy_skin_weights": _copy_skin_weights,
    "maya_export_fbx": _export_fbx,
    # v0.3.0 新增角色动画、空间审片、双速 Playblast 与独立复导验证工具集
    "maya_get_time_info": _get_time_info,
    "maya_set_time_info": _set_time_info,
    "maya_list_rig_controls": _list_rig_controls,
    "maya_get_channel_attributes": _get_channel_attributes,
    "maya_set_attributes": _set_attributes,
    "maya_get_keyframes": _get_keyframes,
    "maya_set_keyframes": _set_keyframes,
    "maya_delete_keyframes": _delete_keyframes,
    "maya_get_anim_curves": _get_anim_curves,
    "maya_set_anim_curve_tangents": _set_anim_curve_tangents,
    "maya_euler_filter": _euler_filter,
    "maya_bake_animation": _bake_animation,
    "maya_project_to_camera": _project_to_camera,
    "maya_analyze_motion_trajectories": _analyze_motion_trajectories,
    "maya_check_mesh_clearance": _check_mesh_clearance,
    "maya_snapshot_animation": _snapshot_animation,
    "maya_diff_or_restore_animation": _diff_or_restore_animation,
    "maya_capture_viewport": _capture_viewport,
    "maya_playblast": _playblast,
    "maya_verify_exported_fbx": _verify_exported_fbx,
    "maya_save_scene_as": _save_scene_as,
    "maya_undo": _undo_last_action,
    # v0.4.0 新增显示层播放修复、白名单 FBX 导入、非破坏道具约束、3D 生物力学硬限位校验与跨命名空间骨骼迁移
    "maya_set_display_layers": _set_display_layers,
    "maya_import_fbx": _import_fbx,
    "maya_attach_prop": _attach_prop,
    "maya_audit_biomechanics": _audit_biomechanics,
    "maya_transfer_animation": _transfer_animation,
}


def _execute_action(action, payload):
    if action not in ACTION_HANDLERS:
        raise BridgeError(f"不允许的 Bridge 操作：{action}")
    if not isinstance(payload, dict):
        raise BridgeError("payload 必须是对象。")
    return ACTION_HANDLERS[action](payload)


def _dispatch_socket_action(action, payload):
    """在 Socket 后台线程中拆分主线程 Maya API 调用与外部重型子进程（ffmpeg / mayapy），防止阻塞 Maya UI。"""
    if action not in ACTION_HANDLERS:
        raise BridgeError(f"不允许的 Bridge 操作：{action}")
    if not isinstance(payload, dict):
        raise BridgeError("payload 必须是对象。")
    if action == "maya_playblast":
        capture_ctx = maya_utils.executeInMainThreadWithResult(lambda: _playblast_capture_frames_main_thread(payload))
        return _playblast_encode_videos_worker(capture_ctx)
    if action == "maya_verify_exported_fbx":
        prep_ctx = maya_utils.executeInMainThreadWithResult(lambda: _verify_fbx_prepare_main_thread(payload))
        return _verify_fbx_run_worker(prep_ctx)
    return maya_utils.executeInMainThreadWithResult(lambda: _execute_action(action, payload))


class _BridgeRequestHandler(socketserver.StreamRequestHandler):
    def handle(self):
        raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
        if not raw:
            return
        if len(raw) > MAX_REQUEST_BYTES:
            self._respond(False, error="请求超过安全大小限制。")
            return
        try:
            request = json.loads(raw.decode("utf-8"))
            config = _load_config()
            if not hmac.compare_digest(str(request.get("token", "")), config["token"]):
                raise BridgeError("Bridge 鉴权失败。")
            action = request.get("action")
            payload = request.get("payload", {})
            result = _dispatch_socket_action(action, payload)
            self._respond(True, result=result)
        except (BridgeError, ValueError, TypeError, json.JSONDecodeError, RuntimeError) as error:
            self._respond(False, error=str(error))
        except Exception as error:  # Avoid crashing Maya for an unexpected client request.
            self._respond(False, error=f"Bridge 内部错误：{type(error).__name__}: {error}")

    def _respond(self, ok, result=None, error=None):
        response = {"ok": ok}
        if ok:
            response["result"] = result if result is not None else {}
        else:
            response["error"] = error or "Bridge 操作失败。"
        self.wfile.write(json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n")
        self.wfile.flush()


class _LoopbackServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _BridgeService:
    def __init__(self, port):
        self._server = _LoopbackServer(("127.0.0.1", port), _BridgeRequestHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="MayaCodexBridge", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class _BridgeStatusCommand(ompx.MPxCommand):
    def doIt(self, _args):
        status = _status({})
        self.setResult(json.dumps(status, ensure_ascii=False))


def _command_creator():
    return ompx.asMPxPtr(_BridgeStatusCommand())


def initializePlugin(plugin_object):
    global _SERVICE
    # Maya passes the scripted plug-in entry point an API 1.0 MObject.  Mesh
    # creation below remains on API 2.0, but command registration must use the
    # matching API 1.0 proxy classes or Maya 2027 rejects the plug-in at load.
    plugin = ompx.MFnPlugin(plugin_object, "MonkeyNote local tools", PLUGIN_VERSION, "Any")
    plugin.registerCommand("mayaCodexBridgeStatus", _command_creator)
    config = _load_config()
    _SERVICE = _BridgeService(config["port"])
    _SERVICE.start()
    om1.MGlobal.displayInfo(f"Maya Codex Bridge {PLUGIN_VERSION} 已启动：仅本机 127.0.0.1:{config['port']}，使用 Maya Python API。")


def uninitializePlugin(plugin_object):
    global _SERVICE
    if _SERVICE is not None:
        _SERVICE.stop()
        _SERVICE = None
    plugin = ompx.MFnPlugin(plugin_object)
    plugin.deregisterCommand("mayaCodexBridgeStatus")
    om1.MGlobal.displayInfo("Maya Codex Bridge 已停止。")
