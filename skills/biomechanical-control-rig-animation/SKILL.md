---
name: biomechanical-control-rig-animation
description: 在 Maya 2027 中基于绑定控制器（如 AdvancedSkeleton / HumanIK 等 NURBS 控制器）、真人表演参考视频（3D 身体骨骼 + 3D 手掌法线提取）与人形/灵长类 3D 生物力学客观限位标准（maya_audit_biomechanics）制作自然合理的三维角色动画。凡涉及人形/类人动物角色 3D 动画制作、参考视频转 3D 动作、肢体三维结构合理性校验、持物表演或跨场景烘焙迁移时必须加载并与 character-animation-review 配合使用。
---

# Maya 3D 生物力学控制器动画与视频动势标准

仅通过 Maya Codex Bridge 暴露的 `maya_*` MCP 工具操作 Maya 2027（禁止桌面自动化、屏幕坐标或任意 Maya Python/MEL 注入；本地参考视频离线三维提取通过独立 CLI 脚本生成标准 `.anim.json` 快照后再经 MCP 工具载入）。

本 Skill 只定义**客观、普适的三维解剖生物力学定律、绑定控制器运动学准则与传统动画空间可读性标准**，不预设任何特定角色、特定手势朝向或主观固定角度。具体动作的姿态选择应由**真实三维表演参考、关节生理自由度（DOF）与主镜头剪影吸引力（Appeal）**共同决定。

## 一、控制器优先定律（Control-Rig First Law）

1. **必须在完整控制器母场景上制作动画**：
   - 凡项目存在带完整控制系统的绑定母场景（例如含 `MotionSystem` / NURBS 控制器的 AdvancedSkeleton 或标准 FK/IK Rig），**必须在控制器母场景上制作与精修动画**，严禁直接手搓剥离了驱动系统的 `DeformationSystem` 裸导出蒙皮骨。
   - **客观运动学依据**：完整控制器具备对称归零（`[0, 0, 0]` = Rest Pose）的局部生理轴、原生 `ikRPsolver` 接触点锁地（`IKLeg_L/R`、`PoleLeg_L/R`、`RollHeel_L/R`），以及**前臂分布式扭转驱动（`ElbowPart1`、`ElbowPart2`）**——驱动系统会自动将前臂旋前/旋后（Pronation / Supination）按解剖比例平滑分摊至尺桡扭转骨，避免腕部蒙皮坍缩。
2. **多关节运动链渐进分摊准则（Kinematic Chain Distribution）**：
   - **下肢支撑与重心传导**：优先启用足部 IK 控制器锁定地面接触点，由重心控制器（`RootX_M` / `COG`）驱动三维质心水平转移与垂直缓冲，禁止靠删光根骨位移换取脚不滑。
   - **脊柱-颈-头渐进传导**：朝任意方向转身、倾侧或注视时，旋转角必须沿 `骨盆 → 腰椎（FKSpine）→ 胸廓（FKChest）→ 颈部（FKNeck）→ 头部（FKHead）` 按生理柔韧度逐节渐进分摊，同时兼顾主镜头剪影开放度（Open Staging，避免躯干与四肢叠成一团死黑剪影），严禁将全部转向角集中硬拧在单一颈骨或肩关节上。
   - **肩肱节律（Scapulohumeral Rhythm）**：大跨度抬臂、前伸或外展时，**锁骨/肩胛控制器（`FKScapula_L/R`）必须协同分担约 `20%~30%` 的空间转向与抬举角**；上臂（`FKShoulder_L/R`）主导球窝三维方位与内外旋，肘部（`FKElbow_L/R`）仅承担单轴铰链屈伸，腕部（`FKWrist_L/R`）仅承担双轴屈伸与尺桡偏追随。
3. **跨场景无损烘焙与引擎动力学隔离**：
   - 母场景定稿并通过全部生物力学校验后，既可直接导出纯骨架动画 FBX，也可通过 `maya_transfer_animation`（`export_baked_skeleton` → `apply_to_skeleton`）跨命名空间无损迁移至换装/导出副本场景。
   - 凡由目标游戏引擎（如 Unity）实时物理/弹簧骨驱动的次级骨骼链（如尾巴 `Tail*`、头发 `hair*`、飘带等），在烘焙迁移与导出时通过 `exclude_patterns` 保持归零或剔除关键帧。

## 二、真人参考视频 → 3D 骨骼 + 3D 掌心法线提取标准

当存在真人实拍或高质量参考视频时，禁止凭肉眼在二维画面上臆测三维欧拉角，按 [视频转 3D 控制器管线细则](references/video-to-control-rig-pipeline.md) 执行两阶段工作流：

1. **阶段 A：客观三维空间结构与手掌法线还原（3D Structural Ground Truth）**
   - 运行 `scripts/extract_video_3d_to_adv_rig.py`（结合 MediaPipe `pose_landmarker_heavy` 米制重力世界 3D 骨骼 + `hand_landmarker` 21 点 3D 手部关键点）。
   - 从手掌三维掌指平面（`Wrist → IndexMCP × Wrist → PinkyMCP`）客观解算每一帧的**真实 3D 掌心法线向量与动态旋前/旋后变化**（而非人为强行规定手掌必须朝死某个固定方向）；当表演者惯用手与角色持物手相反时，通过 `--mirror` 在三维空间执行严格手性对称镜像。
   - 输出 `<output-name>.anim.json` 与 `<output-name>.tracks3d.json`，经 `maya_diff_or_restore_animation(mode="restore")` 非破坏载入控制器母场景。
2. **阶段 B：节拍对齐与传统动画十二法则精修（Animation Principles Polish）**
   - **真人视频负责提供自然可信的 3D 关节协同与动态握姿路径，传统动画法则负责赋予角色表现力与生命力**。
   - 调用 `maya_get_time_info(bpm=...)` 对齐音乐节拍网格后，按以下客观动画原则精修控制器曲线：
     1. **清晰动势线、负空间与三维弧线（Line of Action, Negative Space & Arcs）**：主镜头下躯干与挥动肢体之间应留出清晰的负空间（避免手臂紧贴躯干造成剪影糊成一团），末端轨迹在三维空间与主镜头二维投影中均呈流畅弧线而非折线。
     2. **预备动作、错峰跟随与缓入缓出（Anticipation, Overlap & Spacing）**：主发力前具备清晰的反向蓄力预备（Anticipation）；能量按 `骨盆 → 胸廓 → 肩胛/上臂 → 前臂 → 手腕/末端` 因果顺序依次传递与错峰收稳（Lead & Follow / Overlap），拒绝全身关节同一帧僵硬齐动齐停。
     3. **时间节奏对比与循环连续性（Timing, Exaggeration & C2 Continuity）**：适度拉开快慢间距对比与姿势张力，剔除视频中的无意抖动或多余碎步；循环段（如 `Idle`）确保首尾姿势、四元数同一半球与一阶切线速度连续。

## 三、3D 人形/灵长类生物力学绝对红线（`maya_audit_biomechanics`）

每次建立关键姿势或大幅修改曲线后，**必须调用 `maya_audit_biomechanics` 扫描完整帧区间**。以下五项属于人体与灵长类解剖学的客观物理边界，任何一帧违规（`violationCount > 0`）均判定结构不合格：

1. **前臂旋前/旋后 vs 腕部防麻花自旋定律（Forearm Pronation/Supination vs Wrist Twist）**：
   - 解剖学上，手掌在三维空间约 `160°` 的翻转自由度来自**前臂尺桡骨旋前/旋后（`ElbowPart1/2`）与肩关节内外旋**；桡腕关节（`Wrist`）仅是双自由度椭圆关节（屈伸 + 尺桡偏），**几乎没有绕前臂长轴的自旋能力**。
   - 无论手掌在表演中朝向何方，`maya_audit_biomechanics` 测得的腕部绕前臂轴向扭转角 `maxWristAxialTwistDeg` **必须 `<= 38°`**（推荐 `<= 28°`），腕部总摆角 **`<= 75°`**。
2. **肘/膝单轴铰链生理区间定律（1-DOF Hinge Bounds）**：
   - 肘关节与膝关节为单自由度铰链关节，生理屈伸区间为 **`3° ~ 148°`**。
   - 严禁 `< 0°` 反向超伸折断；即使在肢体充分舒展延伸的极值帧，活体关节也应保留 `3°~15°` 的自然微屈缓冲，严禁锁死在 `0°` 几何奇异点产生动作跳顿（IK Pop）。
3. **肩胛平面与胸腔前后深度定律（Scapular Plane & Coronal Depth Gate）**：
   - 正面 2D 镜头无法直接暴露 `-Z` 深度错误。灵长类肩带自然外展的生理舒适区位于胸腔冠状面略偏前约 `15°~35°` 的**肩胛平面（Scapular Plane）**。
   - 除明确的“背手/向后投掷预备”意图外，身前或侧方表演时手腕不得无故滑入胸腔背侧警戒区（`behindChestRatio <= 0.25`），杜绝“正面看着像侧伸、侧面看像反剪双手”的三维畸变。
4. **颈椎生理曲度与头部俯仰定律（Cervical Chain & Head Pitch Bounds）**：
   - 头部世界俯仰角默认控制在 **`-38° ~ +38°`** 以内，颈-胸夹角不超过 `52°`；大角度视线转移必须由胸椎、颈椎、头骨协同分担，严禁折颈仰天或头颈穿插坍缩。
5. **三维质心与支撑多边形平衡定律（3D COM & Support Polygon）**：
   - 静态站立或原地表演时，身体三维近似质心（COM）在水平地面（XZ 平面）的投影必须处在支撑足构成的平衡多边形安全包络内；重心转移必须领先于迈步或卸力脚抬起。

## 四、视口状态自检、非破坏道具约束与四视角三维审片标准

1. **视口播放可见性自检（`maya_set_display_layers`）**：
   - 若播放时网格消隐、暂停才显示，立即调用 `maya_set_display_layers(enable_all_playback=True, disable_gpu_override=True, flush_playback_cache=True)` 修复显示层 `hideOnPlayback` 与 GPU 变形缓存。
2. **非破坏道具空间约束（`maya_import_fbx` + `maya_attach_prop`）**：
   - 持物角色使用 `maya_import_fbx` 从白名单目录导入道具，并通过 `maya_attach_prop` 以 `parentConstraint` 挂载在手部控制器或手骨局部空间，绝不直接插入导出骨骼树污染 `bindPose`。
   - 道具握把轴线应贴合手掌虎口/掌心自然握持槽位，让道具尖端的空间轨迹由肩-肘-前臂-腕的自然联动带出，严禁为了凑道具角度而强折手腕或半途翻转道具模型。
3. **强制四视角（`front` / `side` / `top` / `three_quarter`）实拍 + 双速连续播放审片**：
   - 严禁仅凭单一正面视图定稿！必须在起势、极值、过渡、回收与待机关键帧调用 `maya_capture_viewport` 完成四视角三维交叉核验：
     - `front`（正面主镜头：核对整体剪影吸引力、动势线、躯干与四肢负空间、视线与表情朝向可读性）；
     - `side`（侧面正交：核对前后三维深度分布、脊柱自然曲度、头部俯仰、质心与脚掌贴地支撑关系，排查手臂异常后缩）；
     - `top`（俯视正交：**三维运动链核心校验视角**，核对骨盆-胸廓-肩胛-上臂-前臂-手腕-道具在水平面上的展开弧线与生理夹角）；
     - `three_quarter`（3/4 立体视角：核对三维体块立体感、透视缩短读感、手指握持接触与变形网格防穿插）。
   - 同时按 `character-animation-review` 标准执行 `maya_analyze_motion_trajectories`、`maya_check_mesh_clearance` 及源帧率 **1.0x 实速 + 0.5x 半速** `maya_playblast` 连续播放审片。

## 客观验收清单

- [ ] 动画在完整绑定控制器（`MotionSystem`）上制作，未使用裸骨硬拧世界矩阵；引擎实时动力学骨骼（如 `Tail*` / `hair*`）保持干净隔离。
- [ ] 若有参考视频，已通过 `extract_video_3d_to_adv_rig.py` 客观还原三维骨骼与三维手掌法线动态轨迹，并按传统动画原则完成节拍、弧线、预备与错峰精修。
- [ ] `maya_audit_biomechanics` 全帧段 `ok: true`（`violationCount == 0`：无腕轴麻花自旋、无肘膝反向超伸或奇异点死锁、无异常背向折臂、无折颈畸变、三维质心平衡）。
- [ ] 持物道具已通过 `maya_attach_prop` 非破坏挂载核验，握姿符合手部解剖结构且全程无网格穿插（`maya_check_mesh_clearance`）。
- [ ] 已完成 `front`、`side`、`top`、`three_quarter` 四视角硬件拍屏与 `1.0x` / `0.5x` 连续播放 Playblast 审片，导出 FBX 已通过 `maya_verify_exported_fbx` 无头复导核验。
