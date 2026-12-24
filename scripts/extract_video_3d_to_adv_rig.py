#!/usr/bin/env python3
"""Apple Silicon 本地单目实拍视频 -> 3D 身体骨骼 + 3D 手掌法线 -> Maya AdvancedSkeleton 控制器动画提取器。

设计目标：
1. 全本地 Apple Silicon (arm64 CPU/Metal) 秒级运行，零 CUDA 依赖。
2. 同时运行 MediaPipe Pose Landmarker Heavy (33 点米制重力世界 3D 骨骼) 与 Hand Landmarker (21 点三维手部追踪)，
   从真人实拍手部直接解算真实的 3D 掌心法线向量（腕->食指掌指关节 x 腕->小指掌指关节）与前臂旋前角，
   彻底解决纯身体动捕无法区分“掌心向下”与“掌心向上”的问题。
3. 支持三维左右镜像 (--mirror)：即使拍摄者习惯用右手拿笔表演，也可一键精确镜像为左撇子角色动作。
4. 采用零相位 Savitzky-Golay 平滑滤波消除单目视频高频抖动，并按生物力学比例与关节生理活动度 (ROM) 限位，
   直接输出适用于 AdvancedSkeleton 控制器母场景 (如 mokey_adv_T.mb) 的 .anim.json 动画快照，
   双脚默认启用原生 IKLeg_L/R 锁地以适配三头身 Q 版角色比例、杜绝动捕滑步。
"""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import sys
from typing import Dict, List, Optional, Tuple

import cv2
import mediapipe as mp
from mediapipe.tasks import python as mp_python
from mediapipe.tasks.python import vision as mp_vision
import numpy as np
from scipy.signal import savgol_filter


DEFAULT_MODEL_DIR = Path(
    os.environ.get(
        "MAYA_CODEX_VIDEO3D_MODELS",
        str(Path(__file__).resolve().parents[2] / "VideoMotion3D" / "models"),
    )
)
DEFAULT_EXPORT_SNAPSHOT_DIR = Path.home() / "Documents" / "MayaCodexBridgeExports" / "snapshots"

# MediaPipe Pose Landmarker 关键索引
MP_NOSE = 0
MP_LEFT_EAR = 7
MP_RIGHT_EAR = 8
MP_LEFT_SHOULDER = 11
MP_RIGHT_SHOULDER = 12
MP_LEFT_ELBOW = 13
MP_RIGHT_ELBOW = 14
MP_LEFT_WRIST = 15
MP_RIGHT_WRIST = 16
MP_LEFT_PINKY = 17
MP_RIGHT_PINKY = 18
MP_LEFT_INDEX = 19
MP_RIGHT_INDEX = 20
MP_LEFT_THUMB = 21
MP_RIGHT_THUMB = 22
MP_LEFT_HIP = 23
MP_RIGHT_HIP = 24
MP_LEFT_KNEE = 25
MP_RIGHT_KNEE = 26
MP_LEFT_ANKLE = 27
MP_RIGHT_ANKLE = 28

# MediaPipe Hand Landmarker 关键索引
HAND_WRIST = 0
HAND_THUMB_MCP = 2
HAND_INDEX_MCP = 5
HAND_MIDDLE_MCP = 9
HAND_PINKY_MCP = 17


def _unit(v: np.ndarray, fallback: Tuple[float, float, float] = (0.0, 1.0, 0.0)) -> np.ndarray:
    """将三维向量归一化为单位向量，零向量回退到安全默认轴。"""
    n = float(np.linalg.norm(v))
    if n < 1e-8:
        return np.array(fallback, dtype=np.float64)
    return np.asarray(v, dtype=np.float64) / n


def _clamp(val: float, lo: float, hi: float) -> float:
    return float(max(lo, min(hi, val)))


def _smooth_track(arr: np.ndarray, window: int = 7, poly: int = 2) -> np.ndarray:
    """沿时间轴执行零相位 Savitzky-Golay 滤波，消除单目深度抖动且不引入节拍延迟。"""
    n = arr.shape[0]
    if n < 5 or window <= 2:
        return arr.copy()
    w = min(window, n if n % 2 == 1 else n - 1)
    if w < 3:
        return arr.copy()
    p = min(poly, w - 1)
    return savgol_filter(arr, window_length=w, polyorder=p, axis=0, mode="interp")


def _resample_linear(arr: np.ndarray, src_times: np.ndarray, dst_times: np.ndarray) -> np.ndarray:
    """将任意源视频帧率轨迹线性重采样到目标 Maya 整数帧率时间网格。"""
    flat = arr.reshape(arr.shape[0], -1)
    out = np.zeros((len(dst_times), flat.shape[1]), dtype=np.float64)
    for col in range(flat.shape[1]):
        out[:, col] = np.interp(dst_times, src_times, flat[:, col])
    return out.reshape((len(dst_times),) + arr.shape[1:])


def _mp_world_to_maya_coords(pt_xyz: Tuple[float, float, float], mirror_x: bool = False) -> np.ndarray:
    """将 MediaPipe 米制重力世界坐标转换为 Maya 标准角色朝向坐标系 (+Y 向上, +Z 角色朝前, +X 角色解剖左侧)。
    MediaPipe World 坐标系：原点在双髋中心，+X 指向画面右侧，+Y 指向重力下方，+Z 指向相机方向。
    当真人面对镜头站立时：
      - 角色正前方 (+Z_maya) 朝向相机 -> -Z_mp (注意 MediaPipe Z 朝相机为负值，故 -z_mp 为朝镜头前方 +Z_maya)
      - 角色头顶上方 (+Y_maya) -> -Y_mp
      - 角色解剖左侧 (+X_maya，正面画面右侧) -> +X_mp
    若开启 mirror_x=True（演员用右手表演希望镜像给角色左手），对 X 轴取反并互换左右肢体槽位。
    """
    x_mp, y_mp, z_mp = float(pt_xyz[0]), float(pt_xyz[1]), float(pt_xyz[2])
    x_maya = -x_mp if mirror_x else x_mp
    y_maya = -y_mp
    z_maya = -z_mp
    return np.array([x_maya, y_maya, z_maya], dtype=np.float64)


def _compute_hand_palm_normal_and_dir(
    hand_pts_maya: np.ndarray,
    is_anatomical_left_hand: bool,
) -> Tuple[np.ndarray, np.ndarray]:
    """由 21 点三维手部关节点计算真实 3D 手掌延伸方向 (Wrist -> MiddleMCP) 与掌心朝向法线单位向量。
    对解剖左手：大拇指/食指在桡侧，小指在尺侧，从手背看 (IndexMCP - Wrist) x (PinkyMCP - Wrist) 指向掌心正下方！
    对解剖右手：手性相反，(PinkyMCP - Wrist) x (IndexMCP - Wrist) 指向掌心方向。
    """
    w = hand_pts_maya[HAND_WRIST]
    idx = hand_pts_maya[HAND_INDEX_MCP]
    mid = hand_pts_maya[HAND_MIDDLE_MCP]
    pky = hand_pts_maya[HAND_PINKY_MCP]
    hand_dir = _unit(mid - w, (1.0 if is_anatomical_left_hand else -1.0, 0.0, 0.0))
    v_idx = idx - w
    v_pky = pky - w
    if is_anatomical_left_hand:
        palm_n = _unit(np.cross(v_idx, v_pky), (0.0, -1.0, 0.0))
    else:
        palm_n = _unit(np.cross(v_pky, v_idx), (0.0, -1.0, 0.0))
    return hand_dir, palm_n


def extract_3d_tracks_from_video(
    video_path: Path,
    model_dir: Path,
    mirror: bool = False,
    target_fps: float = 24.0,
    smooth_window: int = 7,
) -> Dict:
    """从输入 MP4/MOV 视频逐帧提取 33 点 3D 身体坐标与左右手 3D 掌心法线。"""
    pose_model = model_dir / "pose_landmarker_heavy.task"
    hand_model = model_dir / "hand_landmarker.task"
    if not pose_model.is_file() or not hand_model.is_file():
        raise FileNotFoundError(
            f"缺少 MediaPipe 3D 模型文件：{pose_model} 或 {hand_model}。请先运行模型下载步骤。"
        )

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开输入视频：{video_path}")
    src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 24.0)
    if src_fps <= 1.0 or not math.isfinite(src_fps):
        src_fps = 24.0

    pose_opts = mp_vision.PoseLandmarkerOptions(
        base_options=mp_python.BaseOptions(model_asset_path=str(pose_model)),
        running_mode=mp_vision.RunningMode.VIDEO,
        num_poses=1,
        min_pose_detection_confidence=0.45,
        min_pose_presence_confidence=0.45,
        min_tracking_confidence=0.45,
    )
    hand_opts = mp_vision.HandLandmarkerOptions(
        base_options=mp_python.BaseOptions(model_asset_path=str(hand_model)),
        running_mode=mp_vision.RunningMode.VIDEO,
        num_hands=2,
        min_hand_detection_confidence=0.40,
        min_hand_presence_confidence=0.40,
        min_tracking_confidence=0.40,
    )

    raw_body_frames: List[np.ndarray] = []
    raw_palm_L: List[np.ndarray] = []
    raw_palm_R: List[np.ndarray] = []
    raw_hdir_L: List[np.ndarray] = []
    raw_hdir_R: List[np.ndarray] = []
    src_times: List[float] = []

    # 左右槽位映射（当 mirror=True 时，把演员右半身映射为角色解剖左半身！）
    swap_pairs = [
        (MP_LEFT_EAR, MP_RIGHT_EAR),
        (MP_LEFT_SHOULDER, MP_RIGHT_SHOULDER),
        (MP_LEFT_ELBOW, MP_RIGHT_ELBOW),
        (MP_LEFT_WRIST, MP_RIGHT_WRIST),
        (MP_LEFT_PINKY, MP_RIGHT_PINKY),
        (MP_LEFT_INDEX, MP_RIGHT_INDEX),
        (MP_LEFT_THUMB, MP_RIGHT_THUMB),
        (MP_LEFT_HIP, MP_RIGHT_HIP),
        (MP_LEFT_KNEE, MP_RIGHT_KNEE),
        (MP_LEFT_ANKLE, MP_RIGHT_ANKLE),
    ]

    last_valid_body = np.zeros((33, 3), dtype=np.float64)
    last_palm_l = np.array([0.0, -1.0, 0.2], dtype=np.float64)
    last_palm_r = np.array([0.0, -1.0, 0.2], dtype=np.float64)
    last_hdir_l = np.array([1.0, 0.0, 0.0], dtype=np.float64)
    last_hdir_r = np.array([-1.0, 0.0, 0.0], dtype=np.float64)
    hand_track_hits_L = 0
    hand_track_hits_R = 0
    pose_hits = 0

    with mp_vision.PoseLandmarker.create_from_options(pose_opts) as pose_tracker, \
         mp_vision.HandLandmarker.create_from_options(hand_opts) as hand_tracker:
        frame_idx = 0
        last_ts_ms = -1
        while True:
            ok, bgr = cap.read()
            if not ok:
                break
            t_sec = frame_idx / src_fps
            ts_ms = int(round(t_sec * 1000.0))
            if ts_ms <= last_ts_ms:
                ts_ms = last_ts_ms + 1
            last_ts_ms = ts_ms

            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)

            pose_res = pose_tracker.detect_for_video(mp_img, ts_ms)
            hand_res = hand_tracker.detect_for_video(mp_img, ts_ms)

            if pose_res.pose_world_landmarks:
                pose_hits += 1
                wlm = pose_res.pose_world_landmarks[0]
                pts = np.array(
                    [_mp_world_to_maya_coords((lm.x, lm.y, lm.z), mirror_x=mirror) for lm in wlm],
                    dtype=np.float64,
                )
                if mirror:
                    for ia, ib in swap_pairs:
                        pts[[ia, ib]] = pts[[ib, ia]]
                last_valid_body = pts

                # 先由身体手部三点 (Wrist, Index, Pinky) 计算兜底掌心法线，若精细 HandLandmarker 命中则覆盖为高精度值
                for side_is_left, i_w, i_idx, i_pky in (
                    (True, MP_LEFT_WRIST, MP_LEFT_INDEX, MP_LEFT_PINKY),
                    (False, MP_RIGHT_WRIST, MP_RIGHT_INDEX, MP_RIGHT_PINKY),
                ):
                    vw = pts[i_idx] - pts[i_w]
                    vp = pts[i_pky] - pts[i_w]
                    hd = _unit(0.5 * (vw + vp), (1.0 if side_is_left else -1.0, 0.0, 0.0))
                    pn = _unit(np.cross(vw, vp) if side_is_left else np.cross(vp, vw), (0.0, -1.0, 0.0))
                    if side_is_left:
                        last_hdir_l, last_palm_l = hd, pn
                    else:
                        last_hdir_r, last_palm_r = hd, pn

            if hand_res.hand_world_landmarks and hand_res.handedness:
                for h_lms, h_cls in zip(hand_res.hand_world_landmarks, hand_res.handedness):
                    raw_label = h_cls[0].category_name  # MediaPipe 视角标签 ("Left" / "Right")
                    h_pts = np.array(
                        [_mp_world_to_maya_coords((lm.x, lm.y, lm.z), mirror_x=mirror) for lm in h_lms],
                        dtype=np.float64,
                    )
                    # 用手腕 2D/3D 位置与当前身体左右腕距离最近邻匹配，避免自拍/正拍镜像标签混淆！
                    # 注意 hand_world_landmarks 以手中心为局部原点，我们结合归一化屏幕坐标匹配左右手归属：
                    # 找到对应的归一化图像坐标
                    idx_hand = hand_res.hand_world_landmarks.index(h_lms)
                    norm_wrist = hand_res.hand_landmarks[idx_hand][HAND_WRIST]
                    # 屏幕 X: norm_wrist.x in [0, 1]，正面镜头下角色解剖左手在画面右半边 (x > 0.5)
                    scr_x = (1.0 - norm_wrist.x) if mirror else norm_wrist.x
                    if pose_res.pose_landmarks:
                        plm = pose_res.pose_landmarks[0]
                        lw_x = (1.0 - plm[MP_RIGHT_WRIST].x) if mirror else plm[MP_LEFT_WRIST].x
                        rw_x = (1.0 - plm[MP_LEFT_WRIST].x) if mirror else plm[MP_RIGHT_WRIST].x
                        is_left = abs(scr_x - lw_x) <= abs(scr_x - rw_x)
                    else:
                        is_left = (raw_label == "Right") if mirror else (raw_label == "Left")

                    hd, pn = _compute_hand_palm_normal_and_dir(h_pts, is_anatomical_left_hand=is_left)
                    if is_left:
                        last_hdir_l, last_palm_l = hd, pn
                        hand_track_hits_L += 1
                    else:
                        last_hdir_r, last_palm_r = hd, pn
                        hand_track_hits_R += 1

            raw_body_frames.append(last_valid_body.copy())
            raw_palm_L.append(last_palm_l.copy())
            raw_palm_R.append(last_palm_r.copy())
            raw_hdir_L.append(last_hdir_l.copy())
            raw_hdir_R.append(last_hdir_r.copy())
            src_times.append(t_sec)
            frame_idx += 1

    cap.release()
    if pose_hits == 0 or len(raw_body_frames) < 2:
        raise RuntimeError(f"视频中未检测到有效人物姿态：{video_path}")

    src_t = np.array(src_times, dtype=np.float64)
    duration = float(src_t[-1])
    out_frame_count = max(2, int(round(duration * target_fps)) + 1)
    dst_t = np.arange(out_frame_count, dtype=np.float64) / target_fps

    body_arr = _smooth_track(_resample_linear(np.stack(raw_body_frames, axis=0), src_t, dst_t), smooth_window)
    palm_l_arr = _smooth_track(_resample_linear(np.stack(raw_palm_L, axis=0), src_t, dst_t), smooth_window)
    palm_r_arr = _smooth_track(_resample_linear(np.stack(raw_palm_R, axis=0), src_t, dst_t), smooth_window)
    hdir_l_arr = _smooth_track(_resample_linear(np.stack(raw_hdir_L, axis=0), src_t, dst_t), smooth_window)
    hdir_r_arr = _smooth_track(_resample_linear(np.stack(raw_hdir_R, axis=0), src_t, dst_t), smooth_window)

    # 重新单位化平滑后的方向向量
    for i in range(out_frame_count):
        palm_l_arr[i] = _unit(palm_l_arr[i], (0.0, -1.0, 0.0))
        palm_r_arr[i] = _unit(palm_r_arr[i], (0.0, -1.0, 0.0))
        hdir_l_arr[i] = _unit(hdir_l_arr[i], (1.0, 0.0, 0.0))
        hdir_r_arr[i] = _unit(hdir_r_arr[i], (-1.0, 0.0, 0.0))

    return {
        "sourceVideo": str(video_path),
        "sourceFps": round(src_fps, 4),
        "targetFps": target_fps,
        "mirrored": mirror,
        "frameCount": out_frame_count,
        "poseDetectionFrames": pose_hits,
        "handTrackFramesLeft": hand_track_hits_L,
        "handTrackFramesRight": hand_track_hits_R,
        "body": body_arr,
        "palmNormalL": palm_l_arr,
        "palmNormalR": palm_r_arr,
        "handDirL": hdir_l_arr,
        "handDirR": hdir_r_arr,
    }


def _solve_fk_arm_angles_for_adv_rig(
    shoulder_pos: np.ndarray,
    elbow_pos: np.ndarray,
    wrist_pos: np.ndarray,
    chest_right_to_left: np.ndarray,
    chest_up: np.ndarray,
    chest_fwd: np.ndarray,
    palm_normal: np.ndarray,
    hand_dir: np.ndarray,
    is_left: bool,
) -> Dict[str, List[float]]:
    """将真实 3D 上臂、前臂、手掌延伸与掌心法线分解为符合灵长类生物力学与 AdvancedSkeleton FK 控制器归零对称约定的局部欧拉角。

    AdvancedSkeleton T-Pose 归零控制器约定（左右镜像同号对称！）：
    - FKScapula_L/R: 承担上臂抬升 >15° 部分的 1:3 肩胛-肱骨联动节律，避免三角肌塌陷；
    - FKShoulder_L/R (ro=zyx):
        * rotateY (+前收 / -后展): 手臂从身体正侧面往正前方合拢的角度；
        * rotateZ (+下垂 / -上举): T-Pose 水平外伸为 0°，自然垂放约为 +55°~+65°，高举过肩为负值；
        * rotateX (肱骨纵轴内旋/外旋，决定肘窝与前臂旋前基准面！);
    - FKElbow_L/R (ro=zyx):
        * 严格锁定纯 1-DOF 生理铰链屈曲 (rotateY/rotateZ 为主屈伸平面，硬限制禁止反关节超伸，前臂旋前平摊在 rotateX <= ±55°)；
    - FKWrist_L/R (ro=zyx):
        * 严格禁止拧麻花 (轴向 rotateX 硬限位在 [-25°, +25°] 内！)，仅保留自然屈伸与尺桡偏 ([-45°, +45°])。
    """
    side_sign = 1.0 if is_left else -1.0
    outward_axis = chest_right_to_left * side_sign  # 角色该侧手臂 T-Pose 水平外伸主轴 (+X 为左臂, -X 为右臂)

    u_vec = _unit(elbow_pos - shoulder_pos, (side_sign, -0.5, 0.1))
    f_vec = _unit(wrist_pos - elbow_pos, (side_sign, -0.3, 0.3))

    # 1. 上臂在胸廓坐标系下的球面仰角与前后偏角
    u_out = float(np.dot(u_vec, outward_axis))
    u_up = float(np.dot(u_vec, chest_up))
    u_fwd = float(np.dot(u_vec, chest_fwd))

    horiz_mag = max(1e-5, math.hypot(u_out, u_fwd))
    elev_deg = math.degrees(math.atan2(u_up, horiz_mag))        # +向上举, -向下垂
    fwd_deg = math.degrees(math.atan2(u_fwd, max(0.05, u_out))) # +向前收, -向后展 (严禁 <-18° 越过肩胛面反掰到背后！)
    fwd_deg = _clamp(fwd_deg, -16.0, 82.0)
    elev_deg = _clamp(elev_deg, -75.0, 72.0)

    # 肩胛-肱骨 1:3 协同节律：高举时自动抬肩胛骨，低垂时微沉
    scap_lift = _clamp((elev_deg - 10.0) * 0.25, -8.0, 16.0)
    scap_protract = _clamp(fwd_deg * 0.18, -4.0, 12.0)
    sh_elev_net = elev_deg - scap_lift
    sh_fwd_net = fwd_deg - scap_protract

    # 2. 纯 1-DOF 肘部生理铰链屈曲角 (0° = 完全伸直向外拉直, +° = 自然前屈)
    cos_elbow = _clamp(float(np.dot(u_vec, f_vec)), -0.98, 0.9995)
    elbow_bend_deg = _clamp(math.degrees(math.acos(cos_elbow)), 3.0, 138.0)

    # 由肘部弯曲平面法线 (u_vec x f_vec) 反求肱骨真实的轴向旋转角 (Shoulder rotateX)，使肘部仅做纯单轴铰链弯曲！
    bend_normal = np.cross(u_vec, f_vec)
    bn_len = float(np.linalg.norm(bend_normal))
    if bn_len > 0.06:
        bn_unit = bend_normal / bn_len
        # 在标准 T-Pose 无自旋下，向前屈肘 (+rotateY) 的弯曲平面法线指向胸廓上方 (+chest_up)
        ref_n = _unit(chest_up - u_vec * float(np.dot(chest_up, u_vec)), (0.0, 1.0, 0.0))
        ref_b = _unit(np.cross(u_vec, ref_n), (0.0, 0.0, 1.0))
        hum_roll = math.degrees(math.atan2(float(np.dot(bn_unit, ref_b)), float(np.dot(bn_unit, ref_n))))
        # 灵长类肱骨生理内/外旋范围限制，杜绝翻转跳变
        hum_roll = _clamp(hum_roll * side_sign, -52.0, 58.0)
    else:
        hum_roll = 8.0  # 手臂接近完全伸直时保持肘尖自然朝下偏后的舒适解剖角

    # 3. 前臂旋前/旋后 (Pronation/Supination) 与手腕二维屈伸/尺桡偏：
    # 在默认掌心向下 (T-Pose) 基准下，掌心法线天然接近 -chest_up (朝下)；
    # 用实测 3D 掌心法线 palm_normal 围绕前臂轴 f_vec 的旋转角，分配 75% 到前臂旋前 (Elbow.rotateX，由 AdvancedSkeleton ElbowPart1/2 自动均摊！)，仅 25% 到手腕 (<= ±22°)！
    palm_proj = palm_normal - f_vec * float(np.dot(palm_normal, f_vec))
    down_ref = -chest_up - f_vec * float(np.dot(-chest_up, f_vec))
    if float(np.linalg.norm(palm_proj)) > 0.1 and float(np.linalg.norm(down_ref)) > 0.1:
        p_u = _unit(palm_proj)
        d_u = _unit(down_ref)
        cross_pd = float(np.dot(np.cross(d_u, p_u), f_vec))
        pronation_delta = math.degrees(math.atan2(cross_pd, _clamp(float(np.dot(d_u, p_u)), -1.0, 1.0))) * side_sign
        pronation_delta = _clamp(pronation_delta, -75.0, 75.0)
    else:
        pronation_delta = 0.0

    forearm_twist = _clamp(0.75 * pronation_delta, -55.0, 55.0)
    wrist_twist = _clamp(0.25 * pronation_delta, -22.0, 22.0)

    # 手腕相对于前臂方向的自然屈伸 (Flexion/Extension) 与尺桡偏 (Deviation)
    h_rel = hand_dir - f_vec * float(np.dot(hand_dir, f_vec))
    palm_u = _unit(palm_normal, (0.0, -1.0, 0.0))
    radial_u = _unit(np.cross(palm_u, f_vec) * side_sign, (0.0, 0.0, 1.0))
    wrist_flex_deg = _clamp(math.degrees(math.asin(_clamp(float(np.dot(h_rel, palm_u)), -0.7, 0.7))), -42.0, 42.0)
    wrist_dev_deg = _clamp(math.degrees(math.asin(_clamp(float(np.dot(h_rel, radial_u)), -0.55, 0.55))), -28.0, 32.0)

    return {
        "scapula": [0.0, round(-scap_lift, 4), round(scap_protract, 4)],
        "shoulder": [round(hum_roll, 4), round(sh_fwd_net, 4), round(-sh_elev_net, 4)],
        "elbow": [round(forearm_twist, 4), round(elbow_bend_deg, 4), 0.0],
        "wrist": [round(wrist_twist, 4), round(wrist_dev_deg, 4), round(wrist_flex_deg, 4)],
    }


def build_adv_controller_snapshot(
    tracks: Dict,
    start_frame: int = 1,
    chibi_head_scale: float = 0.60,
    controller_prefix: str = "",
    left_hand_holding_prop: bool = True,
) -> Dict:
    """将平滑后的 3D 身体与手掌轨迹映射为 AdvancedSkeleton (mokey_adv_T.mb) 控制器动画快照 (.anim.json)。"""
    n_frames = tracks["frameCount"]
    fps = tracks["targetFps"]
    body = tracks["body"]
    palm_l = tracks["palmNormalL"]
    palm_r = tracks["palmNormalR"]
    hdir_l = tracks["handDirL"]
    hdir_r = tracks["handDirR"]

    ns = f"{controller_prefix.strip().strip(':')}:" if controller_prefix.strip() else ""

    # 以首帧双髋、双肩高度标定真人与小猴 Q 版躯干比例（小猴骨盆高约 2.77 cm -> 位移缩放系数 ~3.2 cm/m）
    hip_mid_0 = 0.5 * (body[0, MP_LEFT_HIP] + body[0, MP_RIGHT_HIP])
    sh_mid_0 = 0.5 * (body[0, MP_LEFT_SHOULDER] + body[0, MP_RIGHT_SHOULDER])
    human_torso_m = max(0.28, float(np.linalg.norm(sh_mid_0 - hip_mid_0)))
    monkey_torso_cm = 1.65
    pelvis_scale = monkey_torso_cm / human_torso_m

    ctrl_series: Dict[str, Dict[str, List[float]]] = {}

    def _push(ctrl_short: str, attr: str, val: float):
        full_ctrl = f"{ns}{ctrl_short}"
        ctrl_series.setdefault(full_ctrl, {}).setdefault(attr, []).append(round(float(val), 5))

    for i in range(n_frames):
        pts = body[i]
        l_hip, r_hip = pts[MP_LEFT_HIP], pts[MP_RIGHT_HIP]
        l_sh, r_sh = pts[MP_LEFT_SHOULDER], pts[MP_RIGHT_SHOULDER]
        hip_mid = 0.5 * (l_hip + r_hip)
        sh_mid = 0.5 * (l_sh + r_sh)

        # 1. 骨盆平移与旋转 -> RootX_M (双腿由 IKLeg_L/R 锁死地面，骨盆带动自然重心转移与微蹲)
        pelvis_delta = (hip_mid - hip_mid_0) * pelvis_scale
        _push("RootX_M", "translateX", _clamp(pelvis_delta[0], -0.45, 0.45))
        _push("RootX_M", "translateY", _clamp(pelvis_delta[1], -0.42, 0.22))
        _push("RootX_M", "translateZ", _clamp(pelvis_delta[2], -0.35, 0.35))

        hip_vec = _unit(l_hip - r_hip, (1.0, 0.0, 0.0))      # 右髋指向左髋 (+X)
        pelvis_yaw = _clamp(math.degrees(math.atan2(-hip_vec[2], max(0.1, hip_vec[0]))), -38.0, 38.0)
        pelvis_roll = _clamp(math.degrees(math.asin(_clamp(hip_vec[1], -0.5, 0.5))), -18.0, 18.0)

        spine_vec = _unit(sh_mid - hip_mid, (0.0, 1.0, 0.0))
        torso_pitch = _clamp(math.degrees(math.asin(_clamp(spine_vec[2], -0.45, 0.45))), -20.0, 22.0)
        torso_side_lean = _clamp(-math.degrees(math.asin(_clamp(spine_vec[0], -0.45, 0.45))), -20.0, 20.0)

        _push("RootX_M", "rotateX", pelvis_yaw * 0.55)
        _push("RootX_M", "rotateY", pelvis_roll * 0.65)
        _push("RootX_M", "rotateZ", torso_pitch * 0.35)

        # 2. 胸腰旋转均匀分配到 FKSpine1_M 与 FKChest_M
        sh_vec = _unit(l_sh - r_sh, (1.0, 0.0, 0.0))
        chest_world_yaw = _clamp(math.degrees(math.atan2(-sh_vec[2], max(0.1, sh_vec[0]))), -48.0, 48.0)
        rel_chest_yaw = chest_world_yaw - pelvis_yaw * 0.55
        rel_side = torso_side_lean - pelvis_roll * 0.65
        rel_pitch = torso_pitch * 0.65

        for c_name, share in (("FKSpine1_M", 0.45), ("FKChest_M", 0.55)):
            _push(c_name, "rotateX", rel_chest_yaw * share)
            _push(c_name, "rotateY", rel_side * share)
            _push(c_name, "rotateZ", rel_pitch * share)

        # 构造当前胸廓正交基底供左右臂与头颈分解
        chest_r2l = sh_vec
        chest_up = _unit(spine_vec - chest_r2l * float(np.dot(spine_vec, chest_r2l)), (0.0, 1.0, 0.0))
        chest_fwd = _unit(np.cross(chest_r2l, chest_up), (0.0, 0.0, 1.0))

        # 3. 头部与颈部（乘上 Q 版大头阻尼系数 chibi_head_scale，彻底杜绝大礼帽怪异后仰！）
        ear_mid = 0.5 * (pts[MP_LEFT_EAR] + pts[MP_RIGHT_EAR])
        ear_vec = _unit(pts[MP_LEFT_EAR] - pts[MP_RIGHT_EAR], (1.0, 0.0, 0.0))
        head_fwd_v = _unit(pts[MP_NOSE] - ear_mid, (0.0, 0.0, 1.0))
        head_world_yaw = _clamp(math.degrees(math.atan2(head_fwd_v[0], max(0.1, head_fwd_v[2]))), -45.0, 45.0)
        head_world_pitch = _clamp(-math.degrees(math.asin(_clamp(head_fwd_v[1], -0.45, 0.45))) * chibi_head_scale, -12.0, 14.0)
        head_world_roll = _clamp(math.degrees(math.asin(_clamp(ear_vec[1], -0.45, 0.45))) * chibi_head_scale, -16.0, 16.0)

        rel_head_yaw = _clamp((head_world_yaw - chest_world_yaw) * chibi_head_scale, -35.0, 35.0)
        rel_head_pitch = _clamp(head_world_pitch - torso_pitch * 0.5, -15.0, 15.0)
        rel_head_roll = _clamp(head_world_roll - torso_side_lean * 0.4, -16.0, 16.0)

        for hc_name, share in (("FKNeck_M", 0.38), ("FKHead_M", 0.62)):
            _push(hc_name, "rotateX", rel_head_yaw * share)
            _push(hc_name, "rotateY", rel_head_roll * share)
            _push(hc_name, "rotateZ", rel_head_pitch * share)

        # 4. 左右上肢生理受限控制器解算 (使用真实 3D 掌心法线驱动前臂旋前，手腕零拧麻花！)
        arm_l = _solve_fk_arm_angles_for_adv_rig(
            pts[MP_LEFT_SHOULDER], pts[MP_LEFT_ELBOW], pts[MP_LEFT_WRIST],
            chest_r2l, chest_up, chest_fwd, palm_l[i], hdir_l[i], is_left=True,
        )
        arm_r = _solve_fk_arm_angles_for_adv_rig(
            pts[MP_RIGHT_SHOULDER], pts[MP_RIGHT_ELBOW], pts[MP_RIGHT_WRIST],
            chest_r2l, chest_up, chest_fwd, palm_r[i], hdir_r[i], is_left=False,
        )
        for side_tag, arm_data in (("L", arm_l), ("R", arm_r)):
            for part_ctrl, key in (
                (f"FKScapula_{side_tag}", "scapula"),
                (f"FKShoulder_{side_tag}", "shoulder"),
                (f"FKElbow_{side_tag}", "elbow"),
                (f"FKWrist_{side_tag}", "wrist"),
            ):
                rx, ry, rz = arm_data[key]
                _push(part_ctrl, "rotateX", rx)
                _push(part_ctrl, "rotateY", ry)
                _push(part_ctrl, "rotateZ", rz)

        # 5. 双腿启用 IKLeg_L/R 锁地，手臂启用 FKIKArm=0 (生理 FK 模式，自动驱动前臂分段扭转 ElbowPart1/2)
        _push("FKIKLeg_L", "FKIKBlend", 10.0)
        _push("FKIKLeg_R", "FKIKBlend", 10.0)
        _push("FKIKArm_L", "FKIKBlend", 0.0)
        _push("FKIKArm_R", "FKIKBlend", 0.0)

        # 6. 手指控制器 Fingers_L / Fingers_R 自然握姿与放松张合
        if left_hand_holding_prop:
            _push("Fingers_L", "cup", 3.5)
            _push("Fingers_L", "thumbCurl", 4.5)
            _push("Fingers_L", "indexCurl", 5.8)
            _push("Fingers_L", "middleCurl", 6.8)
            _push("Fingers_L", "ringCurl", 7.2)
            _push("Fingers_L", "pinkyCurl", 7.5)
        else:
            _push("Fingers_L", "cup", 1.5)
            _push("Fingers_L", "indexCurl", 2.0)
            _push("Fingers_L", "middleCurl", 2.5)
            _push("Fingers_L", "ringCurl", 3.0)
            _push("Fingers_L", "pinkyCurl", 3.2)

        _push("Fingers_R", "spread", 2.0)
        _push("Fingers_R", "cup", 1.2)
        _push("Fingers_R", "thumbCurl", 1.5)
        _push("Fingers_R", "indexCurl", 1.8)
        _push("Fingers_R", "middleCurl", 2.2)
        _push("Fingers_R", "ringCurl", 2.6)
        _push("Fingers_R", "pinkyCurl", 3.0)

    end_frame = start_frame + n_frames - 1
    objects_out = {}
    for ctrl_name, attrs in ctrl_series.items():
        attr_records = {}
        for attr, vals in attrs.items():
            # 若整段恒定为同一静态值（如 FKIKBlend），仅写首尾两帧保持曲线整洁
            is_const = (max(vals) - min(vals)) < 1e-5
            key_indices = [0, n_frames - 1] if is_const and n_frames > 2 else list(range(n_frames))
            keys = [
                {
                    "time": float(start_frame + idx),
                    "value": vals[idx],
                    "inTangentType": "auto",
                    "outTangentType": "auto",
                    "inAngle": 0.0,
                    "outAngle": 0.0,
                    "inWeight": 1.0,
                    "outWeight": 1.0,
                    "lock": True,
                }
                for idx in key_indices
            ]
            attr_records[attr] = {
                "staticValue": vals[0],
                "curve": {
                    "curve": "video3d_extracted",
                    "curveType": "animCurveTA" if attr.startswith("rotate") else "animCurveTL",
                    "preInfinity": "constant",
                    "postInfinity": "constant",
                    "weightedTangents": False,
                    "keyCount": len(keys),
                    "keys": keys,
                },
            }
        objects_out[ctrl_name] = attr_records

    return {
        "schemaVersion": "maya-codex-bridge-anim-snapshot/1.0",
        "bridgeVersion": "0.4.0",
        "timeInfo": {
            "currentTime": float(start_frame),
            "timeUnit": "film" if abs(fps - 24.0) < 1e-3 else f"{int(round(fps))}fps",
            "fps": float(fps),
            "playbackMin": float(start_frame),
            "playbackMax": float(end_frame),
            "animationStart": float(start_frame),
            "animationEnd": float(end_frame),
            "playbackSpeed": 1.0,
        },
        "videoExtractionMeta": {
            "sourceVideo": tracks["sourceVideo"],
            "sourceFps": tracks["sourceFps"],
            "targetFps": fps,
            "mirrored": tracks["mirrored"],
            "frameCount": n_frames,
            "poseDetectionFrames": tracks["poseDetectionFrames"],
            "handTrackFramesLeft": tracks["handTrackFramesLeft"],
            "handTrackFramesRight": tracks["handTrackFramesRight"],
        },
        "objects": objects_out,
    }


def main():
    parser = argparse.ArgumentParser(description="从单目实拍视频提取 3D 身体+手掌法线并生成 Maya AdvancedSkeleton 控制器快照。")
    parser.add_argument("--video", type=Path, required=True, help="输入实拍参考视频 (.mp4 / .mov)。")
    parser.add_argument("--output-name", required=True, help="输出快照文件名（自动写入 snapshots/<name>.anim.json）。")
    parser.add_argument("--model-dir", type=Path, default=DEFAULT_MODEL_DIR, help="MediaPipe .task 3D 模型所在目录。")
    parser.add_argument("--snapshot-dir", type=Path, default=DEFAULT_EXPORT_SNAPSHOT_DIR, help="Maya Bridge 快照输出目录。")
    parser.add_argument("--mirror", action="store_true", help="对真人动作执行左右三维镜像（如右手实拍镜像为角色左手）。")
    parser.add_argument("--fps", type=float, default=24.0, help="目标 Maya 帧率，默认 24。")
    parser.add_argument("--start-frame", type=int, default=1, help="起始帧号，默认 1。")
    parser.add_argument("--smooth-window", type=int, default=7, help="零相位 Savitzky-Golay 平滑窗口帧数，默认 7。")
    parser.add_argument("--chibi-head-scale", type=float, default=0.60, help="三头身 Q 版大头俯仰/侧倾阻尼系数，默认 0.60。")
    parser.add_argument("--namespace", default="", help="目标控制器命名空间前缀，无前缀母文件留空。")
    parser.add_argument("--no-left-prop", action="store_true", help="左手未持道具时传入，使左手指保持自然半松弛。")
    parser.add_argument("--overwrite", action="store_true", help="允许覆盖同名输出快照。")
    args = parser.parse_args()

    out_name = args.output_name
    if not out_name.endswith(".anim.json"):
        out_name = f"{out_name}.anim.json"
    args.snapshot_dir.mkdir(parents=True, exist_ok=True)
    out_path = (args.snapshot_dir / Path(out_name).name).resolve()
    if out_path.exists() and not args.overwrite:
        raise SystemExit(f"输出快照已存在，拒绝覆盖（如需覆盖请加 --overwrite）：{out_path}")

    tracks = extract_3d_tracks_from_video(
        video_path=args.video.expanduser().resolve(),
        model_dir=args.model_dir.expanduser().resolve(),
        mirror=args.mirror,
        target_fps=args.fps,
        smooth_window=args.smooth_window,
    )
    bundle = build_adv_controller_snapshot(
        tracks=tracks,
        start_frame=args.start_frame,
        chibi_head_scale=args.chibi_head_scale,
        controller_prefix=args.namespace,
        left_hand_holding_prop=not args.no_left_prop,
    )
    out_path.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 同时保存一份轻量级三维关键点与掌心法线轨迹 JSON 供节拍分析与迪士尼分层精修使用
    tracks_json_path = out_path.with_suffix(".tracks3d.json")
    serializable_tracks = {
        "meta": bundle["videoExtractionMeta"],
        "leftWrist3D": tracks["body"][:, MP_LEFT_WRIST].round(5).tolist(),
        "leftElbow3D": tracks["body"][:, MP_LEFT_ELBOW].round(5).tolist(),
        "leftShoulder3D": tracks["body"][:, MP_LEFT_SHOULDER].round(5).tolist(),
        "leftPalmNormal3D": tracks["palmNormalL"].round(5).tolist(),
        "rightPalmNormal3D": tracks["palmNormalR"].round(5).tolist(),
    }
    tracks_json_path.write_text(json.dumps(serializable_tracks, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(json.dumps({
        "ok": True,
        "snapshot": str(out_path),
        "tracks3d": str(tracks_json_path),
        "meta": bundle["videoExtractionMeta"],
        "controllerCount": len(bundle["objects"]),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
