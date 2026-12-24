#!/usr/bin/env python3
"""MCP stdio server for the local Maya Codex Bridge.

The server deliberately exposes a small, typed tool surface.  It never accepts
arbitrary MEL or Python from the model; Maya-side operations are allowlisted in
maya_codex_bridge.py.
"""

import json
import os
import socket
import sys
from pathlib import Path


MAX_MCP_MESSAGE_BYTES = 12_000_000
DEFAULT_CONFIG_PATH = Path.home() / ".maya_codex_bridge" / "config.json"
DEFAULT_PROTOCOL_VERSION = "2026-07-28"
DEBUG_LOG_PATH = os.environ.get("MAYA_CODEX_MCP_DEBUG_LOG", "")
_stdio_framing = "newline"


TOOLS = [
    {
        "name": "maya_status",
        "description": "Read Maya version, current scene, connection state, and configured FBX export folder. Read-only.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "maya_get_selection",
        "description": "Read the current Maya selection, mesh statistics, bounds, and skin-cluster summary. Read-only.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "maya_scene_summary",
        "description": "Read a compact list of mesh transforms in the current Maya scene. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Maximum mesh transforms returned; defaults to 100."}},
        },
    },
    {
        "name": "maya_get_mesh_geometry",
        "description": "Read world-space vertices and polygon faces for one supplied or selected polygon mesh. Optional frame forces Maya DG evaluation at that frame before reading deformed skin vertices without polluting undo history. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "Optional mesh transform. Defaults to exactly one selected mesh."},
                "frame": {"type": "number", "description": "Optional target frame to force DG evaluation before reading deformed world-space points."}
            },
        },
    },
    {
        "name": "maya_get_skin_joints",
        "description": "Read the joints influencing one supplied or selected skinned mesh, including hierarchy and world positions. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "Optional skinned mesh transform. Defaults to exactly one selected mesh."}
            },
        },
    },
    {
        "name": "maya_get_bind_pose_diagnostics",
        "description": "Read a skinned mesh's skinCluster bind-pose connection, all bindPose members, required influence ancestors, and bindPreMatrix agreement. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "Optional skinned mesh transform. Defaults to exactly one selected mesh."},
                "matrix_tolerance": {"type": "number", "minimum": 1e-8, "maximum": 0.01, "description": "Maximum element delta for bind-matrix comparison; defaults to 1e-5."}
            },
        },
    },
    {
        "name": "maya_repair_bind_pose",
        "description": "Add only the exact bindPose members identified by a fresh diagnostic and optionally restore a missing skinCluster bindPose connection. It refuses pose, membership, matrix, or scene-state conflicts and never changes weights or joint transforms.",
        "inputSchema": {
            "type": "object",
            "required": ["mesh", "pose", "expected_missing_members", "confirm_current_pose_is_bind_pose"],
            "properties": {
                "mesh": {"type": "string", "description": "Explicit skinned mesh transform to repair."},
                "pose": {"type": "string", "description": "Exact existing bindPose returned by the diagnostic."},
                "expected_missing_members": {"type": "array", "items": {"type": "string"}, "description": "Exact missing-member array returned by the latest diagnostic."},
                "connect_skin_cluster": {"type": "boolean", "description": "Must match the diagnostic repair plan; defaults to false."},
                "confirm_current_pose_is_bind_pose": {"type": "boolean", "description": "Must be true after the user confirms the rig is at its intended bind pose."},
                "matrix_tolerance": {"type": "number", "minimum": 1e-8, "maximum": 0.01, "description": "Optional diagnostic tolerance; defaults to 1e-5."}
            },
        },
    },
    {
        "name": "maya_get_uvs",
        "description": "Read UV sets, unique UV coordinates, and per-face-vertex UV assignments for one supplied or selected polygon mesh. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mesh": {"type": "string", "description": "Optional mesh transform. Defaults to exactly one selected mesh."},
                "uv_set": {"type": "string", "description": "Optional UV set name. Defaults to the mesh's current UV set."}
            },
        },
    },
    {
        "name": "maya_set_uvs",
        "description": "Replace one UV set on an explicit polygon mesh using unique UV coordinates plus one UV-id array per polygon. Topology is validated before the existing UV assignments are changed.",
        "inputSchema": {
            "type": "object",
            "required": ["mesh", "uvs", "face_uvs"],
            "properties": {
                "mesh": {"type": "string", "description": "Explicit polygon mesh transform to modify."},
                "uv_set": {"type": "string", "description": "Optional UV set name. Defaults to the current UV set."},
                "create_if_missing": {"type": "boolean", "description": "Create the explicitly named UV set when it does not exist. Defaults to false."},
                "uvs": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 100000,
                    "description": "Unique UV coordinates as [u, v] pairs.",
                    "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "number"}}
                },
                "face_uvs": {
                    "type": "array",
                    "maxItems": 300000,
                    "description": "One UV-id array per polygon, in polygon vertex order. Each array must be empty or match that polygon's vertex count.",
                    "items": {"type": "array", "items": {"type": "integer", "minimum": 0}}
                }
            },
        },
    },
    {
        "name": "maya_export_uv_snapshot",
        "description": "Export a PNG UV wireframe snapshot for one explicit mesh. Output is confined to the configured bridge export folder and an existing file is never overwritten.",
        "inputSchema": {
            "type": "object",
            "required": ["mesh", "filename"],
            "properties": {
                "mesh": {"type": "string", "description": "Explicit polygon mesh transform to snapshot."},
                "filename": {"type": "string", "description": "Simple PNG file name only; .png is added when omitted."},
                "uv_set": {"type": "string", "description": "Optional UV set name. Defaults to the current UV set."},
                "width": {"type": "integer", "minimum": 64, "maximum": 8192, "description": "Image width; defaults to 2048."},
                "height": {"type": "integer", "minimum": 64, "maximum": 8192, "description": "Image height; defaults to 2048."},
                "wire_color": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "integer", "minimum": 0, "maximum": 255}, "description": "RGB wire color; defaults to white."},
                "entire_uv_range": {"type": "boolean", "description": "Fit all UV tiles instead of the default 0-1 tile. Defaults to false."},
                "u_min": {"type": "number"},
                "u_max": {"type": "number"},
                "v_min": {"type": "number"},
                "v_max": {"type": "number"}
            },
        },
    },
    {
        "name": "maya_create_mesh",
        "description": "Create one polygon mesh from explicit vertices and polygon faces through the Maya API. This adds a new mesh and never edits an existing one.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "vertices", "faces"],
            "properties": {
                "name": {"type": "string", "description": "New transform name; letters, digits, and underscores only."},
                "vertices": {"type": "array", "description": "Array of [x, y, z] positions in Maya world units.", "items": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}}},
                "faces": {"type": "array", "description": "Array of polygon index arrays; every face has at least 3 vertex indices.", "items": {"type": "array", "minItems": 3, "items": {"type": "integer", "minimum": 0}}},
                "parent": {"type": "string", "description": "Optional existing transform to parent the new mesh under."}
            },
        },
    },
    {
        "name": "maya_create_group",
        "description": "Create one empty transform group with a safe name. This adds a new group and does not modify existing nodes.",
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {"name": {"type": "string", "description": "New group name; letters, digits, and underscores only."}},
        },
    },
    {
        "name": "maya_delete_failed_tuxedo_draft",
        "description": "Delete only the exact 16 unskinned polySurface draft meshes created by bridge v0.1, after verifying their fixed face-count fingerprint. It refuses any mismatch and never deletes character nodes, materials, or arbitrary objects.",
        "inputSchema": {
            "type": "object",
            "required": ["confirm"],
            "properties": {"confirm": {"type": "boolean", "description": "Must be true after the user requests replacement of the failed draft."}},
        },
    },
    {
        "name": "maya_create_tuxedo_blockout",
        "description": "Create a separate, editable tuxedo blockout around one selected character mesh. It adds jacket, tails, vest, shirt front, lapels, and bow tie as simple meshes; it does not modify the character or rig it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "character": {"type": "string", "description": "Optional character mesh transform. Defaults to the selected mesh transform."},
                "name": {"type": "string", "description": "Optional group name; defaults to tuxedo_blockout."},
                "front_axis": {"type": "string", "enum": ["+Z", "-Z"], "description": "Character-facing direction. Defaults to +Z."}
            },
        },
    },
    {
        "name": "maya_assign_material",
        "description": "Create or reuse a Lambert material with an RGB color and assign it to mesh transforms. This changes only material assignments on the supplied objects.",
        "inputSchema": {
            "type": "object",
            "required": ["objects", "material", "color"],
            "properties": {
                "objects": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "material": {"type": "string", "description": "Material name; letters, digits, and underscores only."},
                "color": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number", "minimum": 0, "maximum": 1}}
            },
        },
    },
    {
        "name": "maya_assign_file_texture",
        "description": "Create or safely reuse a Lambert material, file texture, and 2D placement node, connect the texture to material color, and assign it to explicit mesh transforms. The texture file must be inside a configured texture root.",
        "inputSchema": {
            "type": "object",
            "required": ["objects", "material", "texture_path"],
            "properties": {
                "objects": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "material": {"type": "string", "description": "Lambert material name; letters, digits, and underscores only."},
                "texture_path": {"type": "string", "description": "Absolute image path inside a configured texture root."},
                "file_node": {"type": "string", "description": "Optional file node name; defaults to <material>_file."},
                "color_space": {"type": "string", "description": "Optional Maya input color-space name, such as sRGB or Raw."}
            },
        },
    },
    {
        "name": "maya_set_transform",
        "description": "Set translation, rotation, or scale on one transform. This changes only the supplied transform attributes.",
        "inputSchema": {
            "type": "object",
            "required": ["object"],
            "properties": {
                "object": {"type": "string"},
                "translate": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}},
                "rotate": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}},
                "scale": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}}
            },
        },
    },
    {
        "name": "maya_parent",
        "description": "Parent one or more supplied transforms under another supplied transform without changing world-space positions.",
        "inputSchema": {
            "type": "object",
            "required": ["children", "parent"],
            "properties": {
                "children": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "parent": {"type": "string"}
            },
        },
    },
    {
        "name": "maya_bind_skin",
        "description": "Create new skin clusters for supplied clothing meshes using supplied joint transforms. Existing skin clusters are left untouched.",
        "inputSchema": {
            "type": "object",
            "required": ["meshes", "joints"],
            "properties": {
                "meshes": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "joints": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "max_influences": {"type": "integer", "minimum": 1, "maximum": 8, "description": "Defaults to 4."}
            },
        },
    },
    {
        "name": "maya_copy_skin_weights",
        "description": "Copy skin weights from one skinned character mesh to supplied already-skinned clothing meshes using closest-point matching.",
        "inputSchema": {
            "type": "object",
            "required": ["source_mesh", "target_meshes"],
            "properties": {
                "source_mesh": {"type": "string"},
                "target_meshes": {"type": "array", "minItems": 1, "items": {"type": "string"}}
            },
        },
    },
    {
        "name": "maya_export_fbx",
        "description": "Export supplied objects, or the current selection, as FBX inside the configured export folder (never overwriting). Supports optional animation range/baking and blocks leaked cameras, lights, or preview helper nodes by default.",
        "inputSchema": {
            "type": "object",
            "required": ["filename"],
            "properties": {
                "filename": {"type": "string", "description": "File name only; .fbx is added when omitted."},
                "objects": {"type": "array", "items": {"type": "string"}, "description": "Optional transforms to export. Defaults to current selection."},
                "include_animation": {"type": "boolean", "description": "Export animation curves/takes. Defaults to false."},
                "bake_animation": {"type": "boolean", "description": "Bake complex animation on export over [frame_start, frame_end]. Defaults to false."},
                "frame_start": {"type": "number", "description": "Optional start frame for animation export/baking."},
                "frame_end": {"type": "number", "description": "Optional end frame for animation export/baking."},
                "bake_step": {"type": "integer", "minimum": 1, "maximum": 60, "description": "Bake step in frames; defaults to 1."},
                "input_connections": {"type": "boolean", "description": "Include upstream input connections in FBX; defaults to false to keep rig controllers out of game deliverables."},
                "reject_preview_nodes": {"type": "boolean", "description": "Refuse export if cameras, lights, or preview-named helper nodes are inside the export hierarchy. Defaults to true."},
                "allow_preview_names": {"type": "boolean", "description": "Allow preview-like node names while still rejecting cameras and lights. Defaults to false."}
            },
        },
    },
    {
        "name": "maya_get_time_info",
        "description": "Read current frame, Maya time unit, FPS, playback/animation frame ranges, and optional BPM rhythm-to-frame markers. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bpm": {"type": "number", "minimum": 1, "maximum": 999, "description": "Optional tempo in beats per minute for beat-to-frame grid calculation."},
                "beats_per_bar": {"type": "integer", "minimum": 1, "maximum": 32, "description": "Beats per bar when bpm is supplied; defaults to 4."},
                "beat_origin_frame": {"type": "number", "description": "Frame number corresponding to beat 0; defaults to playbackMin."}
            },
        },
    },
    {
        "name": "maya_set_time_info",
        "description": "Set current frame, playback slider range, animation range, or scene integer FPS inside an atomic Undo Chunk.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "current_time": {"type": "number"},
                "playback_min": {"type": "number"},
                "playback_max": {"type": "number"},
                "animation_start": {"type": "number"},
                "animation_end": {"type": "number"},
                "fps": {"type": "number", "minimum": 1, "maximum": 1000},
                "update_animation_keys": {"type": "boolean", "description": "Rescale existing keyframe times when changing FPS; defaults to false."}
            },
        },
    },
    {
        "name": "maya_list_rig_controls",
        "description": "Scan NURBS rig controller transforms and/or joints (optionally scoped under a root DAG node or namespace), returning hierarchy, rotateOrder, keyable/animated channels, constraints, and world positions. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "root": {"type": "string", "description": "Optional root transform/joint to scope under."},
                "namespace": {"type": "string", "description": "Optional rig namespace filter."},
                "include_joints": {"type": "boolean", "description": "Include joint nodes; defaults to true."},
                "include_nurbs_controls": {"type": "boolean", "description": "Include transforms owning nurbsCurve shapes; defaults to true."},
                "only_animated": {"type": "boolean", "description": "Return only nodes with connected animCurves; defaults to false."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Maximum nodes returned; defaults to 300."}
            },
        },
    },
    {
        "name": "maya_get_channel_attributes",
        "description": "Read keyable/channel-box attributes (values, defaults, limits, locks, incoming connections, animCurves) plus world/local positions and unit quaternions for supplied or selected controls/joints, optionally evaluated at a specific frame. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "objects": {"type": "array", "items": {"type": "string"}, "description": "Optional controls/joints; defaults to current selection."},
                "frame": {"type": "number", "description": "Optional frame to evaluate DG state at without altering timeline/undo."},
                "include_non_keyable": {"type": "boolean", "description": "Include user-defined non-keyable attributes; defaults to false."}
            },
        },
    },
    {
        "name": "maya_set_attributes",
        "description": "Batch-edit unlocked writable channel attributes or reset attributes to default values across one or more controls/joints inside a single Undo Chunk, optionally setting keyframes.",
        "inputSchema": {
            "type": "object",
            "required": ["edits"],
            "properties": {
                "frame": {"type": "number", "description": "Optional target frame to move to before setting values."},
                "set_keyframe": {"type": "boolean", "description": "Also set a keyframe on each edited attribute; defaults to false."},
                "edits": {
                    "type": "array",
                    "minItems": 1,
                    "items": {
                        "type": "object",
                        "required": ["object"],
                        "properties": {
                            "object": {"type": "string"},
                            "attributes": {"type": "object", "description": "Map of attributeName -> number or boolean value."},
                            "reset_to_default": {"type": "array", "items": {"type": "string"}, "description": "Attribute names to reset to their rig default values."}
                        },
                    },
                }
            },
        },
    },
    {
        "name": "maya_get_keyframes",
        "description": "Read keyframe times, values, and in/out tangent types for supplied or selected controls/joints, optionally filtered by attributes and frame range. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "objects": {"type": "array", "items": {"type": "string"}},
                "attributes": {"type": "array", "items": {"type": "string"}},
                "frame_start": {"type": "number"},
                "frame_end": {"type": "number"}
            },
        },
    },
    {
        "name": "maya_set_keyframes",
        "description": "Set one or many keyframes across multiple controls, attributes, and frames with optional tangent types inside a single atomic Undo Chunk.",
        "inputSchema": {
            "type": "object",
            "required": ["keyframes"],
            "properties": {
                "default_in_tangent": {"type": "string", "enum": ["auto", "spline", "clamped", "linear", "flat", "step", "stepnext", "plateau", "fixed"]},
                "default_out_tangent": {"type": "string", "enum": ["auto", "spline", "clamped", "linear", "flat", "step", "stepnext", "plateau", "fixed"]},
                "keyframes": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10000,
                    "items": {
                        "type": "object",
                        "required": ["object", "attribute", "time", "value"],
                        "properties": {
                            "object": {"type": "string"},
                            "attribute": {"type": "string"},
                            "time": {"type": "number"},
                            "value": {"type": ["number", "boolean"]},
                            "in_tangent": {"type": "string"},
                            "out_tangent": {"type": "string"}
                        },
                    },
                }
            },
        },
    },
    {
        "name": "maya_delete_keyframes",
        "description": "Delete keyframes on explicit controls/joints within an explicit bounded [frame_start, frame_end] range inside an atomic Undo Chunk.",
        "inputSchema": {
            "type": "object",
            "required": ["objects", "frame_start", "frame_end"],
            "properties": {
                "objects": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "attributes": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "frame_start": {"type": "number"},
                "frame_end": {"type": "number"}
            },
        },
    },
    {
        "name": "maya_get_anim_curves",
        "description": "Read detailed Graph Editor animCurve data (keys, tangent types, angles, weights, lock state, and pre/postInfinity cycle modes) for supplied or selected objects. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "objects": {"type": "array", "items": {"type": "string"}},
                "attributes": {"type": "array", "items": {"type": "string"}}
            },
        },
    },
    {
        "name": "maya_set_anim_curve_tangents",
        "description": "Edit Graph Editor curve tangent types, broken/weighted tangent angles & weights, and pre/postInfinity cycle modes on explicit objects and attributes inside an atomic Undo Chunk.",
        "inputSchema": {
            "type": "object",
            "required": ["objects", "attributes"],
            "properties": {
                "objects": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "attributes": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "frame_start": {"type": "number"},
                "frame_end": {"type": "number"},
                "in_tangent_type": {"type": "string", "enum": ["auto", "spline", "clamped", "linear", "flat", "step", "stepnext", "plateau", "fixed"]},
                "out_tangent_type": {"type": "string", "enum": ["auto", "spline", "clamped", "linear", "flat", "step", "stepnext", "plateau", "fixed"]},
                "in_angle": {"type": "number"},
                "out_angle": {"type": "number"},
                "in_weight": {"type": "number"},
                "out_weight": {"type": "number"},
                "lock_tangents": {"type": "boolean"},
                "weighted_tangents": {"type": "boolean"},
                "pre_infinity": {"type": "string", "enum": ["constant", "linear", "cycle", "cycleRelative", "oscillate"]},
                "post_infinity": {"type": "string", "enum": ["constant", "linear", "cycle", "cycleRelative", "oscillate"]}
            },
        },
    },
    {
        "name": "maya_euler_filter",
        "description": "Run Maya Euler Filter across rotation animCurves (rotateX/Y/Z) of explicit controls/joints to eliminate 180/360-degree gimbal flips, wrapped in an Undo Chunk.",
        "inputSchema": {
            "type": "object",
            "required": ["objects"],
            "properties": {
                "objects": {"type": "array", "minItems": 1, "items": {"type": "string"}}
            },
        },
    },
    {
        "name": "maya_bake_animation",
        "description": "Bake IK, constraint, or procedural motion down to explicit keyframes over [frame_start, frame_end] with optional automatic Euler filtering, wrapped in an Undo Chunk.",
        "inputSchema": {
            "type": "object",
            "required": ["objects", "frame_start", "frame_end"],
            "properties": {
                "objects": {"type": "array", "minItems": 1, "items": {"type": "string"}},
                "frame_start": {"type": "number"},
                "frame_end": {"type": "number"},
                "sample_by": {"type": "number", "minimum": 0.01, "maximum": 60, "description": "Bake step; defaults to 1.0."},
                "attributes": {"type": "array", "items": {"type": "string"}},
                "smart_bake": {"type": "boolean", "description": "Sparse smart bake; defaults to false."},
                "preserve_outside_keys": {"type": "boolean", "description": "Preserve keys outside bake range; defaults to true."},
                "apply_euler_filter": {"type": "boolean", "description": "Run Euler Filter on baked rotation curves; defaults to true."},
                "delete_constraints_after_bake": {"type": "boolean", "description": "Delete incoming constraints after baking; defaults to false."}
            },
        },
    },
    {
        "name": "maya_project_to_camera",
        "description": "Project 3D joints, object-local offsets (e.g. prop stick tip/grip), deformed mesh vertices, or world points into a Maya camera's 2D screen pixel space across frames. Reports screen left/right zones, pixel displacement at display size, and 2D foreshortening ratios. Read-only.",
        "inputSchema": {
            "type": "object",
            "required": ["points"],
            "properties": {
                "camera": {"type": "string", "description": "Camera transform or shape; defaults to persp."},
                "width": {"type": "integer", "minimum": 64, "maximum": 8192, "description": "Target display width in pixels; defaults to 1920."},
                "height": {"type": "integer", "minimum": 64, "maximum": 8192, "description": "Target display height in pixels; defaults to 1080."},
                "frames": {"type": "array", "minItems": 1, "maxItems": 240, "items": {"type": "number"}},
                "points": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 200,
                    "items": {
                        "type": "object",
                        "required": ["label"],
                        "properties": {
                            "label": {"type": "string"},
                            "object": {"type": "string"},
                            "local_offset": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}},
                            "mesh": {"type": "string"},
                            "vertex_index": {"type": "integer", "minimum": 0},
                            "world_point": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}}
                        },
                    },
                },
                "segments": {
                    "type": "array",
                    "description": "Pairs of point labels [fromLabel, toLabel] to measure 2D screen pixel length, screen angle, depth direction, and foreshortening ratio.",
                    "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "string"}},
                }
            },
        },
    },
    {
        "name": "maya_analyze_motion_trajectories",
        "description": "Sample per-frame evaluated world & camera-screen trajectories for joints, prop offsets, or deformed vertices across [frame_start, frame_end]. Detects velocity spikes, direction reversals, hold overshoot micro-circles, planted foot contact drift, quaternion hemisphere flips, and loop boundary discontinuities. Read-only (optional SVG arc export).",
        "inputSchema": {
            "type": "object",
            "required": ["targets", "frame_start", "frame_end"],
            "properties": {
                "frame_start": {"type": "number"},
                "frame_end": {"type": "number"},
                "step": {"type": "number", "minimum": 0.1, "maximum": 30, "description": "Frame sampling step; defaults to 1.0."},
                "camera": {"type": "string", "description": "Optional camera for simultaneous 2D pixel trajectory projection."},
                "width": {"type": "integer", "minimum": 64, "maximum": 8192},
                "height": {"type": "integer", "minimum": 64, "maximum": 8192},
                "check_cycle": {"type": "boolean", "description": "Audit loop start/end pose, velocity, rotation continuity, and duplicate boundary stall frames; defaults to false."},
                "include_samples": {"type": "boolean", "description": "Include raw per-frame world/pixel coordinates; defaults to true."},
                "export_svg_filename": {"type": "string", "description": "Optional simple .svg filename to write a 2D motion-arc overlay under export_root/previews/."},
                "targets": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 64,
                    "items": {
                        "type": "object",
                        "required": ["label"],
                        "properties": {
                            "label": {"type": "string"},
                            "object": {"type": "string"},
                            "local_offset": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}},
                            "mesh": {"type": "string"},
                            "vertex_index": {"type": "integer", "minimum": 0},
                            "contact_ranges": {
                                "type": "array",
                                "description": "Frame intervals [[start, end], ...] where this target must remain planted without sliding.",
                                "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "number"}},
                            }
                        },
                    },
                }
            },
        },
    },
    {
        "name": "maya_check_mesh_clearance",
        "description": "Evaluate deformed polygon meshes mesh_a and mesh_b across specified frames (with forced DG update) to measure minimum surface clearance and detect skin/prop interpenetration. Read-only.",
        "inputSchema": {
            "type": "object",
            "required": ["mesh_a", "mesh_b"],
            "properties": {
                "mesh_a": {"type": "string"},
                "mesh_b": {"type": "string"},
                "frames": {"type": "array", "minItems": 1, "maxItems": 120, "items": {"type": "number"}},
                "vertex_indices_a": {"type": "array", "items": {"type": "integer", "minimum": 0}, "description": "Optional subset of vertex indices on mesh_a to check."},
                "region_min": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}, "description": "Optional world-space AABB min corner filter."},
                "region_max": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}, "description": "Optional world-space AABB max corner filter."}
            },
        },
    },
    {
        "name": "maya_snapshot_animation",
        "description": "Save a non-overwriting JSON snapshot of all keyable channel values and animCurves for supplied controls/joints (or under a rig root) into export_root/snapshots/ for non-destructive iteration.",
        "inputSchema": {
            "type": "object",
            "required": ["filename"],
            "properties": {
                "filename": {"type": "string", "description": "Simple snapshot name; .anim.json is added when omitted."},
                "objects": {"type": "array", "items": {"type": "string"}},
                "root": {"type": "string", "description": "Optional rig root transform/joint to snapshot all controls/joints beneath."}
            },
        },
    },
    {
        "name": "maya_diff_or_restore_animation",
        "description": "Compare current animation against a saved snapshot (verifying zero unintended changes inside protected_frame_ranges) when mode='diff', or restore curves/values inside an atomic Undo Chunk when mode='restore'.",
        "inputSchema": {
            "type": "object",
            "required": ["filename"],
            "properties": {
                "filename": {"type": "string"},
                "mode": {"type": "string", "enum": ["diff", "restore"], "description": "Defaults to 'diff'."},
                "objects": {"type": "array", "items": {"type": "string"}, "description": "Optional subset of objects to diff or restore."},
                "protected_frame_ranges": {
                    "type": "array",
                    "description": "Frame intervals [[start, end], ...] that must remain unchanged (in diff mode) or be selectively restored (in restore mode).",
                    "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "number"}},
                },
                "tolerance": {"type": "number", "minimum": 1e-8, "maximum": 1.0}
            },
        },
    },
    {
        "name": "maya_capture_viewport",
        "description": "Capture a single-frame PNG screenshot to export_root/previews/ (never overwriting) from an explicit camera or a temporary non-destructive review_view (front/side/left_side/right_side/back/top/three_quarter/oblique_side).",
        "inputSchema": {
            "type": "object",
            "required": ["filename"],
            "properties": {
                "filename": {"type": "string"},
                "camera": {"type": "string", "description": "Explicit camera transform or shape; defaults to persp when review_view is omitted."},
                "review_view": {"type": "string", "enum": ["front", "side", "right_side", "left_side", "back", "top", "three_quarter", "oblique_side"]},
                "focus_objects": {"type": "array", "items": {"type": "string"}, "description": "Objects to auto-frame when using review_view."},
                "frame": {"type": "number"},
                "width": {"type": "integer", "minimum": 128, "maximum": 4096, "description": "Defaults to 1280; values 128..4096 accepted."},
                "height": {"type": "integer", "minimum": 128, "maximum": 4096, "description": "Defaults to 720; values 128..4096 accepted."},
                "show_nurbs_curves": {"type": "boolean"},
                "show_joints": {"type": "boolean"},
                "show_wireframe": {"type": "boolean"},
                "show_ornaments": {"type": "boolean"}
            },
        },
    },
    {
        "name": "maya_playblast",
        "description": "Capture every single frame at native scene FPS (no dropped or interpolated frames) from an explicit camera or temporary review_view, encoding continuous H.264 .mp4 review videos at requested speeds (defaults to [1.0, 0.5] for mandatory real-time and half-speed review) under export_root/previews/.",
        "inputSchema": {
            "type": "object",
            "required": ["filename_prefix"],
            "properties": {
                "filename_prefix": {"type": "string", "description": "Safe alphanumeric/underscore prefix; produces <prefix>_1x.mp4 and <prefix>_0p5x.mp4."},
                "frame_start": {"type": "number"},
                "frame_end": {"type": "number"},
                "camera": {"type": "string"},
                "review_view": {"type": "string", "enum": ["front", "side", "right_side", "left_side", "back", "top", "three_quarter", "oblique_side"]},
                "focus_objects": {"type": "array", "items": {"type": "string"}},
                "speeds": {"type": "array", "minItems": 1, "maxItems": 4, "items": {"type": "number", "minimum": 0.1, "maximum": 4.0}, "description": "Playback speed multipliers; defaults to [1.0, 0.5]."},
                "width": {"type": "integer", "minimum": 128, "maximum": 4096},
                "height": {"type": "integer", "minimum": 128, "maximum": 4096},
                "keep_frames": {"type": "boolean", "description": "Keep raw intermediate PNG frames; defaults to false."},
                "show_nurbs_curves": {"type": "boolean"},
                "show_joints": {"type": "boolean"},
                "show_wireframe": {"type": "boolean"},
                "show_ornaments": {"type": "boolean"}
            },
        },
    },
    {
        "name": "maya_verify_exported_fbx",
        "description": "Re-import an exported FBX inside an isolated headless mayapy subprocess (never touching the active Maya scene) to verify joint names, unit root scale, FPS/duration, absence of leaked cameras/lights, post-bake quaternion flip freedom, and transform agreement with live scene nodes.",
        "inputSchema": {
            "type": "object",
            "required": ["filename"],
            "properties": {
                "filename": {"type": "string", "description": "Exported FBX filename inside export_root."},
                "expected_joints": {"type": "array", "items": {"type": "string"}},
                "compare_with_live_nodes": {"type": "array", "items": {"type": "string"}, "description": "Optional live scene joints/props whose world transforms are compared against the re-imported FBX."},
                "sample_frames": {"type": "array", "maxItems": 60, "items": {"type": "number"}}
            },
        },
    },
    {
        "name": "maya_save_scene_as",
        "description": "Save the current Maya scene as a brand-new .mb or .ma copy inside the current scene's folder (current_scene_dir) or export_root. Strictly refuses to overwrite any existing file or the original scene.",
        "inputSchema": {
            "type": "object",
            "required": ["filename"],
            "properties": {
                "filename": {"type": "string", "description": "New scene filename only (e.g. mokey_conduct_wave_idle.mb); .mb is appended if omitted."},
                "location": {"type": "string", "enum": ["current_scene_dir", "export_root"], "description": "Defaults to current_scene_dir when the open scene has a disk directory, otherwise export_root."}
            },
        },
    },
    {
        "name": "maya_undo",
        "description": "Trigger one Maya Undo step to roll back the most recent write Undo Chunk.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "maya_set_display_layers",
        "description": "Inspect all Maya displayLayers (visibility, hideOnPlayback / P column, displayType, memberCount) and Evaluation Manager GPU Override state; optionally enable playback visibility across all layers, update explicit layers, disable macOS Metal deformer GPU override, or flush Cached Playback inside an atomic Undo Chunk.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "enable_all_playback": {"type": "boolean", "description": "Set hideOnPlayback=false (Playback P=on) on all custom display layers; defaults to false."},
                "disable_gpu_override": {"type": "boolean", "description": "Disable deformer GPU override when meshes vanish during playback on macOS Metal; defaults to false."},
                "flush_playback_cache": {"type": "boolean", "description": "Flush Cached Playback cache; defaults to false."},
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["layer"],
                        "properties": {
                            "layer": {"type": "string"},
                            "visibility": {"type": "boolean"},
                            "hide_on_playback": {"type": "boolean"},
                            "display_type": {"type": "integer", "enum": [0, 1, 2], "description": "0=Normal, 1=Template, 2=Reference."}
                        },
                    },
                }
            },
        },
    },
    {
        "name": "maya_import_fbx",
        "description": "Safely import an existing .fbx prop or motion skeleton from allowlisted directories (export_root, configured asset_roots/texture_roots, or the open scene's directory), stripping any embedded script nodes and returning newly created root transforms, meshes, and joints.",
        "inputSchema": {
            "type": "object",
            "required": ["file_path"],
            "properties": {
                "file_path": {"type": "string", "description": "Absolute path to an existing .fbx file inside an allowlisted folder."},
                "use_namespace": {"type": "boolean", "description": "Import under an isolated namespace; defaults to true."},
                "namespace": {"type": "string", "description": "Optional explicit safe namespace identifier when use_namespace=true."}
            },
        },
    },
    {
        "name": "maya_attach_prop",
        "description": "Attach or detach a non-joint prop transform to a hand joint or rig controller via a non-destructive parentConstraint (never polluting export skeleton hierarchy or creating extra bindPose nodes), with optional target-local grip translation and Euler rotation offsets.",
        "inputSchema": {
            "type": "object",
            "required": ["prop"],
            "properties": {
                "mode": {"type": "string", "enum": ["attach", "detach"], "description": "Defaults to 'attach'."},
                "prop": {"type": "string", "description": "Prop transform to constrain or detach."},
                "target": {"type": "string", "description": "Target hand joint or rig controller (required when mode='attach')."},
                "maintain_offset": {"type": "boolean", "description": "Preserve current world-space offset instead of snapping to local_translate/local_rotate; defaults to false."},
                "local_translate": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}, "description": "Grip offset [x, y, z] in target's local frame when maintain_offset=false."},
                "local_rotate": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}, "description": "Grip XYZ Euler offset [rx, ry, rz] in degrees in target's local frame when maintain_offset=false."},
                "local_scale": {"type": "array", "minItems": 3, "maxItems": 3, "items": {"type": "number"}}
            },
        },
    },
    {
        "name": "maya_audit_biomechanics",
        "description": "Run a 3D humanoid/primate biomechanical structure & anatomical ROM audit across [frame_start, frame_end]. Checks elbow/knee hinge flexion, candy-wrapper wrist axial twist vs forearm pronation, behind-the-back coronal scapular plane violations, head/neck world pitch hyperextension, and 3D Center-of-Mass (COM) ground support. Read-only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "frame_start": {"type": "number"},
                "frame_end": {"type": "number"},
                "step": {"type": "number", "minimum": 0.25, "maximum": 30, "description": "Defaults to 1.0."},
                "rest_frame": {"type": "number", "description": "Optional explicit T-pose reference frame; defaults to skinCluster bindPreMatrix or frame 0."},
                "root": {"type": "string", "description": "Optional skeleton root transform/joint."},
                "namespace": {"type": "string", "description": "Optional character namespace."},
                "max_wrist_twist_deg": {"type": "number", "minimum": 5, "maximum": 180, "description": "Max allowed axial wrist twist relative to forearm; defaults to 38."},
                "max_wrist_swing_deg": {"type": "number", "minimum": 10, "maximum": 180, "description": "Max allowed wrist flexion/deviation swing; defaults to 75."},
                "max_elbow_flexion_deg": {"type": "number", "minimum": 30, "maximum": 178, "description": "Defaults to 152."},
                "max_knee_flexion_deg": {"type": "number", "minimum": 30, "maximum": 178, "description": "Defaults to 152."},
                "max_behind_chest_ratio": {"type": "number", "minimum": -0.5, "maximum": 1.5, "description": "Max allowed backward wrist excursion behind chest plane as fraction of arm length; defaults to 0.25."},
                "max_head_pitch_deg": {"type": "number", "minimum": 5, "maximum": 120, "description": "Max allowed world head pitch angle; defaults to 40."}
            },
        },
    },
    {
        "name": "maya_transfer_animation",
        "description": "Bridge animation between a Control-Rig master scene (e.g. AdvancedSkeleton MotionSystem) and a skinned game/cloth delivery scene across namespaces. 'export_baked_skeleton' non-destructively samples evaluated DeformationSystem joints into export_root/snapshots/<filename>.anim.json while excluding dynamic bones (defaults to ['Tail*', 'hair*']); 'apply_to_skeleton' maps and applies the snapshot onto the target skeleton by canonical joint name with Euler filtering.",
        "inputSchema": {
            "type": "object",
            "required": ["mode", "filename"],
            "properties": {
                "mode": {"type": "string", "enum": ["export_baked_skeleton", "apply_to_skeleton"]},
                "filename": {"type": "string", "description": "Snapshot filename under export_root/snapshots/; .anim.json is appended when omitted."},
                "skeleton_root": {"type": "string", "description": "Source DeformationSystem root joint (required when mode='export_baked_skeleton')."},
                "target_root": {"type": "string", "description": "Optional target skeleton root joint when mode='apply_to_skeleton'."},
                "target_namespace": {"type": "string", "description": "Optional target character namespace (e.g. 'mokey_adv_T') when mode='apply_to_skeleton'."},
                "frame_start": {"type": "number"},
                "frame_end": {"type": "number"},
                "exclude_patterns": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Glob patterns of dynamic joint names to exclude; defaults to ['Tail*', 'hair*']."
                }
            },
        },
    },
]


def _config_path():
    return Path(os.environ.get("MAYA_CODEX_BRIDGE_CONFIG", str(DEFAULT_CONFIG_PATH))).expanduser()


def _load_config():
    path = _config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise RuntimeError(f"找不到 Bridge 配置：{path}。请先运行 scripts/install_macos.py 并在 Maya 中加载插件。") from error
    except json.JSONDecodeError as error:
        raise RuntimeError(f"Bridge 配置不是有效 JSON：{path}") from error
    if not isinstance(data.get("token"), str) or not data["token"]:
        raise RuntimeError("Bridge 配置中没有有效 token。请重新运行安装脚本以生成新的本机令牌。")
    return data


def _bridge_call(action, payload):
    config = _load_config()
    port = int(config.get("port", 17321))
    request = json.dumps({"token": config["token"], "action": action, "payload": payload}, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.settimeout(180)
            client.sendall(request)
            response = client.makefile("rb").readline(MAX_MCP_MESSAGE_BYTES + 1)
    except OSError as error:
        raise RuntimeError(f"无法连接 Maya Bridge (127.0.0.1:{port})。请确认 Maya 2027 已打开且 maya_codex_bridge.py 已 Loaded。原始错误：{error}") from error
    if not response:
        raise RuntimeError("Maya Bridge 没有返回响应。请在 Maya Script Editor 中检查 Bridge 报错。")
    if len(response) > MAX_MCP_MESSAGE_BYTES:
        raise RuntimeError("Maya Bridge 响应超过安全大小限制。")
    try:
        decoded = json.loads(response.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("Maya Bridge 返回了无效响应。") from error
    if not decoded.get("ok"):
        raise RuntimeError(decoded.get("error", "Maya Bridge 操作失败。"))
    return decoded.get("result", {})


def _tool_result(name, arguments):
    known_tools = {tool["name"] for tool in TOOLS}
    if name not in known_tools:
        return {"content": [{"type": "text", "text": f"未知 Maya 工具：{name}"}], "isError": True}
    try:
        result = _bridge_call(name, arguments or {})
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}], "isError": False}
    except (RuntimeError, ValueError, TypeError) as error:
        return {"content": [{"type": "text", "text": str(error)}], "isError": True}


def _debug(event, **fields):
    if not DEBUG_LOG_PATH:
        return
    record = {"event": event, **fields}
    try:
        with open(DEBUG_LOG_PATH, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
    except OSError:
        pass


def _read_message():
    global _stdio_framing
    while True:
        raw = sys.stdin.buffer.readline(MAX_MCP_MESSAGE_BYTES + 1)
        if not raw:
            return None
        if len(raw) > MAX_MCP_MESSAGE_BYTES:
            raise ValueError("MCP stdio 消息超过安全大小限制。")
        if raw.strip():
            break

    if raw.lower().startswith(b"content-length:"):
        _stdio_framing = "content-length"
        headers = {}
        while True:
            line = raw.decode("utf-8").strip()
            if not line:
                break
            if ":" not in line:
                raise ValueError("MCP stdio 消息头格式无效。")
            key, value = line.split(":", 1)
            headers[key.lower()] = value.strip()
            raw = sys.stdin.buffer.readline(MAX_MCP_MESSAGE_BYTES + 1)
            if not raw:
                raise ValueError("MCP stdio 消息头未完整读取。")
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError as error:
            raise ValueError("MCP stdio 的 Content-Length 不是整数。") from error
        if length <= 0 or length > MAX_MCP_MESSAGE_BYTES:
            raise ValueError("MCP stdio 的 Content-Length 无效或超过安全限制。")
        body = sys.stdin.buffer.read(length)
        if len(body) != length:
            raise ValueError("MCP stdio 消息体未完整读取。")
        return json.loads(body.decode("utf-8"))

    _stdio_framing = "newline"
    return json.loads(raw.decode("utf-8"))


def _write_message(payload):
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_MCP_MESSAGE_BYTES:
        raise ValueError("MCP stdio 响应超过安全大小限制。")
    if _stdio_framing == "content-length":
        sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
        sys.stdout.buffer.write(body)
    else:
        sys.stdout.buffer.write(body + b"\n")
    sys.stdout.buffer.flush()


def _handle(message):
    method = message.get("method")
    params = message.get("params", {})
    if method == "initialize":
        requested_version = params.get("protocolVersion")
        protocol_version = requested_version if isinstance(requested_version, str) and requested_version else DEFAULT_PROTOCOL_VERSION
        return {"protocolVersion": protocol_version, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": {"name": "maya-codex-bridge", "version": "0.4.0"}}
    if method in ("notifications/initialized", "notifications/cancelled"):
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return _tool_result(params.get("name", ""), params.get("arguments", {}))
    if method == "ping":
        return {}
    return {"error": {"code": -32601, "message": f"Method not found: {method}"}}


def main():
    _debug("server_started", pid=os.getpid())
    while True:
        try:
            message = _read_message()
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as error:
            _write_message({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(error)}})
            continue
        if message is None:
            _debug("stdin_closed")
            return
        _debug("message_received", framing=_stdio_framing, method=message.get("method"), id=message.get("id"))
        response = _handle(message)
        if "id" in message:
            if "error" in response:
                _write_message({"jsonrpc": "2.0", "id": message["id"], "error": response["error"]})
            else:
                _write_message({"jsonrpc": "2.0", "id": message["id"], "result": response})
            _debug("response_sent", framing=_stdio_framing, id=message.get("id"))


if __name__ == "__main__":
    main()
