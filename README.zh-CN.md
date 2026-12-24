# Maya Codex Bridge (v0.4.0)

[English](README.md) · [MIT 许可证](LICENSE)

通过标准 MCP（Model Context Protocol）协议安全检查和操作 **Autodesk Maya 2027**，可由 **Antigravity** 与 **Codex**（CLI / 桌面客户端）**同时共用**。插件采用本机 HMAC 令牌认证与明确的操作白名单，覆盖**分阶段建模、UV/贴图、蒙皮与绑定姿势修复、基于控制器的角色表演动画制作、真人视频 3D 骨骼与掌心法线提取、人形/灵长类 3D 生物力学限位校验、跨命名空间骨骼动画无损迁移、四视角 Metal 硬件拍屏、双速 Playblast 审片以及独立 `mayapy` 无头 FBX 复导核验**。

所有 Maya 操作均通过 Maya Python API 在主线程调度执行（重型视频编码与 FBX 复导校验拆分至后台子进程，不阻塞 Maya 界面），所有写入型操作均包裹在原子级 **Undo Chunk** 中（按一次 `Cmd + Z` 或调用 `maya_undo` 即可完整回退单步修改），绝不依赖桌面鼠标/键盘自动化或任意 Python/MEL 代码注入。

## 当前能力（48 个白名单工具 + Apple Silicon 视频 3D 提取器）

| 范围 | 能力与核心工具 |
| --- | --- |
| 场景、显示层修复与变形检查 | Maya 状态（`maya_status`）、当前选择（`maya_get_selection`）、网格摘要（`maya_scene_summary`）、支持指定帧强制刷新 DG 的变形网格顶点/面回读（`maya_get_mesh_geometry`）、蒙皮关节查询（`maya_get_skin_joints`）、显示层 `hideOnPlayback` 播放消隐修复与 GPU 变形覆盖控制（`maya_set_display_layers`） |
| 道具安全导入与非破坏挂载 | 白名单目录 `.fbx` 安全导入并自动清理内嵌脚本节点（`maya_import_fbx`）、通过 `parentConstraint` 将道具非破坏挂载/解绑至手部控制器或关节且不污染 `bindPose`（`maya_attach_prop`） |
| 建模与层级 | 显式顶点/面创建网格（`maya_create_mesh`）、空组（`maya_create_group`）、变换（`maya_set_transform`）、保持世界坐标的父子层级（`maya_parent`）及两个历史燕尾服辅助工具 |
| UV 与材质 | 读取/写入经拓扑校验的显式 UV（`maya_get_uvs` / `maya_set_uvs`）、导出不覆盖的 UV 线框 PNG（`maya_export_uv_snapshot`）、Lambert 材质与白名单目录贴图绑定（`maya_assign_material` / `maya_assign_file_texture`） |
| 蒙皮与 Bind Pose | 未蒙皮网格绑定（`maya_bind_skin`）、最近点复制权重（`maya_copy_skin_weights`）、`skinCluster`/`dagPose` 矩阵一致性诊断与受保护连接修复（`maya_get_bind_pose_diagnostics` / `maya_repair_bind_pose`） |
| 时间轴与 Rig 审查 | 时间轴/FPS 与音游 BPM 节拍帧换算（`maya_get_time_info` / `maya_set_time_info`）、NURBS 控制器与骨骼扫描（`maya_list_rig_controls`）、通道盒可动画属性/旋转顺序/世界与局部四元数查询及批量设置/归零（`maya_get_channel_attributes` / `maya_set_attributes`） |
| 关键帧、曲线与烘焙 | 单帧/跨控制器批量打关键帧（`maya_get_keyframes` / `maya_set_keyframes` / `maya_delete_keyframes`）、Graph Editor 曲线切线/角度/权重与循环模式（`maya_get_anim_curves` / `maya_set_anim_curve_tangents`）、欧拉滤波防翻转（`maya_euler_filter`）、约束与 IK 烘焙（`maya_bake_animation`）、单步撤销（`maya_undo`） |
| 3D 生物力学校验与跨场景迁移 | 人形/灵长类 3D 解剖活动度（ROM）审查（`maya_audit_biomechanics`：腕部轴向防麻花扭转 vs 前臂旋前、肘膝单轴铰链范围、肩胛冠状面背向越界、颈头俯仰角、三维重心支撑面）；控制器母场景与换装导出场景之间的跨命名空间纯骨骼烘焙迁移（`maya_transfer_animation`，默认隔离 `Tail*`/`hair*` 等引擎动力学骨骼）；本地真人参考视频 → 3D 身体骨骼 + 3D 手掌法线 → AdvancedSkeleton 控制器提取器（`scripts/extract_video_3d_to_adv_rig.py`） |
| 表演动画审片与防呆 | 主相机二维屏幕像素投影、视线关系、显示尺寸像素位移与透视缩短比检测（`maya_project_to_camera`）；逐帧末端空间轨迹、速度尖峰、方向突变、保持段画圆、支撑脚滑移、循环连续性与四元数跨半球翻转诊断（`maya_analyze_motion_trajectories`）；跨帧变形皮肤/道具网格留缝与穿插检查（`maya_check_mesh_clearance`）；非破坏性动画快照、已通过片段零污染 Diff 与还原（`maya_snapshot_animation` / `maya_diff_or_restore_animation`） |
| 四视角拍屏与交付核验 | 基于 macOS Metal `ogsRender` 的单帧主镜头或非破坏临时 `front`/`side`/`top`/`three_quarter` 四视角审片截图（`maya_capture_viewport`）；按源帧率逐帧无插帧输出的 **1.0x 实速 + 0.5x 半速** 连续播放 H.264 `.mp4` Playblast（`maya_playblast`）；默认拦截预览相机/灯光/辅助物混入的动画/模型 FBX 导出（`maya_export_fbx`）；通过独立 `mayapy` 无头子进程重导入验证命名、比例、时长与烘焙后四元数翻转（`maya_verify_exported_fbx`） |

插件仍不提供任意 Python/MEL 执行、通用节点删除、场景直接覆盖保存或越出配置目录的文件写入。

## 安装环境

- 面向 **macOS + Autodesk Maya 2027**。
- 本机需有 `python3`；安装器与 MCP 服务仅使用 Python 标准库，无需安装任何 `pip` 依赖。
- FBX 导出与独立复导核验需要 Maya 内置的 `fbxmaya` 插件及 `mayapy`（随 Maya 2027 默认安装于 `/Applications/Autodesk/maya2027/Maya.app/Contents/bin/mayapy`）。
- `maya_playblast` 封装实速/半速 `.mp4` 审片视频需要本机安装 `ffmpeg`（例如 Homebrew `/opt/homebrew/bin/ffmpeg`）。

## 快速开始

### 1. 安装或更新 Maya 端插件

```bash
python3 scripts/install_macos.py --maya-version 2027 --replace
```

安装器会写入或保留：

- `~/Library/Preferences/Autodesk/maya/2027/plug-ins/maya_codex_bridge.py`
- `~/.maya_codex_bridge/config.json`：本机私有令牌、端口（默认 `17321`）及导出/贴图白名单目录（请勿提交到公开仓库）。
- `~/Documents/MayaCodexBridgeExports`：默认安全导出根目录（视口截图、轨迹图与 Playblast 视频输出至其 `previews/` 子目录，动画快照输出至 `snapshots/` 子目录，所有导出均拒绝覆盖同名旧文件）。

在 Maya 2027 的 `Windows → Settings/Preferences → Plug-in Manager` 中加载（或卸载后重新加载）`maya_codex_bridge.py`，并勾选 **Auto load**。

### 2. 同时接入 Antigravity 与 Codex（双端共用）

由于 Maya 端采用无状态本机多线程回环服务，MCP 端采用标准 stdio JSON-RPC，**Antigravity 与 Codex 可以指向同一份 `mcp/mcp_server.py` 并同时共用**：

#### 在 Antigravity 中挂载
编辑 `~/.gemini/config/mcp_config.json`，在 `mcpServers` 中加入：

```json
{
  "mcpServers": {
    "maya-codex-bridge": {
      "command": "python3",
      "args": ["/绝对路径/MayaCodexBridge/mcp/mcp_server.py"]
    }
  }
}
```

#### 在 Codex 中挂载
使用 CLI 直接注册：

```bash
codex mcp add maya-codex-bridge -- python3 "$PWD/mcp/mcp_server.py"
```

或通过 `.codex-plugin/plugin.json` 以本地个人市场插件方式安装（插件同时打包了 `skills/maya-modeling`、`skills/biomechanical-control-rig-animation` 与 `skills/character-animation-review` 三套 Skill）。

## 贴图与 FBX 资产导入目录配置

```bash
python3 scripts/install_macos.py --maya-version 2027 --replace \
  --texture-root /absolute/path/to/project/sourceimages \
  --asset-root /absolute/path/to/project/scenes
```

符号链接解析后仍须位于白名单目录内；请勿将整个用户主目录设为白名单根目录。

## 离线回归测试

在仓库根目录执行：

```bash
python3 scripts/test_mcp_stdio.py
python3 scripts/test_maya_bind_pose_tools.py
python3 scripts/test_maya_uv_texture_tools.py
python3 scripts/test_maya_animation_tools.py
python3 scripts/test_maya_biomechanics_v04.py
```

五套离线测试验证 MCP stdio 协议握手、48 个工具 Schema 发现、bind-pose 诊断修复、UV/贴图逻辑、时间轴/关键帧/相机投影/空间轨迹/网格留缝/快照防污染/FBX 预览物拦截，以及 v0.4.0 新增的显示层播放修复、道具 FBX 白名单导入与挂载、3D 生物力学限位审查、跨命名空间纯骨骼动画迁移。离线测试不替代真实 Maya 视口审片与目标游戏引擎（如 Unity）导入验收。

## 类似项目

- [GG_MayaMCP](https://github.com/GimbalGoats/GG_MayaMCP)：经 `commandPort` 提供类型化工具，默认关闭任意代码执行。
- [chadrik/maya-mcp-server](https://github.com/chadrik/maya-mcp-server)：侧重多会话发现与任意 Python 执行。
- [dcc-mcp-maya](https://github.com/dcc-mcp/dcc-mcp-maya)：基于网关与侧车进程的多 DCC 集成方案。

本项目侧重零外部依赖、本机令牌鉴权、严格路径约束、原子级 Undo 回退以及面向生产建模与角色表演审片（相机投影、轨迹尖峰/四元数翻转检测、1x/0.5x 无插帧 Playblast 与无头复导验证）的闭环工具链。

## 许可证

Copyright (c) 2026 tanend。采用 [MIT 许可证](LICENSE)。不包含 Autodesk Maya 授权。
