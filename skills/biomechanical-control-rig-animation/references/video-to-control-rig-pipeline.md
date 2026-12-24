# 真人参考视频转 3D 控制器管线与跨场景迁移细则

## 1. 真人表演参考视频拍摄建议（供用户或美术录制）

为了让本地 3D 姿态 + 3D 手掌法线提取器获得最高精度的三维空间轨迹与掌心朝向：

1. **机位与取景**：手机或相机固定机位（不推拉摇移），正对表演者胸口高度水平拍摄；画面完整拍入**头顶至脚踝**（若下肢不动、主要拍上半身指挥动作，也尽量拍到大腿中段以上，保证双髋骨盆基准稳定）。
2. **持物与手部清晰度**：手里握持一支真实细棍、铅笔或筷子模拟指挥棒/道具，背景简洁、光线充足，避免手掌完全逆光模糊（以便 21 点 3D 手部模型精准锁定拇指、食指与小指掌指关节平面）。
3. **左右手习惯与一键镜像**：
   - 若角色设定为**左手持棒**（站在画面左侧向其解剖左侧比划），表演者既可以直接用**左手拿笔向身体左侧**挥动表演；
   - 也可以用自己更顺手的**右手拿笔向身体右侧**自然表演，提取时加上 `--mirror` 参数即可在三维空间精确镜像为左手角色动作（连同胸廓微侧方向与 3D 掌心法线自动完成对称手性翻转）。
4. **表演节奏**：按目标音乐速度（如 `60 BPM`，一秒一拍）自然连贯做出“起势 → 向侧外方伸展划出波浪 → 柔和收回 → 活泼呼吸待机”，无需刻意僵硬停顿，后续由控制器曲线叠加迪士尼卡通夸张、预备反冲与错峰跟随。

## 2. Apple Silicon 本地 3D 提取 CLI 用法

本机 Python 3.11 独立环境位于 `/opt/miniconda3/envs/video_motion_3d`，模型权重默认存放于 `Tools/VideoMotion3D/models/`（`pose_landmarker_heavy.task` 与 `hand_landmarker.task`，也可通过环境变量 `MAYA_CODEX_VIDEO3D_MODELS` 指定）。

### 标准提取命令

```bash
/opt/miniconda3/envs/video_motion_3d/bin/python3 \
  Tools/MayaCodexBridge/scripts/extract_video_3d_to_adv_rig.py \
  --video "/绝对路径/reference_acting.mp4" \
  --output-name "video3d_conduct_base_v01" \
  --fps 24 \
  --start-frame 1 \
  --smooth-window 7
```

常用参数说明：
- `--mirror`：当表演者用右手示范、目标角色为左手持物时开启三维解剖镜像。
- `--namespace ""`：控制器母场景无命名空间时留空（默认 `""`）；若控制器带引用前缀（如 `rig`），传入 `--namespace "rig"`。
- `--chibi-head-scale 0.75`：针对三头身 Q 版大头角色适度收敛头部俯仰/偏航幅度，防止大头模型穿插肩膀或仰角过猛。
- `--snapshot-dir`：自定义快照输出目录（默认写入 `~/Documents/MayaCodexBridgeExports/snapshots/`；脚本默认自动锁定 `IKLeg_L/R` 站立基准与 `PoleLeg_L/R` 极向量，防止单目视频深度抖动引起脚底滑步）。
- `--no-left-prop`：默认左手 `Fingers_L` 自动收拢握持道具；若非左手持物角色可传入此项关闭默认握指。
- `--overwrite`：允许覆盖同名提取快照。

输出产物（默认写入 `~/Documents/MayaCodexBridgeExports/snapshots/`）：
1. `<output-name>.anim.json`：完全兼容 `maya_diff_or_restore_animation` 的控制器逐帧动画快照（含 `RootX_M`、`FKSpine1_M`、`FKChest_M`、`FKNeck_M`、`FKHead_M`、`FKScapula_L/R`、`FKShoulder_L/R`、`FKElbow_L/R`、`FKWrist_L/R`、`IKLeg_L/R`、`PoleLeg_L/R`、`Fingers_L/R`）。
2. `<output-name>.tracks3d.json`：逐帧三维关节点坐标、真实手部 3D 掌心法线向量与置信度统计，供核对重拍帧号与波峰/波谷时刻。

## 3. 在 Maya 控制器母场景中载入、精修与校验的标准工序

1. **只读检查与保护快照**：
   - 调用 `maya_status`、`maya_list_rig_controls` 确认当前打开的是包含 `MotionSystem` 控制器的绑定母场景。
   - 调用 `maya_snapshot_animation(snapshot_name="before_video3d_load")` 备份当前控制器状态。
2. **载入 3D 视频提取基础层**：
   - 调用 `maya_diff_or_restore_animation(snapshot_name="video3d_conduct_base_v01", mode="restore")` 将提取好的 3D 控制器曲线写入场景，并执行 `maya_euler_filter`。
3. **挂载道具并修复显示层**：
   - 调用 `maya_set_display_layers(enable_all_playback=True, disable_gpu_override=True, flush_playback_cache=True)` 确保播放不消隐。
   - 调用 `maya_import_fbx` 与 `maya_attach_prop` 将道具非破坏挂载至持物侧手部控制器或手腕骨。
4. **抽帧关键化与迪士尼卡通精修**：
   - 保留视频提取出的正确 3D 肩-肘-前臂旋前-掌心向下结构比例，在波峰、波谷、起势预备帧、回收缓冲帧用 `maya_set_keyframes` 与 `maya_set_anim_curve_tangents` 强化弧线幅度、脊椎错峰延迟与活泼待机呼吸感。
5. **执行三维生物力学与四视角硬核审片**：
   - 调用 `maya_audit_biomechanics(frame_start=..., frame_end=...)`，确认 `ok: true` 且 `violationCount == 0`。
   - 调用 `maya_analyze_motion_trajectories`（必须传入 `camera="front"` 或审片相机）与 `maya_check_mesh_clearance` 检查棒尖弧线平顺度及手棒穿插。
   - 调用 `maya_capture_viewport` 依次捕获 `front`、`side`、`top`、`three_quarter` 四视角截图，并调用 `maya_playblast(speeds=[1.0, 0.5])` 完成双速连续播放审片。
6. **烘焙导出或跨场景无损迁移**：
   - **直接导出供 Unity 使用的纯骨骼动画 FBX**：先通过 `maya_snapshot_animation` 保存可编辑控制器曲线，再对 `DeformationSystem` 骨骼（排除 `Tail*`、`hair*`）烘焙并调用 `maya_export_fbx(animation_only=...)` + `maya_verify_exported_fbx`。
   - **跨场景迁移至带服装/材质的导出场景**：在控制器母场景调用 `maya_transfer_animation(mode="export_baked_skeleton", snapshot_name="approved_baked_v01", frame_start=..., frame_end=..., exclude_patterns=["Tail*", "hair*"])`；切换到目标场景后调用 `maya_transfer_animation(mode="apply_to_skeleton", snapshot_name="approved_baked_v01", target_namespace="...")`，非破坏完成全套服装与道具联审！
