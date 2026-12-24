---
name: maya-modeling
description: Inspect, model, texture, skin, animate, review playblasts, or export and verify FBX assets through Maya Codex Bridge, or diagnose its connection. Use when the task involves Maya.
---

# Maya Modeling & Animation Through the Bridge

Follow the user's latest target, deliverables, and existing authorization within system/developer instructions and actual tool permissions. Current scene data establishes the baseline; earlier asset recipes, stage names, budgets, and axes do not constrain a new direction.

## Resolve the relevant scene state

Use the currently exposed `maya_*` MCP tools. The bridge does not authorize desktop input, arbitrary Maya Python/MEL, or unbounded filesystem access. If a required operation is unavailable, describe that specific gap and continue independent work.

For scene tasks, find and call `maya_status`; a missing initial catalog entry does not prove disconnection. Use `maya_get_selection`, `maya_scene_summary`, or `maya_list_rig_controls` to resolve targets, then read only geometry, joints, UV data, or animation channels relevant to the requested operation. Always use returned DAG paths.

When the task involves **character performance animation, reference-video motion extraction, pose adjustments, prop handling, idle cycles, or playblast review**, also load and follow the sibling `biomechanical-control-rig-animation` (`skills/biomechanical-control-rig-animation/SKILL.md`) and `character-animation-review` (`skills/character-animation-review/SKILL.md` and `references/maya-review.md`) skills.

Inspection alone does not authorize scene changes. A requested edit authorizes its necessary recoverable steps; all write actions run inside atomic Maya Undo Chunks (`maya_undo` or `Cmd+Z` reverts one step).

## Choose work by the task

- **Connection or inspection:** diagnose the requested state and report findings without mutating assets.
- **New modeling or existing mesh edits:** prioritize silhouette and structure, then topology and useful detail. Fit deforming garments to actual body vertices (`maya_get_mesh_geometry`, using `frame` when checking deformed poses) and relevant joints.
- **UV/material work:** inspect the relevant UV set, topology, assignments, and color-space intent. Preserve unrelated assignments; use permitted `texture_roots`.
- **Character animation, 3D biomechanics & review:** author on `MotionSystem` NURBS rig controls whenever a control rig exists rather than raw skin joints; fix hidden-on-playback display layers if needed (`maya_set_display_layers`); import and non-destructively constrain hand props (`maya_import_fbx`, `maya_attach_prop`); snapshot existing animation first (`maya_snapshot_animation`) to protect approved segments (`maya_diff_or_restore_animation`); optionally load 3D body + 3D palm-normal base tracks extracted from reference video (`scripts/extract_video_3d_to_adv_rig.py`); inspect rig controls, `rotateOrder`, and channels (`maya_list_rig_controls`, `maya_get_channel_attributes`); verify camera screen-space left/right, gaze, pixel motion, and foreshortening (`maya_project_to_camera`); author keyframes and Graph Editor tangents (`maya_set_keyframes`, `maya_set_anim_curve_tangents`, `maya_euler_filter`, `maya_bake_animation`); enforce 3D humanoid/primate anatomical ROM gates (`maya_audit_biomechanics` for wrist twist vs forearm pronation, elbow/knee hinge bounds, coronal scapular depth, head pitch, and 3D COM support); audit per-frame arcs, velocity spikes, contact slip, and quaternion continuity (`maya_analyze_motion_trajectories`) plus deformed mesh clearance (`maya_check_mesh_clearance`); review all four 3D views (`front`, `side`, `top`, `three_quarter` via `maya_capture_viewport`) and native-FPS continuous 1.0x and 0.5x MP4 playblasts (`maya_playblast`); and optionally transfer baked pure-skeleton animation across namespaces (`maya_transfer_animation`, excluding engine-driven dynamic chains such as `Tail*` / `hair*`).
- **Skinning or FBX delivery:** verify targets have no conflicting skinCluster before binding; before `maya_repair_bind_pose`, obtain fresh diagnostics and confirm the rig is at bind pose. Keep preview cameras, lights, reference boards, and placeholders out of deliverables (`maya_export_fbx` blocks them by default) and run `maya_verify_exported_fbx` to re-import and audit the exported FBX in an isolated headless `mayapy` session.

## Verify and deliver

Inspect changed geometry, topology, UVs, shading, deformation, or animation playback as applicable. Do not treat static frame collages or trajectory plots as a substitute for 1.0x/0.5x continuous playblast review, and do not claim `engine-verified` or `production-ready` until verified in the target game engine (e.g. Unity).

Report changed objects, exported paths, verified checks, and any remaining unverified items clearly.
