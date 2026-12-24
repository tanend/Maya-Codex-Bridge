#!/usr/bin/env python3
"""角色动画、相机投影、逐帧轨迹、网格留缝、快照防污染、双速 MP4 与预览物隔离回归测试。"""

import base64
import importlib.util
import json
import math
import os
import struct
import sys
import tempfile
import types
import zlib
from pathlib import Path


PLUGIN = Path(__file__).resolve().parents[1] / "maya" / "maya_codex_bridge.py"


def _make_test_png(width=64, height=64):
    """生成合法 64x64 RGB PNG（满足 libx264 最小宏块尺寸要求）用于离线验证 ffmpeg 双速 MP4 封装。"""
    raw = b"".join(b"\x00" + b"\x38\x74\xb8" * width for _ in range(height))

    def _chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


TINY_PNG = _make_test_png(64, 64)


class FakePoint:
    """模拟 OpenMaya MPoint。"""

    def __init__(self, x, y, z):
        self.x = float(x)
        self.y = float(y)
        self.z = float(z)


class FakeAnimMeshFn:
    """模拟随时间变形的蒙皮/道具 MFnMesh。"""

    def __init__(self, points_by_frame, faces):
        self._points_by_frame = points_by_frame
        self._faces = faces
        self.current_frame_getter = lambda: 1.0

    def getPoints(self, _space):
        frame = int(round(self.current_frame_getter()))
        pts = self._points_by_frame.get(frame, self._points_by_frame[min(self._points_by_frame)])
        return [FakePoint(*p) for p in pts]

    def getVertices(self):
        counts = [len(f) for f in self._faces]
        connects = [idx for f in self._faces for idx in f]
        return counts, connects


def _make_row_matrix(tx=0.0, ty=0.0, tz=0.0, ry_deg=0.0):
    """构造绕 Y 轴旋转 + 平移的 Maya 行主序 4x4 矩阵。"""
    rad = math.radians(ry_deg)
    c, s = math.cos(rad), math.sin(rad)
    return [
        c, 0.0, -s, 0.0,
        0.0, 1.0, 0.0, 0.0,
        s, 0.0, c, 0.0,
        float(tx), float(ty), float(tz), 1.0,
    ]


class FakeAnimCmds:
    """面向动画与审片工具链的轻量级 Maya cmds 模拟器。"""

    def __init__(self):
        self.time_unit = "ntsc"
        self.current_frame = 1.0
        self.play_min = 1.0
        self.play_max = 24.0
        self.anim_start = 1.0
        self.anim_end = 24.0
        self.undo_chunks = []
        self.undo_called = 0
        self.selection = ["|Rig|Hand_R_ctrl"]

        self.nodes = {
            "|Rig": "transform",
            "|Rig|Hand_R_ctrl": "transform",
            "|Rig|Hand_R_ctrl|Hand_R_ctrlShape": "nurbsCurve",
            "|Rig|Foot_L_jnt": "joint",
            "|ShotCam": "transform",
            "|ShotCam|ShotCamShape": "camera",
            "|PreviewGrp": "transform",
            "|PreviewGrp|blackboard_preview": "transform",
            "|PreviewGrp|KeyLight": "transform",
            "|PreviewGrp|KeyLight|KeyLightShape": "directionalLight",
            "|Geo|Stick": "transform",
            "|Geo|Stick|StickShape": "mesh",
            "|Geo|Palm": "transform",
            "|Geo|Palm|PalmShape": "mesh",
        }
        self.parents = {
            "|Rig|Hand_R_ctrl": "|Rig",
            "|Rig|Hand_R_ctrl|Hand_R_ctrlShape": "|Rig|Hand_R_ctrl",
            "|Rig|Foot_L_jnt": "|Rig",
            "|ShotCam|ShotCamShape": "|ShotCam",
            "|PreviewGrp|blackboard_preview": "|PreviewGrp",
            "|PreviewGrp|KeyLight": "|PreviewGrp",
            "|PreviewGrp|KeyLight|KeyLightShape": "|PreviewGrp|KeyLight",
            "|Geo|Stick|StickShape": "|Geo|Stick",
            "|Geo|Palm|PalmShape": "|Geo|Palm",
        }
        self.keyable_attrs = {
            "|Rig|Hand_R_ctrl": ["translateX", "translateY", "translateZ", "rotateX", "rotateY", "rotateZ"],
            "|Rig|Foot_L_jnt": ["translateX", "translateY", "translateZ", "rotateX", "rotateY", "rotateZ"],
        }
        self.locked_plugs = {"|Rig|Hand_R_ctrl.translateZ"}
        self.static_values = {}
        # curves: plug -> {time_float: {"value": float, "in": str, "out": str}}
        self.curves = {}
        self.curve_nodes = {}
        self.curve_infinity = {}
        self._curve_seq = 0
        # 自定义逐帧矩阵钩子：(node, frame) -> (world_mat, local_mat)
        self.frame_matrices = {}

    def objExists(self, name):
        if "." in name:
            node, attr = name.split(".", 1)
            if node in self.nodes:
                if attr in ("rotateOrder", "worldMatrix[0]", "matrix", "worldInverseMatrix[0]", "preInfinity", "postInfinity"):
                    return True
                return attr in self.keyable_attrs.get(node, [])
            if node in self.curve_infinity and attr in ("preInfinity", "postInfinity"):
                return True
            return False
        return name in self.nodes or name in self.curve_infinity

    def nodeType(self, name):
        if name in self.curve_infinity:
            return "animCurveTA"
        return self.nodes[name]

    def ls(self, *values, **kwargs):
        if kwargs.get("selection"):
            return list(self.selection)
        t_filter = kwargs.get("type")
        if t_filter:
            if values:
                items = values[0] if isinstance(values[0], (list, tuple)) else list(values)
                return [x for x in items if self.nodeType(x).startswith(t_filter)]
            return [k for k, v in self.nodes.items() if v == t_filter]
        if values:
            return [values[0]] if self.objExists(values[0]) else []
        return list(self.nodes.keys())

    def listRelatives(self, node, **kwargs):
        if kwargs.get("parent"):
            p = self.parents.get(node)
            return [p] if p else []
        if kwargs.get("shapes"):
            t_filter = kwargs.get("type")
            res = [k for k, p in self.parents.items() if p == node and self.nodes[k] in ("mesh", "camera", "nurbsCurve", "directionalLight")]
            if t_filter:
                res = [k for k in res if self.nodes[k] == t_filter]
            return res
        if kwargs.get("allDescendents"):
            prefix = f"{node}|"
            return [k for k in self.nodes if k.startswith(prefix)]
        return []

    def listHistory(self, target, **_kwargs):
        return [self.curve_nodes[target]] if target in self.curve_nodes else []

    def listConnections(self, target, **kwargs):
        ctype = kwargs.get("type")
        if ctype == "animCurve":
            if target in self.curve_nodes:
                return [self.curve_nodes[target]]
            return [c for p, c in self.curve_nodes.items() if p.startswith(f"{target}.")]
        return []

    def listAttr(self, node, **kwargs):
        if kwargs.get("keyable"):
            return list(self.keyable_attrs.get(node, []))
        return []

    def attributeQuery(self, _attr, **_kwargs):
        if _kwargs.get("listDefault"):
            return [0.0]
        return False

    def currentUnit(self, **kwargs):
        if kwargs.get("query"):
            return self.time_unit
        if "time" in kwargs:
            self.time_unit = kwargs["time"]
        return self.time_unit

    def currentTime(self, *args, **kwargs):
        if kwargs.get("query"):
            return self.current_frame
        if args:
            self.current_frame = float(args[0])
        return self.current_frame

    def playbackOptions(self, **kwargs):
        if kwargs.get("query"):
            if kwargs.get("minTime"):
                return self.play_min
            if kwargs.get("maxTime"):
                return self.play_max
            if kwargs.get("animationStartTime"):
                return self.anim_start
            if kwargs.get("animationEndTime"):
                return self.anim_end
            if kwargs.get("playbackSpeed"):
                return 1.0
        if "minTime" in kwargs:
            self.play_min = float(kwargs["minTime"])
        if "maxTime" in kwargs:
            self.play_max = float(kwargs["maxTime"])
        if "animationStartTime" in kwargs:
            self.anim_start = float(kwargs["animationStartTime"])
        if "animationEndTime" in kwargs:
            self.anim_end = float(kwargs["animationEndTime"])
        return self.play_min

    def undoInfo(self, **kwargs):
        if kwargs.get("query"):
            if kwargs.get("stateWithoutFlush"):
                return True
            if kwargs.get("undoQueueEmpty"):
                return len(self.undo_chunks) == 0
            if kwargs.get("undoName"):
                return self.undo_chunks[-1] if self.undo_chunks else ""
        if kwargs.get("openChunk"):
            self.undo_chunks.append(kwargs.get("chunkName", "chunk"))
        return True

    def undo(self):
        self.undo_called += 1
        if self.undo_chunks:
            self.undo_chunks.pop()

    def xform(self, node, **_kwargs):
        mat = self.getAttr(f"{node}.worldMatrix[0]")
        return [mat[12], mat[13], mat[14]]

    def exactWorldBoundingBox(self, *_targets):
        return [-10.0, 0.0, -10.0, 10.0, 20.0, 10.0]

    def camera(self, _cam_shape, **kwargs):
        if kwargs.get("orthographic"):
            return False
        if kwargs.get("focalLength"):
            return 35.0
        if kwargs.get("horizontalFilmAperture"):
            return 1.41732
        if kwargs.get("verticalFilmAperture"):
            return 0.79724
        if kwargs.get("filmFit"):
            return "horizontal"
        if kwargs.get("overscan"):
            return 1.0
        return 0.0

    def getAttr(self, plug, **kwargs):
        if kwargs.get("lock"):
            return plug in self.locked_plugs
        if kwargs.get("keyable"):
            node, attr = plug.split(".", 1)
            return attr in self.keyable_attrs.get(node, [])
        if kwargs.get("type"):
            return "doubleLinear"
        if plug.endswith(".rotateOrder"):
            return 0
        if plug.endswith(".preInfinity"):
            cnode = plug.split(".", 1)[0]
            return self.curve_infinity.get(cnode, ("constant", "constant"))[0]
        if plug.endswith(".postInfinity"):
            cnode = plug.split(".", 1)[0]
            return self.curve_infinity.get(cnode, ("constant", "constant"))[1]
        if plug == "|ShotCam.worldInverseMatrix[0]":
            # 相机位于世界 (0, 10, 100) 朝向 -Z，因此逆矩阵平移为 (0, -10, -100)
            return _make_row_matrix(0.0, -10.0, -100.0, 0.0)
        if plug.endswith(".worldMatrix[0]") or plug.endswith(".matrix"):
            node = plug.split(".", 1)[0]
            key = (node, int(round(self.current_frame)))
            if key in self.frame_matrices:
                wmat, lmat = self.frame_matrices[key]
                return wmat if plug.endswith(".worldMatrix[0]") else lmat
            ry = self._eval_plug(f"{node}.rotateY")
            tx = self._eval_plug(f"{node}.translateX")
            ty = self._eval_plug(f"{node}.translateY")
            tz = self._eval_plug(f"{node}.translateZ")
            return _make_row_matrix(tx, ty, tz, ry)
        return self._eval_plug(plug)

    def _eval_plug(self, plug):
        if plug in self.curves and self.curves[plug]:
            f_map = self.curves[plug]
            t_round = round(self.current_frame, 4)
            if t_round in f_map:
                return f_map[t_round]["value"]
            nearest = min(f_map, key=lambda k: abs(k - self.current_frame))
            return f_map[nearest]["value"]
        return self.static_values.get(plug, 0.0)

    def setAttr(self, plug, *values, **_kwargs):
        self.static_values[plug] = values[0] if len(values) == 1 else list(values)

    def _resolve_plug_from_curve_or_plug(self, target):
        for p, c in self.curve_nodes.items():
            if c == target:
                return p
        return target

    def setKeyframe(self, obj, **kwargs):
        attr = kwargs["attribute"]
        plug = f"{obj}.{attr}"
        t_pair = kwargs.get("time", (self.current_frame, self.current_frame))
        t_val = round(float(t_pair[0]), 4)
        val = float(kwargs.get("value", self.static_values.get(plug, 0.0)))
        self.curves.setdefault(plug, {})[t_val] = {"value": val, "in": "auto", "out": "auto"}
        if plug not in self.curve_nodes:
            self._curve_seq += 1
            cname = f"animCurve_{self._curve_seq}"
            self.curve_nodes[plug] = cname
            self.curve_infinity[cname] = ("constant", "constant")
        return 1

    def cutKey(self, target, **kwargs):
        t_range = kwargs.get("time")
        plugs = [target] if "." in target else [p for p in self.curves if p.startswith(f"{target}.")]
        removed = 0
        for p in plugs:
            if p not in self.curves:
                continue
            if t_range is None:
                removed += len(self.curves[p])
                self.curves[p].clear()
                self.curve_nodes.pop(p, None)
            else:
                r0, r1 = float(t_range[0]), float(t_range[1])
                to_del = [t for t in self.curves[p] if r0 - 1e-5 <= t <= r1 + 1e-5]
                for t in to_del:
                    del self.curves[p][t]
                    removed += 1
        return removed

    def keyframe(self, target, **kwargs):
        plug = self._resolve_plug_from_curve_or_plug(target)
        f_map = self.curves.get(plug, {})
        t_range = kwargs.get("time")
        times = sorted(f_map.keys())
        if t_range is not None:
            times = [t for t in times if float(t_range[0]) - 1e-5 <= t <= float(t_range[1]) + 1e-5]
        if kwargs.get("timeChange") and kwargs.get("valueChange"):
            out = []
            for t in times:
                out.extend([t, f_map[t]["value"]])
            return out
        if kwargs.get("timeChange"):
            return times
        if kwargs.get("valueChange"):
            return [f_map[t]["value"] for t in times]
        return []

    def keyTangent(self, target, **kwargs):
        plug = self._resolve_plug_from_curve_or_plug(target)
        f_map = self.curves.get(plug, {})
        t_range = kwargs.get("time")
        times = sorted(f_map.keys())
        if t_range is not None:
            times = [t for t in times if float(t_range[0]) - 1e-5 <= t <= float(t_range[1]) + 1e-5]
        if kwargs.get("query"):
            if kwargs.get("weightedTangents"):
                return [False]
            if kwargs.get("inTangentType") and kwargs.get("outTangentType"):
                out = []
                for t in times:
                    out.extend([f_map[t]["in"], f_map[t]["out"]])
                return out
            if kwargs.get("inTangentType"):
                return [f_map[t]["in"] for t in times]
            if kwargs.get("outTangentType"):
                return [f_map[t]["out"] for t in times]
            if kwargs.get("inAngle") or kwargs.get("outAngle"):
                return [0.0 for _ in times]
            if kwargs.get("inWeight") or kwargs.get("outWeight"):
                return [1.0 for _ in times]
            if kwargs.get("lock"):
                return [True for _ in times]
        if kwargs.get("edit"):
            for t in times:
                if "inTangentType" in kwargs:
                    f_map[t]["in"] = kwargs["inTangentType"]
                if "outTangentType" in kwargs:
                    f_map[t]["out"] = kwargs["outTangentType"]
        return []

    def setInfinity(self, curve, **kwargs):
        pre, post = self.curve_infinity.get(curve, ("constant", "constant"))
        if "preInfinite" in kwargs:
            pre = kwargs["preInfinite"]
        if "postInfinite" in kwargs:
            post = kwargs["postInfinite"]
        self.curve_infinity[curve] = (pre, post)

    def filterCurve(self, *curves, **_kwargs):
        # 模拟 Euler Filter 把 +355° 跳变修正为 -5°
        for c in curves:
            plug = self._resolve_plug_from_curve_or_plug(c)
            for _t, entry in self.curves.get(plug, {}).items():
                if entry["value"] > 180.0:
                    entry["value"] -= 360.0

    def loadPlugin(self, *_args, **_kwargs):
        return True

    def select(self, *_args, **_kwargs):
        return None


def _load_bridge(fake_cmds):
    maya = types.ModuleType("maya")
    maya_api = types.ModuleType("maya.api")
    om2 = types.ModuleType("maya.api.OpenMaya")
    om2.MSpace = type("MSpace", (), {"kWorld": 4})
    mel = types.ModuleType("maya.mel")
    mel.eval = lambda _script: None
    utils = types.ModuleType("maya.utils")
    om1 = types.ModuleType("maya.OpenMaya")
    ompx = types.ModuleType("maya.OpenMayaMPx")
    ompx.MPxCommand = type("MPxCommand", (), {})
    ompx.MFnPlugin = type("MFnPlugin", (), {})
    ompx.asMPxPtr = lambda value: value
    om1.MGlobal = type("MGlobal", (), {"displayInfo": staticmethod(lambda _value: None)})
    maya_api.OpenMaya = om2
    maya.api = maya_api
    maya.cmds = fake_cmds
    maya.mel = mel
    maya.utils = utils
    maya.OpenMaya = om1
    maya.OpenMayaMPx = ompx
    for name, module in {
        "maya": maya,
        "maya.api": maya_api,
        "maya.api.OpenMaya": om2,
        "maya.cmds": fake_cmds,
        "maya.mel": mel,
        "maya.utils": utils,
        "maya.OpenMaya": om1,
        "maya.OpenMayaMPx": ompx,
    }.items():
        sys.modules[name] = module
    spec = importlib.util.spec_from_file_location("maya_codex_bridge_anim_test", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        export_dir = tmp_path / "exports"
        export_dir.mkdir()
        cfg_path = tmp_path / "config.json"
        cfg_path.write_text(
            json.dumps({"token": "test-secret-token", "port": 17321, "export_root": str(export_dir), "texture_roots": [str(export_dir)]}),
            encoding="utf-8",
        )
        os.environ["MAYA_CODEX_BRIDGE_CONFIG"] = str(cfg_path)

        fake_cmds = FakeAnimCmds()
        bridge = _load_bridge(fake_cmds)

        # 1. 验证时间轴与音游 BPM 节拍网格
        t_info = bridge._execute_action("maya_get_time_info", {"bpm": 120.0, "beats_per_bar": 4})
        assert t_info["fps"] == 30.0
        assert t_info["rhythmGrid"]["framesPerBeat"] == 15.0
        assert t_info["rhythmGrid"]["beatMarkers"][1]["nearestFrame"] == 16

        # 2. 验证 Rig 控制器扫描与锁定属性保护
        rig_info = bridge._execute_action("maya_list_rig_controls", {"root": "|Rig"})
        assert rig_info["totalMatched"] == 2
        try:
            bridge._execute_action("maya_set_attributes", {"edits": [{"object": "|Rig|Hand_R_ctrl", "attributes": {"translateZ": 5.0}}]})
            raise AssertionError("应当拒绝修改已锁定属性 translateZ")
        except bridge.BridgeError as err:
            assert "锁定" in str(err)

        # 3. 验证批量打关键帧、快照备份与受保护片段防污染校验（Skill 核心要求）
        bridge._execute_action(
            "maya_set_keyframes",
            {
                "keyframes": [
                    {"object": "|Rig|Hand_R_ctrl", "attribute": "rotateX", "time": 1, "value": 0.0},
                    {"object": "|Rig|Hand_R_ctrl", "attribute": "rotateY", "time": 1, "value": 10.0, "out_tangent": "clamped"},
                    {"object": "|Rig|Hand_R_ctrl", "attribute": "rotateY", "time": 12, "value": 355.0, "out_tangent": "spline"},
                    {"object": "|Rig|Hand_R_ctrl", "attribute": "rotateY", "time": 24, "value": 10.0},
                ]
            },
        )
        snap = bridge._execute_action("maya_snapshot_animation", {"filename": "take01_base", "objects": ["|Rig|Hand_R_ctrl"]})
        assert snap["curveCount"] == 2

        # 修改第 12 帧后校验受保护片段 [1, 5] 未被污染，而若把 [10, 15] 列为保护区间则精准报警
        bridge._execute_action(
            "maya_set_keyframes",
            {"keyframes": [{"object": "|Rig|Hand_R_ctrl", "attribute": "rotateY", "time": 12, "value": 42.0}]},
        )
        diff_clean = bridge._execute_action(
            "maya_diff_or_restore_animation",
            {"filename": "take01_base", "mode": "diff", "protected_frame_ranges": [[1, 5]]},
        )
        assert diff_clean["protectedRangesClean"] is True
        diff_dirty = bridge._execute_action(
            "maya_diff_or_restore_animation",
            {"filename": "take01_base", "mode": "diff", "protected_frame_ranges": [[10, 15]]},
        )
        assert diff_dirty["protectedRangesClean"] is False
        bridge._execute_action("maya_diff_or_restore_animation", {"filename": "take01_base", "mode": "restore"})

        # 验证欧拉滤波修复 355° 大跳变
        euler_res = bridge._execute_action("maya_euler_filter", {"objects": ["|Rig|Hand_R_ctrl"]})
        assert euler_res["results"][0]["maxJumpBeforeDeg"] > 300.0
        assert euler_res["results"][0]["maxJumpAfterDeg"] < 30.0

        # 4. 验证主相机二维屏幕投影与持棒透视缩短预警（Skill 握持两关要求）
        # 手位于 (-15, 10, 0)，位于画面左侧；棒尖沿 -Z 指向角色身后 (0, 0, -24)，正对相机视线导致严重透视缩短
        fake_cmds.frame_matrices[("|Rig|Hand_R_ctrl", 1)] = (_make_row_matrix(-15.0, 10.0, 0.0, 0.0), _make_row_matrix())
        proj = bridge._execute_action(
            "maya_project_to_camera",
            {
                "camera": "|ShotCam",
                "width": 1920,
                "height": 1080,
                "frames": [1],
                "points": [
                    {"label": "grip", "object": "|Rig|Hand_R_ctrl", "local_offset": [0.0, 0.0, 0.0]},
                    {"label": "tip", "object": "|Rig|Hand_R_ctrl", "local_offset": [0.0, 0.0, -24.0]},
                ],
                "segments": [["grip", "tip"]],
            },
        )
        f1_proj = proj["frames"][0]
        assert f1_proj["points"]["grip"]["screenHorizontalZone"] == "left"
        assert f1_proj["segments"][0]["pointsAwayFromCamera"] is True
        assert f1_proj["segments"][0]["severeForeshorteningWarning"] is True

        # 5. 验证逐帧轨迹分析：速度尖峰、支撑脚滑移、循环首尾重复帧警告与 SVG 导出
        for f in range(1, 11):
            # 第 5 帧制造突发速度尖峰，同时支撑脚轻微滑移 1.5 单位，首尾第 1 帧与第 10 帧完全重合
            x_val = 0.0 if f in (1, 10) else (25.0 if f == 5 else float(f))
            foot_x = 1.5 if f == 6 else 0.0
            fake_cmds.frame_matrices[("|Rig|Hand_R_ctrl", f)] = (_make_row_matrix(x_val, 10.0, 0.0, 0.0), _make_row_matrix())
            fake_cmds.frame_matrices[("|Rig|Foot_L_jnt", f)] = (_make_row_matrix(foot_x, 0.0, 0.0, 0.0), _make_row_matrix())

        traj = bridge._execute_action(
            "maya_analyze_motion_trajectories",
            {
                "frame_start": 1,
                "frame_end": 10,
                "camera": "|ShotCam",
                "check_cycle": True,
                "export_svg_filename": "arc_diag",
                "targets": [
                    {"label": "wrist_R", "object": "|Rig|Hand_R_ctrl"},
                    {"label": "foot_L", "object": "|Rig|Foot_L_jnt", "contact_ranges": [[1, 8]]},
                ],
            },
        )
        wrist_rep = traj["targets"][0]
        foot_rep = traj["targets"][1]
        assert len(wrist_rep["velocitySpikes"]) >= 1
        assert wrist_rep["cycleReport"]["duplicateBoundaryFrameWarning"] is True
        assert abs(foot_rep["contactDrift"][0]["maxDriftDistance"] - 1.5) < 1e-4
        assert Path(traj["exportedTrajectorySvg"]).is_file()

        # 6. 验证变形皮肤网格与道具留缝/穿插检测（Skill 侧视皮肤穿掌要求；Maya 右手定则逆时针绕序外法线朝 +Y）
        palm_quad = [[[-2.0, 0.0, 2.0], [2.0, 0.0, 2.0], [2.0, 0.0, -2.0], [-2.0, 0.0, -2.0]]]
        palm_fn = FakeAnimMeshFn({1: palm_quad[0], 2: palm_quad[0]}, [[0, 1, 2, 3]])
        # 第 1 帧道具在手掌上方 +0.4（正常接触间隙），第 2 帧刺入 -0.35（穿掌！）
        stick_fn = FakeAnimMeshFn(
            {
                1: [[0.0, 0.4, 0.0], [0.2, 0.5, 0.0], [-0.2, 0.5, 0.0]],
                2: [[0.0, -0.35, 0.0], [0.2, 0.5, 0.0], [-0.2, 0.5, 0.0]],
            },
            [[0, 1, 2]],
        )
        palm_fn.current_frame_getter = lambda: fake_cmds.current_frame
        stick_fn.current_frame_getter = lambda: fake_cmds.current_frame
        bridge._mesh_function = lambda name: stick_fn if "Stick" in name else palm_fn

        clearance = bridge._execute_action(
            "maya_check_mesh_clearance",
            {"mesh_a": "|Geo|Stick", "mesh_b": "|Geo|Palm", "frames": [1, 2]},
        )
        assert clearance["frames"][0]["penetrationVertexCount"] == 0
        assert clearance["frames"][0]["minSignedClearance"] > 0.3
        assert clearance["frames"][1]["penetrationVertexCount"] == 1
        assert clearance["hasPenetration"] is True

        # 7. 验证 FBX 导出自动拦截混入的预览画板与灯光
        try:
            bridge._execute_action("maya_export_fbx", {"filename": "bad_export", "objects": ["|PreviewGrp"]})
            raise AssertionError("应当拦截包含灯光与 blackboard_preview 的导出对象")
        except bridge.BridgeError as err:
            assert "拒绝导出" in str(err)

        # 8. 验证 ffmpeg 实速（1.0x）与半速（0.5x）无插帧 MP4 视频封装闭环
        ffmpeg_bin = bridge._find_ffmpeg_binary()
        if ffmpeg_bin:
            frames_dir = export_dir / "previews" / "tmp_pb_test"
            frames_dir.mkdir(parents=True)
            pngs = []
            for idx in range(1, 13):
                p = frames_dir / f"frame.{idx:04d}.png"
                p.write_bytes(TINY_PNG)
                pngs.append(p)
            mp4_1x = export_dir / "previews" / "review_1x.mp4"
            mp4_05x = export_dir / "previews" / "review_0p5x.mp4"
            pb_res = bridge._playblast_encode_videos_worker(
                {
                    "ffmpegBin": ffmpeg_bin,
                    "framesDir": frames_dir,
                    "capturedPngs": pngs,
                    "videoTargets": [(1.0, mp4_1x), (0.5, mp4_05x)],
                    "nativeFps": 30.0,
                    "frameRange": [1, 12],
                    "resolution": [64, 64],
                    "keepFrames": False,
                    "cameraLabel": "ShotCam",
                }
            )
            assert pb_res["interpolatedFrames"] is False
            assert mp4_1x.is_file() and mp4_1x.stat().st_size > 100
            assert mp4_05x.is_file() and mp4_05x.stat().st_size > 100

        # 9. 若本机安装有 mayapy，真实生成一个带骨骼动画的 FBX 并调用 _verify_fbx_run_worker 完成无头复导验证闭环
        mayapy_bin = bridge._find_mayapy_binary()
        if mayapy_bin:
            import subprocess
            real_fbx = export_dir / "verify_roundtrip.fbx"
            gen_script = (
                "import maya.standalone; maya.standalone.initialize(name='python'); "
                "import maya.cmds as cmds, maya.mel as mel; "
                "cmds.file(new=True, force=True); cmds.loadPlugin('fbxmaya', quiet=True); "
                "cmds.currentUnit(time='ntsc'); "
                "root = cmds.joint(name='Root_M', p=(0,0,0)); "
                "wrist = cmds.joint(name='Wrist_R', p=(10,15,0)); "
                "cmds.setKeyframe(wrist, at='rotateY', t=1, v=0.0); "
                "cmds.setKeyframe(wrist, at='rotateY', t=12, v=45.0); "
                "cmds.select([root], r=True); "
                "mel.eval('FBXExportCameras -v false; FBXExportLights -v false; FBXExportBakeComplexAnimation -v true; FBXExportBakeComplexStart -v 1; FBXExportBakeComplexEnd -v 12;'); "
                f"mel.eval('FBXExport -f \"{str(real_fbx)}\" -s;'); "
                "maya.standalone.uninitialize()"
            )
            subprocess.run([mayapy_bin, "-c", gen_script], check=True, capture_output=True, text=True, timeout=60)
            assert real_fbx.is_file()
            verify_rep = bridge._verify_fbx_run_worker(
                {
                    "fbxPath": str(real_fbx),
                    "expectedJoints": ["Root_M", "Wrist_R"],
                    "referenceSamples": [],
                }
            )
            assert verify_rep["passed"] is True, verify_rep
            assert verify_rep["importedJointCount"] == 2
            assert verify_rep["keyframeSpan"] == [1.0, 12.0]

        print(json.dumps({"ok": True, "testedTools": len(bridge.ACTION_HANDLERS)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
