# Maya Codex Bridge for Maya 2027 (v0.4.0)

[中文说明](README.zh-CN.md) · [MIT License](LICENSE)

An authenticated, zero-dependency local MCP (Model Context Protocol) bridge for constrained 3D modeling, control-rig character performance animation, 3D biomechanical ROM auditing, reference-video-to-3D motion extraction, dual-speed playblast review, and headless FBX re-import verification in **Autodesk Maya 2027**.

Because the MCP server speaks standard JSON-RPC over `stdio` and the Maya plug-in runs a thread-safe loopback socket service dispatching onto Maya's main thread, **Antigravity and OpenAI Codex (CLI or Desktop App) can share the same running Maya session simultaneously**.

## Capabilities (48 Allowlisted Tools + Apple Silicon Video-to-3D Extractor)

- **Scene, Display Layer Playback Fix & Deformed Geometry Inspection:** Read Maya status, active selection, scene mesh summary, influencing skin joints, and world-space mesh topology/vertices (`maya_get_mesh_geometry` supports an optional `frame` argument that forces Maya DG evaluation without polluting the undo stack); inspect and repair `displayLayer.hideOnPlayback` and Evaluation Manager GPU deformer override when characters vanish during playback (`maya_set_display_layers`).
- **Safe Prop Import & Non-Destructive Hand Attachment:** Import `.fbx` prop assets strictly from allowlisted directories (`export_root`, `asset_roots`, `texture_roots`, or the active scene folder) while stripping embedded script nodes (`maya_import_fbx`), and attach/detach props to hand controls or wrist joints via `parentConstraint` with local grip offsets (`maya_attach_prop`) without polluting skeleton hierarchies or `bindPose`.
- **Modeling, UVs, Materials & Guarded Skinning:** Create explicit polygon meshes and groups, edit transforms/hierarchy, read/write topology-checked UV sets, export non-overwriting UV wireframe snapshots, assign Lambert materials and allowlisted file textures, bind unskinned meshes, copy weights, and run guarded `bindPose` diagnostics and repairs.
- **Timeline, BPM Grid & Rig Control Inspection:** Query/modify scene FPS, playback range, and optional rhythm-game BPM beat-to-frame grids (`maya_get_time_info`, `maya_set_time_info`); list NURBS rig controls and joints with `rotateOrder` and incoming constraints (`maya_list_rig_controls`); inspect or batch-edit/reset channel attributes with world/local unit quaternions (`maya_get_channel_attributes`, `maya_set_attributes`).
- **Keyframes, Graph Editor Curves, Euler Filter & Baking:** Read, batch-author, and bounded-delete keyframes (`maya_get_keyframes`, `maya_set_keyframes`, `maya_delete_keyframes`); inspect and edit Graph Editor curve tangents, angles, weights, and `pre/postInfinity` cycle modes (`maya_get_anim_curves`, `maya_set_anim_curve_tangents`); eliminate gimbal flips (`maya_euler_filter`); bake IK/constraints (`maya_bake_animation`); and revert atomic Undo Chunks (`maya_undo`).
- **3D Biomechanics, Performance Animation Review & Cross-Scene Skeleton Transfer:**
  - **3D Humanoid/Primate Biomechanical ROM Auditor (`maya_audit_biomechanics`):** Audits evaluated 3D joints across frames against anatomical rest pose (`bindPreMatrix` or `rest_frame`) to catch candy-wrapper wrist axial twist vs forearm pronation, elbow/knee hyperextension, behind-the-chest coronal plane arm excursion, excessive head pitch/neck bend, and 3D Center-of-Mass (COM) support drift.
  - **Cross-Namespace Pure-Skeleton Animation Transfer (`maya_transfer_animation`):** Non-destructively samples evaluated `DeformationSystem` joints from a control-rig master scene (auto-excluding engine-driven dynamic chains like `Tail*` and `hair*`) and applies them across namespaces (`"" <-> "char_ref:"`) onto clothed/prop export scenes.
  - **Apple Silicon Video-to-3D Body + 3D Palm-Normal Extractor (`scripts/extract_video_3d_to_adv_rig.py`):** Offline local extractor combining MediaPipe `pose_landmarker_heavy` (3D metric gravity-space body) and `hand_landmarker` (21-point 3D hand -> true 3D palm normal & forearm pronation), Savitzky-Golay zero-phase smoothing, optional `--mirror`, and `IKLeg` foot locking into AdvancedSkeleton `.anim.json` snapshots.
  - **2D Camera Screen Projection (`maya_project_to_camera`):** Project joints, local prop offsets (e.g. pointer tip/grip), or deformed vertices into a camera's pixel space to verify screen left/right, gaze alignment, pixel motion at target display size, and 2D foreshortening ratios.
  - **Per-Frame Motion Trajectory Diagnostics (`maya_analyze_motion_trajectories`):** Sample evaluated world and screen trajectories to detect velocity spikes, abrupt direction reversals, spline-overshoot micro-circles during holds, planted foot contact slip, quaternion hemisphere flips (`dot < 0`), and loop boundary velocity discontinuities (with optional `.svg` arc overlay export).
  - **Deformed Mesh Clearance & Penetration (`maya_check_mesh_clearance`):** Check minimum surface clearance and interpenetration between deformed skin and prop meshes across frames.
  - **Non-Destructive Animation Snapshots (`maya_snapshot_animation`, `maya_diff_or_restore_animation`):** Back up channel values and `animCurve` data to `export_root/snapshots/`, prove zero unintended mutation on protected/approved frame segments, or restore cleanly.
  - **4-View Hardware Viewport Capture & Dual-Speed Playblasts (`maya_capture_viewport`, `maya_playblast`):** Capture single frames via macOS Metal `ogsRender` hardware offscreen rendering or every-frame continuous H.264 `.mp4` videos at **1.0x real-time and 0.5x half-speed** from the main camera or temporary non-destructive `front` / `side` / `top` / `three_quarter` review views.
  - **Preview-Isolated FBX Export & Headless Re-Import Verification (`maya_export_fbx`, `maya_verify_exported_fbx`):** Block leaked cameras, lights, and preview helpers on export, then re-import the exported `.fbx` inside an isolated `mayapy` standalone subprocess to verify joint names, unit root scale, FPS/key span, post-bake quaternion continuity, and live-scene transform agreement.

The bridge never executes arbitrary MEL/Python strings from the client, never uses mouse/keyboard automation, never overwrites existing exported files, and wraps every scene mutation in an atomic Maya Undo Chunk.

## Requirements & Installation (macOS)

- macOS with **Autodesk Maya 2027** (`fbxmaya` plug-in and bundled `mayapy` for FBX export/verification).
- Local `python3` (uses Python standard library only; no `pip` packages required).
- `ffmpeg` (e.g. `/opt/homebrew/bin/ffmpeg`) for encoding 1.0x / 0.5x `.mp4` playblast review videos.

Install or update the Maya plug-in:

```bash
python3 scripts/install_macos.py --maya-version 2027 --replace
```

In Maya 2027, open `Windows → Settings/Preferences → Plug-in Manager`, load (or reload) `maya_codex_bridge.py`, and enable **Auto load**.

## Connect Antigravity and Codex

### Antigravity (`~/.gemini/config/mcp_config.json`)

```json
{
  "mcpServers": {
    "maya-codex-bridge": {
      "command": "python3",
      "args": ["/absolute/path/to/Maya-Codex-Bridge/mcp/mcp_server.py"]
    }
  }
}
```

### Codex (CLI or Personal Plugin)

```bash
codex mcp add maya-codex-bridge -- python3 "$PWD/mcp/mcp_server.py"
```

Alternatively, install via `.codex-plugin/plugin.json` to bundle the MCP server together with `skills/maya-modeling`, `skills/biomechanical-control-rig-animation`, and `skills/character-animation-review`.

## Offline Regression Tests

```bash
python3 scripts/test_mcp_stdio.py
python3 scripts/test_maya_bind_pose_tools.py
python3 scripts/test_maya_uv_texture_tools.py
python3 scripts/test_maya_animation_tools.py
python3 scripts/test_maya_biomechanics_v04.py
```

## License

Copyright (c) 2026 tanend. Released under the [MIT License](LICENSE). Autodesk Maya is not included.
