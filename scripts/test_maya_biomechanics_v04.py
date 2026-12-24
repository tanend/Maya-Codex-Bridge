#!/usr/bin/env python3
"""Maya Codex Bridge v0.4.0 新增 5 个核心工具回归测试：
1. maya_set_display_layers：显示层播放可见性修复与 GPU 覆盖诊断；
2. maya_import_fbx：白名单路径校验、越界拒绝与恶意内嵌 script 节点自动剥离；
3. maya_attach_prop：非破坏性 parentConstraint 挂接、局部偏移解算与 detach 解绑；
4. maya_audit_biomechanics：3D 人形生物力学过检，以及精准拦截手腕拧麻花 (165°)、手臂反折背后与怪异大仰头；
5. maya_transfer_animation：控制器母场景烘焙采样（自动剔除 Tail* / hair*）及跨命名空间无损投射。
"""

import importlib.util
import json
import math
import os
import sys
import tempfile
import types
from pathlib import Path


PLUGIN = Path(__file__).resolve().parents[1] / "maya" / "maya_codex_bridge.py"


def _euler_xyz_mat4(rx_deg=0.0, ry_deg=0.0, rz_deg=0.0, tx=0.0, ty=0.0, tz=0.0):
    """构造行主序 4x4 变换矩阵（v' = v * Rx * Ry * Rz + T）。"""
    ax, ay, az = math.radians(rx_deg), math.radians(ry_deg), math.radians(rz_deg)
    cx, sx = math.cos(ax), math.sin(ax)
    cy, sy = math.cos(ay), math.sin(ay)
    cz, sz = math.cos(az), math.sin(az)
    rx = [[1.0, 0.0, 0.0], [0.0, cx, sx], [0.0, -sx, cx]]
    ry = [[cy, 0.0, -sy], [0.0, 1.0, 0.0], [sy, 0.0, cy]]
    rz = [[cz, sz, 0.0], [-sz, cz, 0.0], [0.0, 0.0, 1.0]]

    def _m3(a, b):
        return [[sum(a[r][k] * b[k][c] for k in range(3)) for c in range(3)] for r in range(3)]

    r = _m3(_m3(rx, ry), rz)
    return [
        r[0][0], r[0][1], r[0][2], 0.0,
        r[1][0], r[1][1], r[1][2], 0.0,
        r[2][0], r[2][1], r[2][2], 0.0,
        float(tx), float(ty), float(tz), 1.0,
    ]


class FakeBiomechCmds:
    """面向 v0.4.0 生物力学、显示层、FBX 导入、道具挂接与动画跨命名空间迁移的 Maya cmds 模拟器。"""

    def __init__(self, scene_path):
        self.scene_path = str(scene_path)
        self.time_unit = "film"
        self.current_frame = 0.0
        self.play_min = 1.0
        self.play_max = 10.0
        self.gpu_override = True
        self.cache_flushed = False
        self.undo_chunks = []

        # 显示层模拟
        self.display_layers = {
            "defaultLayer": {"visibility": True, "hideOnPlayback": False, "displayType": 0, "members": []},
            "mokey_blandshape:layer1": {"visibility": True, "hideOnPlayback": True, "displayType": 0, "members": ["|Group|Geometry"]},
            "mokey_adv_T:layer1": {"visibility": True, "hideOnPlayback": True, "displayType": 2, "members": ["|Group|DeformationSystem"]},
        }

        # 构建完整的标准人形骨架树 + 尾巴/头发动力学骨 + 外部道具
        self.nodes = {
            "defaultLayer": "displayLayer",
            "mokey_blandshape:layer1": "displayLayer",
            "mokey_adv_T:layer1": "displayLayer",
            "|BatonProp": "transform",
            "|BatonProp|BatonPropShape": "mesh",
        }
        self.parents = {"|BatonProp|BatonPropShape": "|BatonProp"}
        self.world_matrices = {
            "|BatonProp": _euler_xyz_mat4(tx=0.0, ty=0.0, tz=0.0),
        }
        self.local_attrs = {
            "|BatonProp": {"translateX": 0.0, "translateY": 0.0, "translateZ": 0.0, "rotateX": 0.0, "rotateY": 0.0, "rotateZ": 0.0, "scaleX": 1.0, "scaleY": 1.0, "scaleZ": 1.0},
        }
        self.keyframes = {}
        self.constraints = {}

        # 注册无前缀骨架 (模拟 mokey_adv_T.mb) 与带 mokey_adv_T: 前缀的目标骨架
        skeleton_spec = [
            ("|Group|DeformationSystem|Root_M", None, (0.0, 2.8, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M", "|Group|DeformationSystem|Root_M", (0.0, 3.5, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M", "|Group|DeformationSystem|Root_M|Spine1_M", (0.0, 4.1, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Neck_M", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M", (0.0, 4.6, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Neck_M|Head_M", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Neck_M", (0.0, 5.2, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Neck_M|Head_M|hair0_M", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Neck_M|Head_M", (0.0, 5.8, 0.0)),
            ("|Group|DeformationSystem|Root_M|Tail0_M", "|Group|DeformationSystem|Root_M", (0.0, 2.7, -0.5)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M", (0.4, 4.4, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L|Shoulder_L", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L", (1.1, 4.3, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L|Shoulder_L|Elbow_L", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L|Shoulder_L", (2.2, 4.3, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L|Shoulder_L|Elbow_L|Wrist_L", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L|Shoulder_L|Elbow_L", (3.5, 4.3, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_R", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M", (-0.4, 4.4, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_R|Shoulder_R", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_R", (-1.1, 4.3, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_R|Shoulder_R|Elbow_R", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_R|Shoulder_R", (-2.2, 4.3, 0.0)),
            ("|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_R|Shoulder_R|Elbow_R|Wrist_R", "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_R|Shoulder_R|Elbow_R", (-3.5, 4.3, 0.0)),
            ("|Group|DeformationSystem|Root_M|Hip_L", "|Group|DeformationSystem|Root_M", (0.8, 2.6, 0.0)),
            ("|Group|DeformationSystem|Root_M|Hip_L|Knee_L", "|Group|DeformationSystem|Root_M|Hip_L", (0.8, 1.5, 0.0)),
            ("|Group|DeformationSystem|Root_M|Hip_L|Knee_L|Ankle_L", "|Group|DeformationSystem|Root_M|Hip_L|Knee_L", (0.8, 0.5, 0.0)),
            ("|Group|DeformationSystem|Root_M|Hip_L|Knee_L|Ankle_L|Toes_L", "|Group|DeformationSystem|Root_M|Hip_L|Knee_L|Ankle_L", (0.8, 0.1, 0.8)),
            ("|Group|DeformationSystem|Root_M|Hip_R", "|Group|DeformationSystem|Root_M", (-0.8, 2.6, 0.0)),
            ("|Group|DeformationSystem|Root_M|Hip_R|Knee_R", "|Group|DeformationSystem|Root_M|Hip_R", (-0.8, 1.5, 0.0)),
            ("|Group|DeformationSystem|Root_M|Hip_R|Knee_R|Ankle_R", "|Group|DeformationSystem|Root_M|Hip_R|Knee_R", (-0.8, 0.5, 0.0)),
            ("|Group|DeformationSystem|Root_M|Hip_R|Knee_R|Ankle_R|Toes_R", "|Group|DeformationSystem|Root_M|Hip_R|Knee_R|Ankle_R", (-0.8, 0.1, 0.8)),
        ]
        self.base_positions = {}
        for dag, parent, pos in skeleton_spec:
            self.nodes[dag] = "joint"
            if parent:
                self.parents[dag] = parent
            self.base_positions[dag] = pos
            self.world_matrices[dag] = _euler_xyz_mat4(tx=pos[0], ty=pos[1], tz=pos[2])
            self.local_attrs[dag] = {
                "translateX": pos[0], "translateY": pos[1], "translateZ": pos[2],
                "rotateX": 0.0, "rotateY": 12.0 if "Shoulder_L" in dag else 0.0, "rotateZ": 0.0,
                "scaleX": 1.0, "scaleY": 1.0, "scaleZ": 1.0,
            }
            # 同时建立一套带 mokey_adv_T: 命名空间前缀的目标骨架用于跨命名空间投射测试
            ns_dag = "|".join(f"mokey_adv_T:{seg}" if seg else "" for seg in dag.split("|"))
            self.nodes[ns_dag] = "joint"
            if parent:
                ns_parent = "|".join(f"mokey_adv_T:{seg}" if seg else "" for seg in parent.split("|"))
                self.parents[ns_dag] = ns_parent
            self.world_matrices[ns_dag] = _euler_xyz_mat4(tx=pos[0], ty=pos[1], tz=pos[2])
            self.local_attrs[ns_dag] = {
                "translateX": pos[0], "translateY": pos[1], "translateZ": pos[2],
                "rotateX": 0.0, "rotateY": 0.0, "rotateZ": 0.0,
                "scaleX": 1.0, "scaleY": 1.0, "scaleZ": 1.0,
            }

        self.inject_bad_biomechanics = False

    def undoInfo(self, **kwargs):
        if kwargs.get("query") and kwargs.get("stateWithoutFlush"):
            return True
        if kwargs.get("openChunk"):
            self.undo_chunks.append(kwargs.get("chunkName", ""))

    def currentUnit(self, **kwargs):
        if kwargs.get("query") and kwargs.get("time"):
            return self.time_unit

    def currentTime(self, *args, **kwargs):
        if kwargs.get("query"):
            return self.current_frame
        if args:
            self.current_frame = float(args[0])
            self._update_frame_poses()
        return self.current_frame

    def _update_frame_poses(self):
        for dag, pos in self.base_positions.items():
            self.world_matrices[dag] = _euler_xyz_mat4(tx=pos[0], ty=pos[1], tz=pos[2])
        if self.inject_bad_biomechanics and self.current_frame >= 5.0:
            # 注入三类典型结构错误：1) 左手腕绕前臂 X 轴拧麻花 165°，且拉到胸廓背后 z=-1.2；2) 头部大后仰 -55°
            wr_l = "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L|Shoulder_L|Elbow_L|Wrist_L"
            hd = "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Neck_M|Head_M"
            self.world_matrices[wr_l] = _euler_xyz_mat4(rx_deg=165.0, tx=2.6, ty=4.3, tz=-1.2)
            self.world_matrices[hd] = _euler_xyz_mat4(rx_deg=-55.0, tx=0.0, ty=5.2, tz=0.0)
        elif not self.inject_bad_biomechanics and self.current_frame >= 1.0:
            # 自然生理动作：左前臂轻微前伸、手腕轴向扭转仅 10°、头部微抬 5°
            wr_l = "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L|Shoulder_L|Elbow_L|Wrist_L"
            hd = "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Neck_M|Head_M"
            self.world_matrices[wr_l] = _euler_xyz_mat4(rx_deg=10.0, rz_deg=15.0, tx=3.3, ty=4.4, tz=0.35)
            self.world_matrices[hd] = _euler_xyz_mat4(rx_deg=-5.0, tx=0.0, ty=5.2, tz=0.0)

    def playbackOptions(self, **kwargs):
        if kwargs.get("query"):
            if kwargs.get("minTime") or kwargs.get("animationStartTime"):
                return self.play_min
            if kwargs.get("maxTime") or kwargs.get("animationEndTime"):
                return self.play_max
            if kwargs.get("playbackSpeed"):
                return 1.0

    def objExists(self, name):
        if "." in name:
            node, attr = name.split(".", 1)
            if node in self.display_layers:
                return attr in ("visibility", "hideOnPlayback", "displayType")
            if attr == "worldMatrix[0]":
                return node in self.world_matrices
            if attr in ("scale", "translate", "rotate"):
                return node in self.local_attrs
            return node in self.local_attrs and attr in self.local_attrs[node]
        return name in self.nodes

    def nodeType(self, name):
        return self.nodes.get(name, "")

    def ls(self, *args, **kwargs):
        req_type = kwargs.get("type")
        if req_type == "displayLayer":
            return list(self.display_layers.keys())
        if req_type == "script":
            return [n for n, t in self.nodes.items() if t == "script"]
        if req_type == "joint":
            return [n for n, t in self.nodes.items() if t == "joint"]
        if isinstance(req_type, tuple):
            return [n for n, t in self.nodes.items() if t in req_type]
        if args:
            target = args[0]
            if isinstance(target, list):
                return [t for t in target if t in self.nodes]
            return [target] if target in self.nodes else []
        return list(self.nodes.keys())

    def listRelatives(self, node, **kwargs):
        if kwargs.get("parent"):
            p = self.parents.get(node)
            return [p] if p else []
        if kwargs.get("shapes"):
            return [n for n, p in self.parents.items() if p == node and self.nodes.get(n) == "mesh"]
        if kwargs.get("allDescendents"):
            req_t = kwargs.get("type")
            prefix = f"{node}|"
            return [
                n for n, t in self.nodes.items()
                if n.startswith(prefix) and (req_t is None or t == req_t)
            ]
        return []

    def getAttr(self, plug, **kwargs):
        if kwargs.get("lock"):
            return False
        node, attr = plug.split(".", 1)
        if node in self.display_layers:
            return self.display_layers[node][attr]
        if attr == "worldMatrix[0]":
            return list(self.world_matrices[node])
        return self.local_attrs[node][attr]

    def setAttr(self, plug, *vals, **kwargs):
        node, attr = plug.split(".", 1)
        if node in self.display_layers:
            self.display_layers[node][attr] = vals[0]
            return
        if attr == "scale" and len(vals) == 3:
            self.local_attrs[node]["scaleX"], self.local_attrs[node]["scaleY"], self.local_attrs[node]["scaleZ"] = vals
            return
        self.local_attrs[node][attr] = vals[0]

    def editDisplayLayerMembers(self, layer, **kwargs):
        return list(self.display_layers.get(layer, {}).get("members", []))

    def evaluationManager(self, **kwargs):
        return ["parallel"]

    def evaluator(self, **kwargs):
        if kwargs.get("query"):
            return self.gpu_override
        if "enable" in kwargs:
            self.gpu_override = bool(kwargs["enable"])
        return self.gpu_override

    def cacheEvaluator(self, **kwargs):
        if kwargs.get("flushCache"):
            self.cache_flushed = True

    def file(self, *args, **kwargs):
        if kwargs.get("query") and kwargs.get("sceneName"):
            return self.scene_path
        if kwargs.get("i") and kwargs.get("type") == "FBX":
            ns = kwargs.get("namespace", ":")
            prefix = f"{ns}:" if ns and ns != ":" else ""
            root = f"|{prefix}KeySwing_Teaching_Pointer"
            shape = f"{root}|{prefix}KeySwing_Teaching_PointerShape"
            malicious_script = f"{prefix}evilScriptNode"
            self.nodes[root] = "transform"
            self.nodes[shape] = "mesh"
            self.parents[shape] = root
            self.world_matrices[root] = _euler_xyz_mat4()
            self.local_attrs[root] = {"translateX": 0.0, "translateY": 0.0, "translateZ": 0.0, "rotateX": 0.0, "rotateY": 0.0, "rotateZ": 0.0, "scaleX": 1.0, "scaleY": 1.0, "scaleZ": 1.0}
            self.nodes[malicious_script] = "script"
            return args[0]
        return ""

    def delete(self, *nodes):
        for n in nodes:
            self.nodes.pop(n, None)
            for prop, clist in list(self.constraints.items()):
                if n in clist:
                    clist.remove(n)

    def xform(self, node, **kwargs):
        if kwargs.get("matrix"):
            mat = list(kwargs["matrix"])
            self.world_matrices[node] = mat
            self.local_attrs[node]["translateX"] = mat[12]
            self.local_attrs[node]["translateY"] = mat[13]
            self.local_attrs[node]["translateZ"] = mat[14]

    def parentConstraint(self, target, prop, **kwargs):
        cname = f"{prop.rsplit('|', 1)[-1]}_parentConstraint1"
        self.nodes[cname] = "parentConstraint"
        self.constraints.setdefault(prop, []).append(cname)
        return [cname]

    def listConnections(self, target, **kwargs):
        node = target.split(".", 1)[0]
        ctype = kwargs.get("type")
        if ctype in ("parentConstraint", "pointConstraint", "orientConstraint"):
            return [c for c in self.constraints.get(node, []) if self.nodes.get(c) == ctype]
        if ctype == "animCurve":
            return [f"{target}_curve"] if target in self.keyframes else []
        return []

    def listHistory(self, target, **kwargs):
        return []

    def cutKey(self, plug, **kwargs):
        self.keyframes.pop(plug, None)

    def setKeyframe(self, obj, **kwargs):
        attr = kwargs["attribute"]
        t = kwargs["time"][0]
        val = kwargs["value"]
        plug = f"{obj}.{attr}"
        self.keyframes.setdefault(plug, []).append((t, val))
        self.local_attrs[obj][attr] = val

    def keyTangent(self, *args, **kwargs):
        pass

    def filterCurve(self, *args, **kwargs):
        pass


def _load_bridge_with_fake(fake_cmds):
    maya_pkg = types.ModuleType("maya")
    api_pkg = types.ModuleType("maya.api")
    om2_mod = types.ModuleType("maya.api.OpenMaya")
    om2_mod.MMatrix = list
    mel_mod = types.ModuleType("maya.mel")
    utils_mod = types.ModuleType("maya.utils")
    utils_mod.executeInMainThreadWithResult = lambda fn: fn()
    om1_mod = types.ModuleType("maya.OpenMaya")
    ompx_mod = types.ModuleType("maya.OpenMayaMPx")
    ompx_mod.MPxCommand = object

    sys.modules["maya"] = maya_pkg
    sys.modules["maya.api"] = api_pkg
    sys.modules["maya.api.OpenMaya"] = om2_mod
    sys.modules["maya.cmds"] = fake_cmds
    sys.modules["maya.mel"] = mel_mod
    sys.modules["maya.utils"] = utils_mod
    sys.modules["maya.OpenMaya"] = om1_mod
    sys.modules["maya.OpenMayaMPx"] = ompx_mod

    spec = importlib.util.spec_from_file_location("maya_codex_bridge_v04_test", PLUGIN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir).resolve()
        export_root = tmp / "exports"
        scenes_dir = tmp / "project" / "scenes"
        tex_dir = tmp / "project" / "sourceimages"
        outside_dir = tmp / "outside"
        for d in (export_root, scenes_dir, tex_dir, outside_dir):
            d.mkdir(parents=True, exist_ok=True)

        pointer_fbx = scenes_dir / "Mokeny_Teaching_Pointer.fbx"
        pointer_fbx.write_bytes(b"Kaydara FBX Binary  \x00")
        outside_fbx = outside_dir / "untrusted.fbx"
        outside_fbx.write_bytes(b"Kaydara FBX Binary  \x00")

        cfg_path = tmp / "config.json"
        cfg_path.write_text(json.dumps({
            "token": "test-token",
            "port": 17321,
            "export_root": str(export_root),
            "texture_roots": [str(tex_dir)],
            "asset_roots": [str(scenes_dir)],
        }), encoding="utf-8")
        os.environ["MAYA_CODEX_BRIDGE_CONFIG"] = str(cfg_path)

        fake = FakeBiomechCmds(scenes_dir / "mokey_adv_T.mb")
        bridge = _load_bridge_with_fake(fake)

        # 1. 测试显示层播放修复与 GPU 覆盖关闭
        before_layers = bridge._execute_action("maya_set_display_layers", {})
        hidden_pb = [l["layer"] for l in before_layers["layers"] if l["hideOnPlayback"]]
        assert len(hidden_pb) == 2, hidden_pb
        fixed_layers = bridge._execute_action("maya_set_display_layers", {
            "enable_all_playback": True,
            "disable_gpu_override": True,
            "flush_playback_cache": True,
        })
        assert all(l["playbackVisible"] for l in fixed_layers["layers"]), fixed_layers
        assert fixed_layers["gpuDeformerOverrideEnabled"] is False
        assert fixed_layers["playbackCacheFlushed"] is True

        # 2. 测试白名单 FBX 导入、越界拒绝与恶意 script 节点剥离
        try:
            bridge._execute_action("maya_import_fbx", {"file_path": str(outside_fbx)})
            raise AssertionError("应当拒绝白名单目录之外的 FBX 导入")
        except bridge.BridgeError:
            pass
        imported = bridge._execute_action("maya_import_fbx", {
            "file_path": str(pointer_fbx),
            "namespace": "prop_ptr",
        })
        assert "|prop_ptr:KeySwing_Teaching_Pointer" in imported["rootTransforms"], imported
        assert "prop_ptr:evilScriptNode" in imported["blockedScriptNodes"], imported
        assert "prop_ptr:evilScriptNode" not in fake.nodes

        # 3. 测试非破坏性道具 parentConstraint 挂接与解绑
        attached = bridge._execute_action("maya_attach_prop", {
            "prop": "|prop_ptr:KeySwing_Teaching_Pointer",
            "target": "|Group|DeformationSystem|Root_M|Spine1_M|Chest_M|Scapula_L|Shoulder_L|Elbow_L|Wrist_L",
            "maintain_offset": False,
            "local_translate": [-0.6, 0.0, 0.35],
            "local_rotate": [0.0, 15.0, 0.0],
        })
        assert attached["mode"] == "attach"
        assert attached["worldPosition"][0] == 2.9, attached
        detached = bridge._execute_action("maya_attach_prop", {
            "mode": "detach",
            "prop": "|prop_ptr:KeySwing_Teaching_Pointer",
        })
        assert len(detached["removedConstraints"]) == 1

        # 4. 测试 3D 生物力学校验：正常生理姿态通过，反生理姿态精准报警
        clean_audit = bridge._execute_action("maya_audit_biomechanics", {
            "root": "|Group|DeformationSystem|Root_M",
            "frame_start": 1,
            "frame_end": 10,
            "rest_frame": 0,
        })
        assert clean_audit["passed"] is True, clean_audit

        fake.inject_bad_biomechanics = True
        bad_audit = bridge._execute_action("maya_audit_biomechanics", {
            "root": "|Group|DeformationSystem|Root_M",
            "frame_start": 1,
            "frame_end": 10,
            "rest_frame": 0,
        })
        assert bad_audit["passed"] is False, bad_audit
        assert bad_audit["violationCounts"]["wristRomViolations"] > 0, bad_audit
        assert bad_audit["violationCounts"]["coronalDepthViolations"] > 0, bad_audit
        assert bad_audit["violationCounts"]["headNeckViolations"] > 0, bad_audit

        # 5. 测试跨命名空间动画烘焙提取（自动排除 Tail* 与 hair*）及投射到 mokey_adv_T: 骨架
        exported_snap = bridge._execute_action("maya_transfer_animation", {
            "mode": "export_baked_skeleton",
            "filename": "adv_baked_test",
            "skeleton_root": "|Group|DeformationSystem|Root_M",
            "frame_start": 1,
            "frame_end": 5,
        })
        assert exported_snap["excludedDynamicJointCount"] == 2, exported_snap

        applied = bridge._execute_action("maya_transfer_animation", {
            "mode": "apply_to_skeleton",
            "filename": "adv_baked_test",
            "target_namespace": "mokey_adv_T",
        })
        assert applied["matchedJointCount"] == exported_snap["exportedJointCount"], applied
        assert fake.local_attrs["|mokey_adv_T:Group|mokey_adv_T:DeformationSystem|mokey_adv_T:Root_M|mokey_adv_T:Spine1_M|mokey_adv_T:Chest_M|mokey_adv_T:Scapula_L|mokey_adv_T:Shoulder_L"]["rotateY"] == 12.0
        # 确认动力学尾巴与头发骨未被写入任何关键帧
        assert not any("Tail" in k or "hair" in k for k in fake.keyframes)

        print(json.dumps({"ok": True, "v04ToolsVerified": 5}, ensure_ascii=False))


if __name__ == "__main__":
    main()
