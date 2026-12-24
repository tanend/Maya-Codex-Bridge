---
name: biomechanical-control-rig-animation
description: 在 Maya 2027 中基于绑定控制器（如 AdvancedSkeleton / HumanIK 等 NURBS 控制器）、真人表演参考视频（3D 身体骨骼 + 3D 手掌法线提取）与人形/灵长类 3D 生物力学限位校验（maya_audit_biomechanics）制作自然合理的三维角色动画。凡涉及人形/类人动物角色 3D 动画制作、参考视频转 3D 动作、手臂/手腕/肩颈结构合理性修复、持物挥动或跨场景烘焙迁移时必须加载并与 character-animation-review 配合使用。
---

# Maya 3D 生物力学控制器动画与视频动势管线

仅通过 Maya Codex Bridge 暴露的 `maya_*` MCP 工具操作 Maya 2027（禁止桌面自动化、屏幕坐标或任意 Maya Python/MEL 注入；本地参考视频离线三维提取通过独立 CLI 脚本生成标准 `.anim.json` 快照后再经 MCP 工具载入）。

角色动画之所以在 3D 空间出现“双手反折、手腕拧成糖纸麻花、肘部折到背后、怪异仰头”等结构灾难，根源在于**直接手搓剥离控制器的裸蒙皮骨**以及**仅靠 2D 正面投影凑轮廓而忽视 3D 解剖自由度（DOF）**。本 Skill 建立从**控制器母场景 → 视频 3D 骨骼与掌心法线提取 → 迪士尼卡通表演精修 → 3D 生物力学硬门槛校验 → 四视角实拍与跨场景交付**的完整闭环。

## 一、控制器优先铁律（Control-Rig First Law）

1. **优先在完整控制器母场景上制作动画**：
   - 凡项目存在带完整控制系统的绑定母场景（例如含 `MotionSystem` / NURBS 控制器的 AdvancedSkeleton 或标准 FK/IK Rig），**必须在控制器母场景上制作与精修动画**，严禁直接手搓剥离了驱动系统的 `DeformationSystem` 裸导出骨骼。
   - **三维解剖原因**：完整控制器拥有对称归零（`[0, 0, 0]` = T-Pose）的局部生理轴、C++ 原生 `ikRPsolver` 脚掌锁地（`IKLeg_L/R`、`PoleLeg_L/R`、`RollHeel_L/R`），以及至关重要的**前臂分布式扭转驱动（`ElbowPart1`、`ElbowPart2`）**——当控制器旋转手部朝向时，驱动系统会自动将前臂旋前/旋后（Pronation / Supination）平滑分摊到前臂扭转骨，避免腕部蒙皮坍缩。
2. **分层控制器职责边界**：
   - **下肢支撑与重心**：优先启用双脚 IK 控制器（如 `IKLeg_L/R` + `PoleLeg_L/R` + `RollHeel_L/R`）锁定地面接触点，通过重心控制器（如 `RootX_M` / `COG`）驱动三维重心水平转移与微蹲缓冲（Squash & Stretch），杜绝脚底滑步。
   - **躯干与颈头传导**：按 `RootX_M → FKSpine1_M → FKChest_M → FKNeck_M → FKHead_M` 由下至上链式分摊旋转角；侧身面向侧方目标（如角色站在乐谱左侧向其解剖左侧比划）时，由骨盆与胸廓共同承担约 `10°~20°` 的柔和转向，留出兼顾正面主镜头的可读角度，严禁单靠拧脖子或反折肩关节硬凑朝向。
   - **上肢肩-臂-肘-腕**：大跨度抬臂或向外伸展时，**肩胛/锁骨控制器（`FKScapula_L/R`）必须分担 `20%~30%` 的抬举与前伸角**（肩肱节律 Scapulohumeral Rhythm）；上臂（`FKShoulder_L/R`）负责空间方位与内外旋，肘部（`FKElbow_L/R`）只做单轴生理屈伸，腕部（`FKWrist_L/R`）只做轻度屈伸与尺桡偏追随，握持手指由 `Fingers_L/R` 或指节控制器收拢。
3. **跨场景无损烘焙与动力学骨骼隔离**：
   - 控制器母场景定稿并通过全部 3D 生物力学校验后，既可直接导出纯骨架动画 FBX，也可调用 `maya_transfer_animation(mode="export_baked_skeleton")` 采样已评估的 `DeformationSystem` 纯骨骼序列，再用 `maya_transfer_animation(mode="apply_to_skeleton")` 跨命名空间无损迁移到换装/道具导出场景。
   - 凡明确由目标游戏引擎（如 Unity）实时物理/弹簧骨驱动的次级骨骼链（如尾巴 `Tail*`、头发 `hair*` 等），在烘焙迁移与导出时通过 `exclude_patterns` 保持归零或剔除关键帧，不写入死板手工帧。

## 二、真人参考视频 → 3D 骨骼 + 3D 掌心法线提取管线

当用户提供真人实拍表演视频或动作参考视频时，禁止凭肉眼猜三维欧拉角，按 [视频转 3D 控制器管线细则](references/video-to-control-rig-pipeline.md) 执行两阶段制作：

1. **阶段 A：本地三维动势与掌心法线提取（Base Layer）**
   - 运行插件内置脚本 `scripts/extract_video_3d_to_adv_rig.py`（Apple Silicon 本地运行 MediaPipe `pose_landmarker_heavy` 33 点米制重力世界 3D 骨骼 + `hand_landmarker` 21 点 3D 手部关键点）。
   - 该管线从手掌三维三角面（腕 → 食指掌指关节 × 腕 → 小指掌指关节）直接解算**真实 3D 掌心朝向法线与前臂旋前角**，彻底区分“掌心向下向外伸”、“掌心向内”与“掌心向上”；若拍摄者使用右手表演而角色需左手持物，开启 `--mirror` 在三维空间完成精确解剖镜像。
   - 提取结果输出为 `export_root/snapshots/<clip>.anim.json` 与 `<clip>.tracks3d.json`，经 `maya_diff_or_restore_animation(mode="restore")` 非破坏载入控制器母场景。
2. **阶段 B：音游节拍对齐与迪士尼卡通化精修（Cartoon Polish Layer）**
   - **真人视频只提供正确的 3D 生物结构、空间路径与掌心朝向基准，绝不直接把生硬动捕当成品交付**。
   - 调用 `maya_get_time_info(bpm=...)` 对齐音乐节拍帧，在控制器曲线上做三项卡通化增强：
     1. **夸张与清晰剪影（Exaggeration & Appeal）**：放大关键重拍的波峰/波谷弧线跨度与手臂外展延伸感（例如向外比划时手臂舒展拉出流畅长弧线，而非缩在胸口小幅抖动），同时保持生理极限内留有 `5°~10°` 柔和余量，不锁死成僵硬直线。
     2. **预备反冲与错峰跟随（Anticipation & Overlap）**：出招前 `4~6` 帧先做反向微收蓄力；发力时按 `骨盆/胸廓 → 锁骨/上臂 → 前臂 → 手腕/棒尖` 依次错开 `1~3` 帧到位，回收时胸廓先稳、手腕与指尖稍晚柔和收住。
     3. **待机生命感与 C2 循环缝合**：衔接 `Idle` 段时保留呼吸胸廓微起伏与重心轻柔摇摆，确保首尾帧位置、旋转四元数半球与切线斜率连续。

## 三、3D 人形/灵长类生物力学硬门槛（`maya_audit_biomechanics`）

每次关键帧建立或大改后，**必须调用 `maya_audit_biomechanics` 扫描完整帧区间**。以下五项三维解剖红线任何一帧违规（`violationCount > 0`），均视为结构不合格，必须回到控制器修正：

1. **零“糖纸麻花扭腕”红线（Forearm Pronation vs Wrist Axial Twist）**：
   - 人类与灵长类手掌翻转为“掌心向下”或“掌心向外”，解剖上由尺骨与桡骨交叉旋转（前臂旋前）配合肩关节旋转完成，**腕关节本身几乎没有绕前臂长轴的自旋自由度**。
   - `maya_audit_biomechanics` 测得的腕部绕前臂轴向扭转角 `maxWristAxialTwistDeg` **必须 `<= 38°`**（推荐 `<= 28°`），腕部屈伸/尺桡偏总摆角 **`<= 75°`**。一旦超标，说明在拧手腕而非转前臂/上臂。
2. **肘/膝单轴生理铰链红线（1-DOF Hinge Bounds）**：
   - 肘关节与膝关节在三维空间只能沿生理铰链方向屈伸：自然动态区间为 **`3° ~ 148°`**。
   - 严禁 `< 0°` 反向超伸折断；即使做“向外舒展拉直”动作，肘部也应保留 `5°~15°` 的活体微弧度，避免 `0°` 机械锁死或奇异点跳变。
3. **肩胛冠状面三维深度红线（Coronal Scapular Plane Depth）**：
   - **正面 2D 投影盲区警告**：从正视图看手臂似乎在身体左侧，但在三维 `-Z` 深度上手肘或手腕可能已滑到胸腔背侧（形如反剪双手或肩关节脱臼）。
   - 做身前、侧前方讲解、指挥或挥动时，手腕在胸腔局部前后轴上的背向越界比 `behindChestRatio` **必须 `<= 0.25`**；指向身体侧方时，手臂应位于胸腔冠状面略偏前 `15°~35°` 的**肩胛平面（Scapular Plane）**内自然展开。
4. **颈头俯仰与视线生理红线（Head Pitch & Neck Chain）**：
   - 头部世界俯仰角 `headWorldPitchDeg` 默认控制在 **`-38° ~ +38°`** 以内，颈-胸夹角不超过 `52°`。角色看向侧上方音符或目标时，应由胸廓微挺、颈部柔和带动头部轻抬，严禁出现折颈仰天或下巴塌陷进胸口的畸形抬头姿势。
5. **三维重心支撑多边形红线（3D COM Support Polygon）**：
   - 双脚站立或微侧身表演时，三维身体近似质心（COM）在地面（XZ 平面）的投影与双脚支撑中心偏移不得越出支撑半径安全阈值；重心转移必须与支撑腿受力和骨盆微倾一致。

## 四、视口播放修复、非破坏挂道具与四视角三维审片门槛

1. **视口播放角色消失自检（`maya_set_display_layers`）**：
   - 若发现 Maya 点击播放时角色网格消失、暂停才出现，第一时间调用 `maya_set_display_layers(enable_all_playback=True, disable_gpu_override=True, flush_playback_cache=True)`，一键开启所有显示层的 `Playback` 可见性并刷新变形评估缓存。
2. **非破坏道具挂载（`maya_import_fbx` + `maya_attach_prop`）**：
   - 角色手持指挥棒、教鞭或乐器时，使用 `maya_import_fbx` 从白名单资产目录导入道具模型，并调用 `maya_attach_prop` 以 `parentConstraint` 挂载到手部控制器或 `Wrist` 关节局部空间。
   - 严禁把临时预览道具直接 `parent` 进角色导出骨骼树污染 `bindPose`。调整 `local_translate` 与 `local_rotate` 使棒柄贴合虎口掌心，掌心向下向外伸展时棒体沿手臂自然延伸线顺畅指出。
3. **强制四视角（`front` / `side` / `top` / `three_quarter`）实拍 + 双速 Playblast**：
   - 严禁只看正面单视角就宣称动画合格！定稿前必须在起势、波峰极值、外展拉直、回收与待机五个关键时刻，调用 `maya_capture_viewport` 完整拍摄四个三维正交/立体视角：
     - `front`（正面主构图：核对剪影吸引力、微侧身角度、棒尖波浪弧线可读性）；
     - `side`（侧面深度：核对掌心是否朝下、手臂是否在胸前自然伸出而非缩在身后、头部俯仰是否自然、脚底是否贴地）；
     - `top`（俯视平面：**最关键的三维结构照妖镜**，核对胸廓微侧角、肩-肘-腕在肩胛平面内的流畅弧线及空手平衡姿态）；
     - `three_quarter`（3/4 立体视角：核对双手立体体积感、手指握把穿插与整体卡通动势）。
   - 同时按 `character-animation-review` 规范完成 `maya_analyze_motion_trajectories`、`maya_check_mesh_clearance` 及源帧率 **1.0x 实速 + 0.5x 半速** `maya_playblast` 连续播放审片。

## 快速验收清单

- [ ] 动画在完整绑定控制器（`MotionSystem`）上制作，未使用裸骨硬拧世界矩阵；`Tail*` / `hair*` 等引擎动力学骨骼保持干净未污染。
- [ ] 若有参考视频，已通过 `extract_video_3d_to_adv_rig.py` 提取真实 3D 骨骼与 3D 掌心法线，并完成了节拍对齐与迪士尼预备/错峰/夸张精修。
- [ ] `maya_audit_biomechanics` 全帧段 `ok: true`（`violationCount == 0`：无糖纸扭腕、无肘膝超伸、无手臂滑向背后、无怪异仰头、重心稳固）。
- [ ] 持物道具已通过 `maya_attach_prop` 挂载验证：掌心朝向、手臂外展延伸度、手指握姿与棒尖弧线均符合设定。
- [ ] 已完成 `front`、`side`、`top`、`three_quarter` 四视角视口实拍与 `1.0x` / `0.5x` 连续播放 Playblast 审片，导出 FBX 已通过 `maya_verify_exported_fbx` 无头复导核验。
