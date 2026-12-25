# 真人参考视频转 3D 控制器管线与跨场景迁移细则

## 1. 真人表演参考视频拍摄准则

为了让本地 3D 姿态 + 3D 手掌法线提取器获得最准确的三维运动学基准：

1. **固定机位与全身参考基准**：手机或相机固定机位（不推拉摇移），水平正对表演者躯干高度拍摄；尽可能拍入**头顶至脚踝**（若主要表现上半身动作，至少拍到大腿中段以上以稳定双髋骨盆原点）。
2. **真实持物与手部可见度**：若角色手持细长道具（如指挥棒、教鞭、武器、乐器），表演者应实际握持长度相近的细杆或笔自然表演，保持光线充足、手部手指清晰不逆光，使 21 点 3D 手部模型能够精确捕捉真实的动态握姿与手掌平面旋转。
3. **顺手自然表演与三维手性镜像（`--mirror`）**：
   - 表演者无需违背自身肌肉记忆强行用不顺手的一侧肢体僵硬摆拍；
   - 若表演者用右手自然完成最具表现力的表演，而目标角色需要左手执行动作（或反之），提取时传入 `--mirror` 即可在三维空间对全身运动链与 3D 掌心法线完成严格的解剖手性对称镜像。
4. **自然发力优先**：表演者只需专注演活真实的发力次序、重心呼吸与舒服自然的肢体轨迹，无需刻意生硬停顿；卡通化的幅度夸张、节拍对齐与缓入缓出将在 Maya 控制器层精修完成。

## 2. Apple Silicon 本地 3D 提取 CLI 用法

本机 Python 3.11 独立环境位于 `/opt/miniconda3/envs/video_motion_3d`，模型权重默认存放于 `Tools/VideoMotion3D/models/`（`pose_landmarker_heavy.task` 与 `hand_landmarker.task`，也可通过环境变量 `MAYA_CODEX_VIDEO3D_MODELS` 指定）。

### 标准提取命令

```bash
/opt/miniconda3/envs/video_motion_3d/bin/python3 \
  Tools/MayaCodexBridge/scripts/extract_video_3d_to_adv_rig.py \
  --video "/绝对路径/reference_acting.mp4" \
  --output-name "video3d_base_v01" \
  --fps 24 \
  --start-frame 1 \
  --smooth-window 7
```

常用参数说明：
- `--mirror`：在三维空间执行严格左右解剖手性镜像（全身骨骼 + 3D 手掌法线同步镜像）。
- `--namespace ""`：控制器母场景无命名空间时留空（默认 `""`）；若控制器带引用前缀（如 `rig`），传入 `--namespace "rig"`。
- `--chibi-head-scale 0.75`：针对 Q 版大头比例角色适度收敛头部旋转幅度，防止大头几何体与肩颈发生穿插。
- `--snapshot-dir`：自定义快照输出目录（默认写入 `~/Documents/MayaCodexBridgeExports/snapshots/`；脚本默认自动锁定 `IKLeg_L/R` 站立接触基准与 `PoleLeg_L/R` 膝部极向量，消除单目深度抖动导致的足底滑步）。
- `--no-left-prop`：关闭默认的左手握持指节收拢偏置。
- `--overwrite`：允许覆盖同名提取快照。

输出产物（默认写入 `~/Documents/MayaCodexBridgeExports/snapshots/`）：
1. `<output-name>.anim.json`：兼容 `maya_diff_or_restore_animation` 的控制器动画快照（含 `RootX_M`、`FKSpine1_M`、`FKChest_M`、`FKNeck_M`、`FKHead_M`、`FKScapula_L/R`、`FKShoulder_L/R`、`FKElbow_L/R`、`FKWrist_L/R`、`IKLeg_L/R`、`PoleLeg_L/R`、`Fingers_L/R`）。
2. `<output-name>.tracks3d.json`：逐帧三维世界关节点坐标、动态 3D 掌心法线向量与追踪置信度，供核对重拍帧号与空间弧线极值。

## 3. 在 Maya 控制器母场景中载入、精修与校验的标准工序

1. **只读检查与保护快照**：
   - 调用 `maya_status`、`maya_list_rig_controls` 确认当前场景具备完整 `MotionSystem` 控制器。
   - 调用 `maya_snapshot_animation(snapshot_name="before_video3d_load")` 备份当前控制器状态。
2. **载入 3D 视频提取基础层**：
   - 调用 `maya_diff_or_restore_animation(snapshot_name="video3d_base_v01", mode="restore")` 写入三维控制器基础轨迹，并执行 `maya_euler_filter`。
3. **修复显示层与非破坏挂载道具**：
   - 调用 `maya_set_display_layers(enable_all_playback=True, disable_gpu_override=True, flush_playback_cache=True)` 确保视口连续播放可见。
   - 若涉及持物，调用 `maya_import_fbx` 与 `maya_attach_prop` 将道具通过 `parentConstraint` 非破坏挂载至对应手部控制器或手腕骨。
4. **抽帧关键化与传统动画法则精修**：
   - 尊重视频提取出的真实三维关节协同与手掌动态旋转关系，在此基础上利用 `maya_set_keyframes` 与 `maya_set_anim_curve_tangents` 优化主镜头剪影负空间、音乐节拍卡点、预备蓄力、脊柱-上肢错峰跟随、空间弧线以及循环段平滑衔接。
5. **三维生物力学红线与四视角硬核审片**：
   - 调用 `maya_audit_biomechanics(frame_start=..., frame_end=...)`，确认全帧段 `ok: true` 且 `violationCount == 0`。
   - 调用 `maya_analyze_motion_trajectories`（指定审片 `camera`）与 `maya_check_mesh_clearance` 排查速度尖峰、四元数翻转及变形网格穿插。
   - 调用 `maya_capture_viewport` 依次捕获 `front`、`side`、`top`、`three_quarter` 四视角硬件截图，并调用 `maya_playblast(speeds=[1.0, 0.5])` 完成实速与半速连续播放审片。
6. **烘焙导出或跨场景无损迁移**：
   - **直接导出供引擎使用的纯骨骼动画 FBX**：先用 `maya_snapshot_animation` 保存可编辑控制器曲线，再对 `DeformationSystem` 骨骼（剔除引擎动力学骨骼链）烘焙并执行 `maya_export_fbx` + `maya_verify_exported_fbx`。
   - **跨场景迁移至换装/材质导出场景**：在母场景调用 `maya_transfer_animation(mode="export_baked_skeleton", snapshot_name="approved_baked_v01", frame_start=..., frame_end=..., exclude_patterns=["Tail*", "hair*"])`；切换至目标场景后调用 `maya_transfer_animation(mode="apply_to_skeleton", snapshot_name="approved_baked_v01", target_namespace="...")` 完成无损联审与导出。
