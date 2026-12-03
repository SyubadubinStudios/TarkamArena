"""Lifelike, personality-driven fighting-game animation synthesizer for Tarkam Arena.

Authors all 15 clips at 30 FPS (Idle, Walk, Crouch, Jump, Jab, Heavy, Kick, Uppercut,
Special, Grab, Hit, Block, KO, Dizzy, Victory) with:
  - 6 fighting styles: martial, brawler, agile, brute, beast, mystic
  - Grounded 2-bone leg IK (feet stay planted on Z=0 during weight shifts, crouches, lunges)
  - Twist-free parallel-transport 2-bone arm IK (rigid, un-deformed hands & held weapons)
  - Clavicle protraction/elevation, spine counter-rotation, head target stabilization
  - Secondary motion on tails (bekantan, komodo, harimau) and wings (baphomet, cenderawasih)
  - Prop-aware guard clearance so held weapons/items stay clear of the body and swing cleanly
"""
import math
import bpy
from mathutils import Euler, Matrix, Quaternion, Vector

FPS = 30
TAU = math.tau


def clamp(v, lo=0.0, hi=1.0):
    return max(lo, min(hi, v))


def smooth(t):
    t = clamp(t)
    return t * t * (3.0 - 2.0 * t)


def ease_out_cubic(t):
    t = clamp(t)
    return 1.0 - (1.0 - t) ** 3


def ease_in_cubic(t):
    t = clamp(t)
    return t * t * t


def ease_out_back(t, s=1.15):
    t = clamp(t) - 1.0
    return 1.0 + t * t * ((s + 1.0) * t + s)


def envelope(f, f_start, f_peak, f_hold, f_end, sharp_in=True):
    """Smooth attack envelope: 0 -> 1 (f_start..f_peak) -> 1 (..f_hold) -> 0 (..f_end)."""
    if f <= f_start or f >= f_end:
        return 0.0
    if f < f_peak:
        u = (f - f_start) / max(1e-5, f_peak - f_start)
        return ease_out_cubic(u) if sharp_in else smooth(u)
    if f <= f_hold:
        return 1.0
    u = (f - f_hold) / max(1e-5, f_end - f_hold)
    return 1.0 - smooth(u)


def euler_m(rx=0.0, ry=0.0, rz=0.0):
    """Armature-space rotation matrix (degrees, XYZ).
    +X = lean forward (for up-pointing bones) / swing back (for down-pointing bones)
    +Y = tilt left (+X)
    +Z = drive Right (-X) forward (-Y) and Left (+X) backward (+Y)
    """
    return Euler((math.radians(rx), math.radians(ry), math.radians(rz)), "XYZ").to_matrix()


def solve_2bone_ik(root_p, target_p, pole_p, len_a, len_b):
    """Analytical 2-bone IK returning (mid_joint, clamped_end)."""
    delta = target_p - root_p
    d = delta.length
    max_d = (len_a + len_b) * 0.985
    min_d = abs(len_a - len_b) + 0.002
    if d < 1e-6:
        dir_v = Vector((0.0, -1.0, 0.0))
        d = min_d
    else:
        dir_v = delta / d
        d = clamp(d, min_d, max_d)
    end_p = root_p + dir_v * d
    along = (len_a * len_a - len_b * len_b + d * d) / (2.0 * d)
    along = clamp(along, -len_a * 0.999, len_a * 0.999)
    perp_len = math.sqrt(max(0.0, len_a * len_a - along * along))

    bend = pole_p - root_p
    bend = bend - dir_v * bend.dot(dir_v)
    if bend.length < 1e-5:
        # Fallback orthogonal vector
        ref = Vector((0.0, 0.0, -1.0)) if abs(dir_v.z) < 0.9 else Vector((1.0, 0.0, 0.0))
        bend = dir_v.cross(ref)
    bend.normalize()
    mid_p = root_p + dir_v * along + bend * perp_len
    return mid_p, end_p


def parallel_transport_dir(rest_vec, parent_delta, target_vec):
    """Minimal-twist cumulative armature-space rotation aligning rest_vec to target_vec."""
    cur = parent_delta @ rest_vec
    if cur.length < 1e-7 or target_vec.length < 1e-7:
        return parent_delta.copy()
    q = cur.normalized().rotation_difference(target_vec.normalized())
    return q.to_matrix() @ parent_delta


def basis_quat(rest_mat, parent_delta, bone_delta, prev_q=None):
    """Exact pose-bone basis quaternion so posed_mat == bone_delta @ rest_mat."""
    local_arm = parent_delta.inverted() @ bone_delta
    basis = rest_mat.inverted() @ local_arm @ rest_mat
    q = basis.to_quaternion()
    if prev_q is not None and q.dot(prev_q) < 0.0:
        q = -q
    return q


class CharacterRigMetrics:
    """Precomputed rest-pose dimensions & bone rest matrices for fast, exact animation evaluation."""

    def __init__(self, rig, rig_entry):
        self.rig = rig
        self.entry = rig_entry
        self.meta = rig_entry["meta"]
        self.h = rig_entry["height"]
        self.style = self.meta.get("style", "brawler")
        self.robe = bool(self.meta.get("robe", False))
        self.floating = bool(self.meta.get("floating", False))
        self.hopped = bool(self.meta.get("hopped", False))
        self.has_tail = "tail_1" in rig.data.bones
        self.has_wings = "wing.L" in rig.data.bones
        self.prop_L = self.meta.get("prop_L")
        self.prop_R = self.meta.get("prop_R")

        self.bones = rig.data.bones
        self.rest_m = {b.name: b.matrix_local.to_3x3().copy() for b in self.bones}
        self.rest_h = {b.name: b.head_local.copy() for b in self.bones}
        self.rest_t = {b.name: b.tail_local.copy() for b in self.bones}
        self.rest_v = {b.name: (b.tail_local - b.head_local).copy() for b in self.bones}
        self.rest_len = {b.name: max(1e-4, (b.tail_local - b.head_local).length) for b in self.bones}

        # Anatomical widths & lengths for clearance-safe poses
        self.sh_half_w = 0.5 * abs(self.rest_h["upper_arm.L"].x - self.rest_h["upper_arm.R"].x)
        self.arm_len = {
            s: self.rest_len[f"upper_arm.{s}"] + self.rest_len[f"forearm.{s}"]
            for s in ("L", "R")
        }
        self.leg_len = {
            s: self.rest_len[f"thigh.{s}"] + self.rest_len[f"shin.{s}"]
            for s in ("L", "R")
        }
        self.hip_z = self.rest_h["hips"].z
        self.sh_z = 0.5 * (self.rest_h["upper_arm.L"].z + self.rest_h["upper_arm.R"].z)
        # Estimate torso front clearance from shoulder width (wider brutes have deeper chests!)
        self.chest_front_y = self.rest_h["chest"].y - max(0.08 * self.h, self.sh_half_w * 0.72)

        # Style-specific stance geometry
        self.guard_cfg = self._compute_guard_config()

    def _compute_guard_config(self):
        h = self.h
        s = self.style
        # Base fighting stance: orthodox (L side slightly forward, R hand cocked slightly further back)
        # Note: +X is Left, -X is Right, -Y is Forward, +Z is Up.
        # In side view (camera looks from +X or -X), fighter faces -Y, so forward reach (-Y) reads heroically!
        if s == "martial":
            # Pencak Silat: low grounded stance, lead L hand extended forward & high, rear R near solar plexus
            cfg = dict(
                hip_drop=-0.048 * h, stance_yaw=-24.0, chest_pitch=7.0, chest_yaw=-10.0,
                foot_L=(0.085 * h, -0.105 * h), foot_R=(-0.090 * h, 0.105 * h),
                hand_L_off=(0.025, 0.76, -0.02), hand_R_off=(-0.045, 0.54, -0.07),
                elbow_out=0.22, elbow_down=-0.26, bounce_amp=0.014 * h,
            )
        elif s == "brute":
            # Heavy hulking grappler: wide intimidating stance, hands held wide & clear of thick chest!
            cfg = dict(
                hip_drop=-0.042 * h, stance_yaw=-16.0, chest_pitch=10.0, chest_yaw=-8.0,
                foot_L=(0.115 * h, -0.075 * h), foot_R=(-0.115 * h, 0.085 * h),
                hand_L_off=(0.11, 0.66, -0.08), hand_R_off=(-0.11, 0.56, -0.10),
                elbow_out=0.34, elbow_down=-0.22, bounce_amp=0.012 * h,
            )
        elif s == "beast":
            # Low predatory crouch, clawed arms splayed forward ready to pounce
            cfg = dict(
                hip_drop=-0.065 * h, stance_yaw=-18.0, chest_pitch=16.0, chest_yaw=-6.0,
                foot_L=(0.105 * h, -0.095 * h), foot_R=(-0.105 * h, 0.095 * h),
                hand_L_off=(0.08, 0.74, -0.11), hand_R_off=(-0.08, 0.62, -0.13),
                elbow_out=0.30, elbow_down=-0.20, bounce_amp=0.016 * h,
            )
        elif s == "agile":
            # Bouncy, energetic street-striker stance
            cfg = dict(
                hip_drop=-0.032 * h, stance_yaw=-22.0, chest_pitch=5.0, chest_yaw=-10.0,
                foot_L=(0.075 * h, -0.095 * h), foot_R=(-0.080 * h, 0.095 * h),
                hand_L_off=(0.035, 0.68, 0.01), hand_R_off=(-0.045, 0.54, -0.02),
                elbow_out=0.22, elbow_down=-0.28, bounce_amp=0.018 * h,
            )
        elif s == "mystic":
            # Poised, eerie/scholarly stance (hovering for ghosts, regal for queens/shamans)
            cfg = dict(
                hip_drop=(0.055 * h if self.floating else -0.022 * h),
                stance_yaw=-16.0, chest_pitch=(4.0 if not self.floating else -3.0), chest_yaw=-8.0,
                foot_L=(0.065 * h, -0.065 * h), foot_R=(-0.065 * h, 0.070 * h),
                hand_L_off=(0.06, 0.68, -0.04), hand_R_off=(-0.06, 0.58, -0.06),
                elbow_out=0.24, elbow_down=-0.26, bounce_amp=(0.026 * h if self.floating else 0.011 * h),
            )
        else:  # brawler
            # Classic street boxing/brawler guard: chin tucked, lead fist up, rear fist by jaw
            cfg = dict(
                hip_drop=-0.038 * h, stance_yaw=-24.0, chest_pitch=8.0, chest_yaw=-12.0,
                foot_L=(0.080 * h, -0.095 * h), foot_R=(-0.085 * h, 0.095 * h),
                hand_L_off=(0.030, 0.70, 0.00), hand_R_off=(-0.040, 0.54, -0.02),
                elbow_out=0.24, elbow_down=-0.26, bounce_amp=0.015 * h,
            )

        # Robe / Pocong adjustments so skirts & shrouds never over-stretch between legs
        if self.robe:
            cfg["foot_L"] = (cfg["foot_L"][0] * 0.72, cfg["foot_L"][1] * 0.60)
            cfg["foot_R"] = (cfg["foot_R"][0] * 0.72, cfg["foot_R"][1] * 0.60)
            if not self.floating:
                cfg["hip_drop"] = max(cfg["hip_drop"], -0.025 * h)
        if self.hopped:
            cfg["foot_L"] = (0.045 * h, -0.02 * h)
            cfg["foot_R"] = (-0.045 * h, 0.02 * h)

        # Prop clearance adjustments so held weapons/items stay cleanly outside torso!
        # hand_*_off = (x_extra_outward_frac_of_h, forward_reach_frac_of_arm, z_rel_to_shoulder_frac_of_h)
        if self.prop_L == "briefcase":
            # Keep briefcase low & outward on left side so it never clips into belly!
            cfg["hand_L_off"] = (0.14, 0.42, -0.18)
        elif self.prop_L == "bow":
            # Hold bow forward & outward in classic archer-warrior stance!
            cfg["hand_L_off"] = (0.10, 0.78, -0.04)
        elif self.prop_L == "guitar":
            # Hold guitar diagonally clear in front-left!
            cfg["hand_L_off"] = (0.09, 0.65, -0.08)
        elif self.prop_L == "sign":
            # Keep protest placard clear on left side
            cfg["hand_L_off"] = (0.11, 0.50, -0.12)
        elif self.prop_L == "keris":
            cfg["hand_L_off"] = (0.09, 0.64, -0.10)
        elif self.prop_L == "belt":
            cfg["hand_L_off"] = (0.08, 0.60, -0.08)

        if self.prop_R == "megaphone":
            # Hold megaphone proudly forward & slightly outward so it never blocks face!
            cfg["hand_R_off"] = (-0.12, 0.72, -0.04)
        elif self.prop_R == "selfie":
            # Hold selfie stick raised & angled proudly outward!
            cfg["hand_R_off"] = (-0.12, 0.56, 0.06)
        elif self.prop_R in ("ruler", "ladle", "golok", "doll"):
            # Hold signature right-hand prop forward & slightly outward so silhouette pops cleanly!
            cfg["hand_R_off"] = (-0.09, 0.66, -0.02)
        elif self.prop_R == "hose":
            # Aim water hose nozzle forward!
            cfg["hand_R_off"] = (-0.08, 0.68, -0.10)
        elif self.prop_R == "sandal":
            # Brandish flip-flop menacingly forward!
            cfg["hand_R_off"] = (-0.08, 0.68, 0.02)
        elif self.prop_R in ("phone", "mic"):
            cfg["hand_R_off"] = (-0.06, 0.64, 0.02)

        # Keep fighters whose rest arms start bent high (reog-ponorogo, horeg-dancer) in naturally higher guard
        # so elbows stay smoothly contoured!
        if self.rest_h["hand.R"].z > self.rest_h["upper_arm.R"].z - 0.03 * h and self.prop_R != "megaphone":
            cfg["hand_R_off"] = (cfg["hand_R_off"][0], cfg["hand_R_off"][1], max(cfg["hand_R_off"][2], 0.04))
        if self.rest_h["hand.L"].z > self.rest_h["upper_arm.L"].z - 0.03 * h:
            cfg["hand_L_off"] = (cfg["hand_L_off"][0], cfg["hand_L_off"][1], max(cfg["hand_L_off"][2], 0.04))

        return cfg


def default_frame_state(m):
    """Baseline guard state dictionary that clips modulate cleanly."""
    g = m.guard_cfg
    h = m.h
    return {
        "root_rot": (0.0, 0.0, 0.0),
        "hip_off": Vector((0.0, 0.0, g["hip_drop"])),
        "hips_rot": (0.0, 0.0, g["stance_yaw"]),
        "spine_rot": (g["chest_pitch"] * 0.45, 0.0, g["chest_yaw"] * 0.45),
        "chest_rot": (g["chest_pitch"] * 0.55, 0.0, g["chest_yaw"] * 0.55),
        # Desired world-space head orientation (automatically counter-rotates against spine/chest!)
        "head_world_rot": (4.0, 0.0, 0.0),
        "clav_L": (0.0, 0.0, 0.0),
        "clav_R": (0.0, 0.0, 0.0),
        # Arm targets expressed in chest-local offsets relative to shoulder socket (in meters),
        # or world-space when arm_*_world=True
        "arm_L": _guard_arm_target(m, "L"),
        "arm_R": _guard_arm_target(m, "R"),
        "pole_L": Vector((g["elbow_out"] * h, 0.08 * h, g["elbow_down"] * h)),
        "pole_R": Vector((-g["elbow_out"] * h, 0.08 * h, g["elbow_down"] * h)),
        "hand_L_rot": (0.0, 0.0, 0.0),
        "hand_R_rot": (0.0, 0.0, 0.0),
        # Foot IK targets in world space (x, y, z) — z=None uses rest ankle z (planted!)
        "foot_L": Vector((g["foot_L"][0], g["foot_L"][1], m.rest_h["foot.L"].z)),
        "foot_R": Vector((g["foot_R"][0], g["foot_R"][1], m.rest_h["foot.R"].z)),
        "foot_L_pitch": 0.0,
        "foot_R_pitch": 0.0,
        "foot_L_yaw": 12.0,
        "foot_R_yaw": -18.0,
        "leg_fk_L": None,  # Optional (thigh_rot, shin_rot, foot_rot) override for kicks/jumps/KO
        "leg_fk_R": None,
        "tail_1": (0.0, 0.0, 0.0),
        "tail_2": (0.0, 0.0, 0.0),
        "wing_L": (0.0, 0.0, 0.0),
        "wing_R": (0.0, 0.0, 0.0),
    }


def _guard_arm_target(m, side):
    g = m.guard_cfg
    h = m.h
    arm_l = m.arm_len[side]
    x_off, fwd_frac, z_off = g[f"hand_{side}_off"]
    # Relative to shoulder socket in chest space:
    # +X is left, -X is right, -Y is forward!
    return Vector((x_off * h, -arm_l * fwd_frac, z_off * h))


def sample_clip_frame(clip, frame, total, m):
    """Return full-body pose targets for (clip, frame) tailored to fighter's style & proportions."""
    st = default_frame_state(m)
    h = m.h
    g = m.guard_cfg
    armL = m.arm_len["L"]
    armR = m.arm_len["R"]
    s = m.style
    u = frame / max(1, total)  # 0..1 normalized clip phase

    # -------------------------------------------------------------- IDLE (48 frames, loop)
    if clip == "Idle":
        ph = u * TAU
        s1 = math.sin(ph)
        s2 = math.sin(ph - 0.55)      # overlapping lag for chest/shoulders
        s3 = math.sin(ph - 1.10)      # overlapping lag for arms
        sway = math.sin(ph * 0.5) if False else math.cos(ph)
        amp = g["bounce_amp"]

        if m.hopped:
            # Pocong gentle rhythmic hop-bounce!
            hop = abs(math.sin(ph))
            st["hip_off"].z += hop * 0.045 * h
            st["foot_L"].z += hop * 0.035 * h
            st["foot_R"].z += hop * 0.035 * h
            st["chest_rot"] = (g["chest_pitch"] + hop * 5.0, 0.0, g["chest_yaw"])
        elif m.floating:
            # Ethereal ghost/bird hover: smooth vertical bob + eerie sway + trailing feet
            st["hip_off"].z += s1 * amp
            st["hip_off"].y += sway * 0.015 * h
            st["foot_L"].z += 0.045 * h + s2 * 0.02 * h
            st["foot_R"].z += 0.035 * h + s3 * 0.02 * h
            st["foot_L_pitch"] = -22.0 + s2 * 6.0
            st["foot_R_pitch"] = -26.0 + s3 * 6.0
            st["spine_rot"] = (g["chest_pitch"] * 0.4 + s2 * 3.0, sway * 3.0, g["chest_yaw"] * 0.4)
            st["chest_rot"] = (g["chest_pitch"] * 0.6 + s2 * 4.0, sway * 4.0, g["chest_yaw"] * 0.6)
        else:
            # Grounded martial breathing & rhythmic weight shift
            # Double-beat fighter bounce for agile/brawler, slow heavy heave for brute/beast
            beat = math.sin(ph * 2.0) if s in ("agile", "brawler") else s1
            st["hip_off"].z += beat * amp
            st["hip_off"].y += math.sin(ph) * 0.018 * h
            st["hips_rot"] = (0.0, sway * 2.0, g["stance_yaw"] + math.sin(ph) * 4.0)
            st["spine_rot"] = (g["chest_pitch"] * 0.45 + s2 * 3.5, -sway * 1.5, g["chest_yaw"] * 0.45)
            st["chest_rot"] = (g["chest_pitch"] * 0.55 + s2 * 4.5, -sway * 2.0, g["chest_yaw"] * 0.55 - math.sin(ph) * 3.0)

        st["clav_L"] = (0.0, s2 * 4.0, -s2 * 3.0)
        st["clav_R"] = (0.0, -s2 * 4.0, s2 * 3.0)
        st["arm_L"] += Vector((0.0, s3 * 0.018 * h, s3 * 0.016 * h))
        st["arm_R"] += Vector((0.0, -s3 * 0.018 * h, s3 * 0.016 * h))
        st["head_world_rot"] = (4.0 - s2 * 3.0, sway * 2.5, 0.0)
        st["tail_1"] = (6.0 * s1, 0.0, 18.0 * math.sin(ph))
        st["tail_2"] = (8.0 * s2, 0.0, 26.0 * math.sin(ph - 0.8))
        st["wing_L"] = (4.0 * s2, -10.0 * s2, 12.0 * s1)
        st["wing_R"] = (4.0 * s2, 10.0 * s2, -12.0 * s1)
        return st

    # -------------------------------------------------------------- WALK (24 frames, loop)
    if clip == "Walk":
        ph = u * TAU
        if m.floating:
            # Graceful gliding forward lean!
            s1 = math.sin(ph)
            st["hip_off"].z += 0.06 * h + s1 * 0.025 * h
            st["hips_rot"] = (14.0, 0.0, -10.0)
            st["spine_rot"] = (6.0, 0.0, 0.0)
            st["chest_rot"] = (6.0 + s1 * 3.0, 0.0, 0.0)
            st["foot_L"] = Vector((0.055 * h, 0.14 * h, m.rest_h["foot.L"].z + 0.08 * h))
            st["foot_R"] = Vector((-0.055 * h, 0.19 * h, m.rest_h["foot.R"].z + 0.05 * h))
            st["foot_L_pitch"] = -38.0
            st["foot_R_pitch"] = -42.0
            st["arm_L"] += Vector((0.0, -0.04 * h, s1 * 0.02 * h))
            st["arm_R"] += Vector((0.0, -0.04 * h, -s1 * 0.02 * h))
            st["wing_L"] = (8.0, -14.0 * s1, 18.0 * s1)
            st["wing_R"] = (8.0, 14.0 * s1, -18.0 * s1)
            return st

        if m.hopped:
            # Iconic Pocong forward hops!
            hop = max(0.0, math.sin(ph))
            crouch_dip = max(0.0, -math.sin(ph))
            st["hip_off"].z += hop * 0.14 * h - crouch_dip * 0.045 * h
            st["hips_rot"] = (8.0 + hop * 10.0 - crouch_dip * 4.0, 0.0, 0.0)
            st["foot_L"].z += hop * 0.12 * h
            st["foot_R"].z += hop * 0.12 * h
            st["foot_L"].y = -0.02 * h + hop * 0.05 * h
            st["foot_R"].y = 0.02 * h + hop * 0.05 * h
            st["foot_L_pitch"] = -hop * 28.0
            st["foot_R_pitch"] = -hop * 28.0
            st["arm_L"] += Vector((0.0, -0.03 * h, hop * 0.05 * h))
            st["arm_R"] += Vector((0.0, -0.03 * h, hop * 0.05 * h))
            return st

        stride = (0.14 if m.robe else (0.20 if s in ("agile", "beast", "martial") else 0.17)) * h
        lift_h = (0.055 if m.robe else 0.085) * h
        # Left foot swings forward when sin(ph) > 0; Right foot swings forward when sin(ph) < 0
        sL = math.sin(ph)
        cL = math.cos(ph)
        sR = -sL
        cR = -cL
        l_lift = max(0.0, cL) * lift_h
        r_lift = max(0.0, cR) * lift_h
        st["foot_L"] = Vector((g["foot_L"][0], -sL * stride, m.rest_h["foot.L"].z + l_lift))
        st["foot_R"] = Vector((g["foot_R"][0], -sR * stride, m.rest_h["foot.R"].z + r_lift))
        st["foot_L_pitch"] = cL * 18.0 if cL > 0 else sL * 10.0
        st["foot_R_pitch"] = cR * 18.0 if cR > 0 else sR * 10.0

        # Vertical bob peaks at mid-stance (twice per stride)
        bob = abs(sL) * 0.022 * h
        st["hip_off"] = Vector((sL * 0.018 * h, -0.015 * h, g["hip_drop"] + bob))
        st["hips_rot"] = (5.0, -sL * 4.0, g["stance_yaw"] * 0.6 - sL * 14.0)
        st["spine_rot"] = (g["chest_pitch"] * 0.5 + 3.0, sL * 2.0, sL * 8.0)
        st["chest_rot"] = (g["chest_pitch"] * 0.5 + 2.0, sL * 2.5, g["chest_yaw"] * 0.6 + sL * 10.0)
        st["head_world_rot"] = (4.0, 0.0, 0.0)
        # Guard fists pump subtly opposite legs
        st["arm_L"] += Vector((0.0, sL * 0.045 * h, bob * 0.6))
        st["arm_R"] += Vector((0.0, -sL * 0.045 * h, bob * 0.6))
        st["tail_1"] = (8.0, 0.0, 22.0 * sL)
        st["tail_2"] = (10.0, 0.0, 32.0 * math.sin(ph - 0.7))
        st["wing_L"] = (6.0, -8.0 * abs(sL), 14.0 * sL)
        st["wing_R"] = (6.0, 8.0 * abs(sL), -14.0 * sL)
        return st

    # -------------------------------------------------------------- CROUCH (36 frames, loop - NEW!)
    if clip == "Crouch":
        ph = u * TAU
        b = math.sin(ph)
        # Deep grounded martial crouch — real bent knees, low center of gravity, tight guard!
        drop = -(0.145 if not m.robe else 0.11) * h
        st["hip_off"] = Vector((0.0, 0.025 * h, drop + b * 0.010 * h))
        st["hips_rot"] = (14.0, 0.0, g["stance_yaw"] * 1.1)
        st["spine_rot"] = (14.0 + b * 2.0, 0.0, -6.0)
        st["chest_rot"] = (12.0 + b * 2.5, 0.0, -8.0)
        st["head_world_rot"] = (-6.0 - b * 2.0, 0.0, 0.0)
        st["foot_L"] = Vector((g["foot_L"][0] * 1.20, g["foot_L"][1] * 1.35, m.rest_h["foot.L"].z))
        st["foot_R"] = Vector((g["foot_R"][0] * 1.20, g["foot_R"][1] * 1.35, m.rest_h["foot.R"].z))
        st["clav_L"] = (4.0, 4.0, -6.0)
        st["clav_R"] = (4.0, -4.0, 6.0)
        st["arm_L"] = _guard_arm_target(m, "L") + Vector((0.0, -0.04 * h, 0.03 * h + b * 0.01 * h))
        st["arm_R"] = _guard_arm_target(m, "R") + Vector((0.0, -0.03 * h, 0.04 * h + b * 0.01 * h))
        st["tail_1"] = (-12.0, 0.0, 14.0 * b)
        st["tail_2"] = (-10.0, 0.0, 20.0 * math.sin(ph - 0.7))
        st["wing_L"] = (12.0, 8.0, -14.0)
        st["wing_R"] = (12.0, -8.0, 14.0)
        return st

    # -------------------------------------------------------------- JUMP (24 frames)
    if clip == "Jump":
        # Explosive launch tuck (0..5) -> athletic mid-air martial tuck (5..16) -> landing prep (16..24)
        tuck = envelope(frame, 0, 5, 16, 24, sharp_in=True)
        drift = math.sin(u * math.pi)
        st["hip_off"] = Vector((0.0, 0.0, 0.04 * h * drift))
        st["hips_rot"] = (-8.0 * tuck, 0.0, -14.0 * tuck)
        st["spine_rot"] = (10.0 * tuck, 0.0, -6.0 * tuck)
        st["chest_rot"] = (10.0 * tuck, 0.0, -8.0 * tuck)
        st["head_world_rot"] = (10.0 * tuck, 0.0, 0.0)
        # Dynamic asymmetric martial knee tuck (front L knee tucked high, rear R knee trailing!)
        leg_scale = 0.55 if m.robe else 1.0
        st["leg_fk_L"] = ((-68.0 * tuck * leg_scale, 4.0, 6.0), (102.0 * tuck * leg_scale, 0.0, 0.0), (-25.0 * tuck, 0.0, 0.0))
        st["leg_fk_R"] = ((-32.0 * tuck * leg_scale, -4.0, -6.0), (84.0 * tuck * leg_scale, 0.0, 0.0), (-30.0 * tuck, 0.0, 0.0))
        # Arms rise into dynamic air-balance!
        st["arm_L"] = Vector((0.12 * h * tuck + g["hand_L_off"][0] * h, -armL * 0.62, 0.08 * h * tuck))
        st["arm_R"] = Vector((-0.14 * h * tuck + g["hand_R_off"][0] * h, -armR * 0.48, 0.10 * h * tuck))
        st["clav_L"] = (0.0, 10.0 * tuck, 0.0)
        st["clav_R"] = (0.0, -10.0 * tuck, 0.0)
        st["tail_1"] = (-22.0 * tuck, 0.0, 0.0)
        st["tail_2"] = (-18.0 * tuck, 0.0, 0.0)
        st["wing_L"] = (-10.0 * tuck, -28.0 * tuck, -25.0 * tuck)
        st["wing_R"] = (-10.0 * tuck, 28.0 * tuck, 25.0 * tuck)
        return st

    # -------------------------------------------------------------- JAB (12 frames)
    if clip == "Jab":
        # Snappy, explosive Right straight punch / weapon thrust!
        # Frame 0..2 quick coil, Frame 2..4 lightning snap (peak at 4!), Frame 4..5 impact hold, Frame 5..12 crisp retract
        coil = envelope(frame, 0, 1.5, 1.5, 3.0, sharp_in=False)
        hit = envelope(frame, 1.5, 3.8, 5.2, 11.5, sharp_in=True)
        # Forward lunge into strike
        st["hip_off"] = Vector((0.0, -0.075 * h * hit + 0.02 * h * coil, g["hip_drop"] - 0.025 * h * hit))
        # Positive Z rotation drives RIGHT (-X) shoulder FORWARD (-Y)!
        st["hips_rot"] = (4.0 * hit, 0.0, g["stance_yaw"] - 10.0 * coil + 34.0 * hit)
        st["spine_rot"] = (g["chest_pitch"] * 0.5 + 6.0 * hit, 0.0, -6.0 * coil + 20.0 * hit)
        st["chest_rot"] = (g["chest_pitch"] * 0.5 + 8.0 * hit, 0.0, -8.0 * coil + 26.0 * hit)
        st["head_world_rot"] = (6.0 * hit, -5.0 * hit, 0.0)
        # Right clavicle protracts forward & up; Left clavicle pulls back!
        st["clav_R"] = (0.0, -6.0 * hit, 18.0 * hit)
        st["clav_L"] = (0.0, 4.0 * hit, 10.0 * hit)
        # Right arm rockets straight forward at target height; Left arm snaps back tight to cheek guard!
        x_r = -0.025 * h if not m.prop_R else -0.055 * h
        punch_target = Vector((x_r, -armR * 0.96, 0.02 * h))
        coil_target = _guard_arm_target(m, "R") + Vector((-0.03 * h, 0.06 * h, -0.03 * h))
        base_r = _guard_arm_target(m, "R").lerp(coil_target, coil)
        st["arm_R"] = base_r.lerp(punch_target, hit)
        st["pole_R"] = Vector((-0.24 * h, 0.06 * h, -0.14 * h * (1.0 - 0.5 * hit)))
        # Off-hand recoils cleanly back to cheek/chest (never crossing chest into collision!)
        st["arm_L"] = _guard_arm_target(m, "L") + Vector((0.04 * h * hit, 0.09 * h * hit, 0.02 * h * hit))
        if m.prop_R in ("ruler", "golok", "ladle", "sandal"):
            # Snap weapon tip forward on impact!
            st["hand_R_rot"] = (32.0 * hit, 0.0, 0.0)
        st["tail_1"] = (6.0 * hit, 0.0, -24.0 * hit)
        st["tail_2"] = (8.0 * hit, 0.0, -34.0 * hit)
        st["wing_L"] = (0.0, -10.0 * hit, 18.0 * hit)
        st["wing_R"] = (0.0, 10.0 * hit, -10.0 * hit)
        return st

    # -------------------------------------------------------------- HEAVY (22 frames)
    if clip == "Heavy":
        # Massive powerhouse left haymaker / overhead weapon smash / beast cleave!
        # Frame 0..6 deep coiled wind-up -> Frame 6..10 explosive whip -> Frame 10..13 follow-through -> Frame 13..22 recovery
        wind = envelope(frame, 0, 5.5, 6.0, 9.0, sharp_in=False)
        swing = envelope(frame, 6.0, 9.8, 12.5, 21.5, sharp_in=True)

        # Weight shifts back on windup, then explodes forward onto lead foot!
        st["hip_off"] = Vector((0.0, 0.060 * h * wind - 0.105 * h * swing, g["hip_drop"] - 0.035 * h * wind - 0.042 * h * swing))
        # Step lead foot forward slightly on heavy lunge
        if not m.robe and not m.hopped:
            st["foot_L"] = Vector((g["foot_L"][0] + 0.02 * h * swing, g["foot_L"][1] - 0.09 * h * swing, m.rest_h["foot.L"].z))
        # Wind-up opens LEFT shoulder BACK (+Z), impact drives LEFT shoulder FORWARD (-Z) without spinning back to camera!
        # Keep cumulative yaw around -52 deg total (facing heroically forward/3-quarter toward opponent!)
        st["hips_rot"] = (-6.0 * wind + 8.0 * swing, 0.0, g["stance_yaw"] + 26.0 * wind - 8.0 * swing)
        st["spine_rot"] = (-5.0 * wind + 9.0 * swing, -4.0 * swing, 16.0 * wind - 12.0 * swing)
        st["chest_rot"] = (-6.0 * wind + 10.0 * swing, -5.0 * swing, 20.0 * wind - 14.0 * swing)
        st["head_world_rot"] = (8.0 * swing - 6.0 * wind, 4.0 * swing, 0.0)
        st["clav_L"] = (0.0, 8.0 * wind - 4.0 * swing, 14.0 * wind - 20.0 * swing)
        st["clav_R"] = (0.0, -4.0 * swing, -10.0 * wind + 12.0 * swing)

        # Left arm winds wide out & back, then arcs explosively forward across!
        wind_L = Vector((armL * 0.56, armL * 0.20, 0.08 * h))
        smash_L = Vector((0.04 * h if m.prop_L != "briefcase" else 0.10 * h, -armL * 0.96, 0.02 * h))
        pL = _guard_arm_target(m, "L").lerp(wind_L, wind)
        st["arm_L"] = pL.lerp(smash_L, swing)
        st["pole_L"] = Vector((0.34 * h, 0.04 * h, -0.10 * h * (1.0 - 0.6 * swing)))
        # Right arm counterbalances cleanly back to guard!
        st["arm_R"] = _guard_arm_target(m, "R") + Vector((-0.07 * h * swing, 0.08 * h * swing - 0.04 * h * wind, -0.02 * h * swing))
        if m.prop_L in ("guitar", "briefcase", "bow", "sign", "keris"):
            st["hand_L_rot"] = (35.0 * swing - 20.0 * wind, 0.0, 0.0)
        st["tail_1"] = (10.0 * swing, 0.0, -32.0 * wind + 38.0 * swing)
        st["tail_2"] = (12.0 * swing, 0.0, -40.0 * wind + 48.0 * swing)
        st["wing_L"] = (-8.0 * wind + 10.0 * swing, -18.0 * wind, -22.0 * wind + 24.0 * swing)
        st["wing_R"] = (-8.0 * wind + 10.0 * swing, 18.0 * wind, 22.0 * wind - 18.0 * swing)
        return st

    # -------------------------------------------------------------- KICK (18 frames)
    if clip == "Kick":
        # Real martial arts chamber -> explosive snap kick -> re-chamber -> plant!
        # Chamber: 0..4, Snap extension: 4..7, Hold: 7..9, Re-chamber & land: 9..18
        chamb = envelope(frame, 0, 3.8, 10.5, 17.5, sharp_in=False)
        snap = envelope(frame, 3.5, 6.2, 8.8, 13.0, sharp_in=True)

        # Shift weight cleanly over standing LEFT leg, lean torso back to counterbalance high kick!
        lean = 0.65 if m.robe else 1.0
        st["hip_off"] = Vector((0.055 * h * chamb, 0.05 * h * snap, g["hip_drop"] + 0.02 * h * snap))
        st["hips_rot"] = (-16.0 * snap * lean, -10.0 * chamb * lean, -28.0 * chamb * lean)
        st["spine_rot"] = (-10.0 * snap * lean, 6.0 * chamb * lean, 12.0 * chamb)
        st["chest_rot"] = (-8.0 * snap * lean, 8.0 * chamb * lean, 18.0 * chamb)
        st["head_world_rot"] = (12.0 * snap, 0.0, 0.0)

        # Standing foot L planted solidly, slightly turned out for martial pivot
        st["foot_L"] = Vector((0.045 * h, 0.01 * h, m.rest_h["foot.L"].z))
        st["foot_L_yaw"] = 28.0 * chamb

        # Kicking leg R: knee chambers high (-82 deg thigh, +98 deg shin), then shin snaps STRAIGHT out!
        k_amp = 0.72 if m.robe else 1.0
        th_x = (-78.0 * chamb - 22.0 * snap) * k_amp
        sh_x = (96.0 * chamb * (1.0 - 0.92 * snap)) * k_amp
        ft_x = -24.0 * snap
        st["leg_fk_R"] = ((th_x, -8.0 * chamb, 10.0 * snap), (sh_x, 0.0, 0.0), (ft_x, 0.0, 0.0))

        # Arms counter-balance dynamically: R arm whips down/back, L arm guards face!
        st["arm_R"] = _guard_arm_target(m, "R") + Vector((-0.09 * h * snap, 0.10 * h * snap, -0.10 * h * snap))
        st["arm_L"] = _guard_arm_target(m, "L") + Vector((0.04 * h * chamb, -0.05 * h * snap, 0.05 * h * chamb))
        st["tail_1"] = (-16.0 * snap, 0.0, 30.0 * snap)
        st["tail_2"] = (-14.0 * snap, 0.0, 40.0 * snap)
        st["wing_L"] = (-10.0 * snap, -22.0 * snap, 18.0 * snap)
        st["wing_R"] = (-10.0 * snap, 22.0 * snap, -18.0 * snap)
        return st

    # -------------------------------------------------------------- UPPERCUT (20 frames)
    if clip == "Uppercut":
        # Iconic rising Shoryuken corkscrew uppercut!
        # 0..4 deep dip coil -> 4..8 explosive rising drive -> 8..11 apex -> 11..20 landing settle
        dip = envelope(frame, 0, 3.2, 3.8, 6.0, sharp_in=False)
        rise = envelope(frame, 3.5, 7.5, 11.0, 19.5, sharp_in=True)

        st["hip_off"] = Vector((0.0, -0.08 * h * rise, g["hip_drop"] - 0.085 * h * dip + 0.105 * h * rise))
        st["hips_rot"] = (12.0 * dip - 14.0 * rise, 0.0, g["stance_yaw"] - 18.0 * dip + 42.0 * rise)
        st["spine_rot"] = (12.0 * dip - 10.0 * rise, 6.0 * rise, -12.0 * dip + 22.0 * rise)
        st["chest_rot"] = (10.0 * dip - 12.0 * rise, 8.0 * rise, -16.0 * dip + 26.0 * rise)
        st["head_world_rot"] = (-14.0 * rise + 8.0 * dip, 0.0, 0.0)
        st["clav_R"] = (-12.0 * rise, -18.0 * rise, 16.0 * rise)
        st["clav_L"] = (6.0 * rise, 6.0 * rise, 10.0 * rise)

        # Right fist dips low by right hip, then skyrockets straight up past chin!
        low_r = Vector((-0.10 * h, -armR * 0.35, -0.22 * h))
        sky_r = Vector((-0.05 * h, -armR * 0.45, armR * 0.80))
        st["arm_R"] = _guard_arm_target(m, "R").lerp(low_r, dip).lerp(sky_r, rise)
        st["pole_R"] = Vector((-0.18 * h, -0.10 * h * rise, -0.22 * h))
        st["arm_L"] = _guard_arm_target(m, "L") + Vector((0.08 * h * rise, 0.08 * h * rise, -0.08 * h * rise))

        # Drive right knee up slightly at apex (Shoryuken silhouette!)
        if rise > 0.15 and not m.robe:
            st["leg_fk_R"] = ((-56.0 * rise, 0.0, 0.0), (88.0 * rise, 0.0, 0.0), (-20.0 * rise, 0.0, 0.0))
            st["foot_L"] = Vector((g["foot_L"][0], g["foot_L"][1], m.rest_h["foot.L"].z + 0.04 * h * rise))
            st["foot_L_pitch"] = -22.0 * rise
        st["wing_L"] = (-16.0 * rise, -26.0 * rise, -20.0 * rise)
        st["wing_R"] = (-16.0 * rise, 26.0 * rise, 20.0 * rise)
        return st

    # -------------------------------------------------------------- SPECIAL (28 frames)
    if clip == "Special":
        # Dramatic Jurus Pamungkas: gather energy low (0..8) -> explosive unleash thrust (8..18) -> recover (18..28)
        gather = envelope(frame, 0, 6.5, 7.5, 10.5, sharp_in=False)
        blast = envelope(frame, 7.5, 11.0, 19.0, 27.5, sharp_in=True)
        tremble = math.sin(frame * 2.4) * 0.008 * h * blast

        st["hip_off"] = Vector((0.0, 0.04 * h * gather - 0.09 * h * blast, g["hip_drop"] - 0.065 * h * gather - 0.04 * h * blast))
        st["hips_rot"] = (10.0 * gather + 6.0 * blast, 0.0, -14.0 * gather + 10.0 * blast)
        st["spine_rot"] = (12.0 * gather + 8.0 * blast, 0.0, 0.0)
        st["chest_rot"] = (10.0 * gather - 6.0 * blast, 0.0, 0.0)
        st["head_world_rot"] = (-8.0 * blast + 10.0 * gather, 0.0, 0.0)
        st["clav_L"] = (0.0, 8.0 * gather, -16.0 * blast + 10.0 * gather)
        st["clav_R"] = (0.0, -8.0 * gather, 16.0 * blast - 10.0 * gather)

        # Wide power stance during unleash
        if not m.robe and not m.hopped:
            st["foot_L"] = Vector((g["foot_L"][0] + 0.04 * h * blast, g["foot_L"][1] - 0.07 * h * blast, m.rest_h["foot.L"].z))
            st["foot_R"] = Vector((g["foot_R"][0] - 0.04 * h * blast, g["foot_R"][1] + 0.05 * h * blast, m.rest_h["foot.R"].z))

        # Gather hands tight at waist/ribs, then blast BOTH hands/weapons heroically forward!
        gath_L = Vector((0.09 * h, -armL * 0.32, -0.14 * h))
        gath_R = Vector((-0.09 * h, -armR * 0.32, -0.14 * h))
        out_L = Vector((0.09 * h, -armL * 0.94, 0.02 * h + tremble))
        out_R = Vector((-0.09 * h, -armR * 0.94, 0.02 * h - tremble))
        if m.prop_L == "briefcase":
            out_L = Vector((0.12 * h, -armL * 0.84, -0.04 * h + tremble))
        st["arm_L"] = _guard_arm_target(m, "L").lerp(gath_L, gather).lerp(out_L, blast)
        st["arm_R"] = _guard_arm_target(m, "R").lerp(gath_R, gather).lerp(out_R, blast)
        st["tail_1"] = (-15.0 * gather + 18.0 * blast, 0.0, 0.0)
        st["tail_2"] = (-18.0 * gather + 22.0 * blast, 0.0, 0.0)
        st["wing_L"] = (-12.0 * blast, -34.0 * blast + 14.0 * gather, -28.0 * blast)
        st["wing_R"] = (-12.0 * blast, 34.0 * blast - 14.0 * gather, 28.0 * blast)
        return st

    # -------------------------------------------------------------- GRAB (24 frames)
    if clip == "Grab":
        # Aggressive reach lunge (0..7) -> violent yank & overhead heave (7..15) -> recover (15..24)
        reach = envelope(frame, 0, 5.5, 7.5, 11.5, sharp_in=True)
        heave = envelope(frame, 8.0, 13.0, 15.5, 23.5, sharp_in=True)

        st["hip_off"] = Vector((0.0, -0.09 * h * reach + 0.05 * h * heave, g["hip_drop"] - 0.04 * h * reach + 0.03 * h * heave))
        st["hips_rot"] = (12.0 * reach - 16.0 * heave, 0.0, -10.0 * reach + 24.0 * heave)
        st["spine_rot"] = (10.0 * reach - 12.0 * heave, 0.0, 10.0 * heave)
        st["chest_rot"] = (10.0 * reach - 14.0 * heave, 0.0, 14.0 * heave)
        st["head_world_rot"] = (-12.0 * heave + 8.0 * reach, 0.0, 0.0)
        st["clav_L"] = (0.0, 12.0 * heave, -16.0 * reach)
        st["clav_R"] = (0.0, -12.0 * heave, 16.0 * reach)

        r_L = Vector((0.12 * h, -armL * 0.92, 0.02 * h))
        r_R = Vector((-0.12 * h, -armR * 0.92, 0.02 * h))
        h_L = Vector((0.14 * h, -armL * 0.45, armL * 0.50))
        h_R = Vector((-0.14 * h, -armR * 0.45, armR * 0.50))
        st["arm_L"] = _guard_arm_target(m, "L").lerp(r_L, reach).lerp(h_L, heave)
        st["arm_R"] = _guard_arm_target(m, "R").lerp(r_R, reach).lerp(h_R, heave)
        return st

    # -------------------------------------------------------------- HIT (14 frames)
    if clip == "Hit":
        # Snappy impact whiplash (frames 0..3) -> gritty recovery (3..14)
        imp = envelope(frame, 0, 2.5, 4.0, 13.5, sharp_in=True)
        st["hip_off"] = Vector((0.0, 0.095 * h * imp, g["hip_drop"] - 0.035 * h * imp))
        st["hips_rot"] = (-12.0 * imp, 5.0 * imp, g["stance_yaw"] + 16.0 * imp)
        st["spine_rot"] = (-16.0 * imp, 4.0 * imp, 8.0 * imp)
        st["chest_rot"] = (-18.0 * imp, 6.0 * imp, 12.0 * imp)
        st["head_world_rot"] = (-34.0 * imp, 10.0 * imp, 14.0 * imp)
        st["clav_L"] = (-8.0 * imp, 10.0 * imp, 14.0 * imp)
        st["clav_R"] = (-8.0 * imp, -10.0 * imp, -14.0 * imp)
        # Arms flinch outward & upward
        st["arm_L"] = _guard_arm_target(m, "L") + Vector((0.14 * h * imp, 0.08 * h * imp, 0.06 * h * imp))
        st["arm_R"] = _guard_arm_target(m, "R") + Vector((-0.14 * h * imp, 0.08 * h * imp, 0.06 * h * imp))
        st["wing_L"] = (-14.0 * imp, -20.0 * imp, 22.0 * imp)
        st["wing_R"] = (-14.0 * imp, 20.0 * imp, -22.0 * imp)
        return st

    # -------------------------------------------------------------- BLOCK (12 frames)
    if clip == "Block":
        # Tight, solid martial cross-guard shell braced against impact!
        blk = smooth(frame / 3.0) if frame < 3 else 1.0
        recoil = envelope(frame, 2.5, 4.5, 5.5, 10.5, sharp_in=True)
        st["hip_off"] = Vector((0.0, 0.04 * h * blk + 0.03 * h * recoil, g["hip_drop"] - 0.05 * h * blk))
        st["hips_rot"] = (8.0 * blk, 0.0, g["stance_yaw"] - 8.0 * blk)
        st["spine_rot"] = (10.0 * blk - 4.0 * recoil, 0.0, -6.0 * blk)
        st["chest_rot"] = (12.0 * blk - 4.0 * recoil, 0.0, -8.0 * blk)
        # Chin tucked down tightly behind guard
        st["head_world_rot"] = (16.0 * blk, 0.0, -6.0 * blk)
        st["clav_L"] = (8.0 * blk, 10.0 * blk, -10.0 * blk)
        st["clav_R"] = (8.0 * blk, -10.0 * blk, 10.0 * blk)
        # Forearms raised high & close in front of face/chest (keeping clearance outside chest!)
        bxL = max(0.035 * h, m.sh_half_w * 0.28)
        bxR = -max(0.035 * h, m.sh_half_w * 0.28)
        if m.prop_L in ("briefcase", "guitar", "sign"):
            bxL = max(bxL, 0.09 * h)
        blk_L = Vector((bxL, -armL * 0.56, 0.11 * h))
        blk_R = Vector((bxR, -armR * 0.52, 0.12 * h))
        st["arm_L"] = _guard_arm_target(m, "L").lerp(blk_L, blk)
        st["arm_R"] = _guard_arm_target(m, "R").lerp(blk_R, blk)
        st["pole_L"] = Vector((0.18 * h, -0.06 * h, -0.26 * h))
        st["pole_R"] = Vector((-0.18 * h, -0.06 * h, -0.26 * h))
        st["wing_L"] = (14.0 * blk, 12.0 * blk, -26.0 * blk)
        st["wing_R"] = (14.0 * blk, -12.0 * blk, 26.0 * blk)
        return st

    # -------------------------------------------------------------- KO (30 frames)
    if clip == "KO":
        # Dramatic multi-stage crumple & flat-back collapse with floor bounce!
        # Stage 1 (0..8): stagger back & knees buckle
        # Stage 2 (8..20): pitch backward flat onto ground (Z ~ 0.10*h)
        # Stage 3 (20..25): small impact bounce -> (25..30) limp settle
        t_buck = smooth(frame / 8.0)
        t_fall = ease_in_cubic((frame - 4.0) / 16.0)
        bounce = math.sin(clamp((frame - 20.0) / 6.0) * math.pi) * 0.04 * h if 20 <= frame <= 26 else 0.0

        # Pitch root backward -88 degrees around X, lowering hips gently so back rests on floor Z=0!
        pitch = -18.0 * t_buck - 70.0 * t_fall
        st["root_rot"] = (pitch, 0.0, 0.0)
        # Keep lying body just above floor (compensating for hip height rotating back onto +Y)
        st["hip_off"] = Vector((0.0, 0.10 * h * t_fall, -0.06 * h * t_buck + 0.08 * h * t_fall + bounce))
        st["hips_rot"] = (-8.0 * t_buck, 0.0, 8.0 * t_fall)
        st["spine_rot"] = (-16.0 * t_buck * (1.0 - 0.6 * t_fall), 0.0, 4.0 * t_fall)
        st["chest_rot"] = (-14.0 * t_buck * (1.0 - 0.7 * t_fall), 0.0, 6.0 * t_fall)
        st["head_world_rot"] = None  # Let head roll back naturally with torso during KO!

        # Knees buckle on the way down, then splay loosely on ground
        kn_b = 55.0 * t_buck * (1.0 - 0.7 * t_fall) + 16.0 * t_fall
        th_b = -28.0 * t_buck * (1.0 - 0.6 * t_fall) - 8.0 * t_fall
        st["leg_fk_L"] = ((th_b, 8.0 * t_fall, 10.0 * t_fall), (kn_b, 0.0, 0.0), (-20.0 * t_fall, 0.0, 0.0))
        st["leg_fk_R"] = ((th_b * 0.8, -10.0 * t_fall, -12.0 * t_fall), (kn_b * 0.85, 0.0, 0.0), (-24.0 * t_fall, 0.0, 0.0))

        # Arms flail outward on fall, then flop wide at sides (zero armpit pinch!)
        flail = math.sin(clamp(frame / 18.0) * math.pi)
        ko_L = Vector((armL * 0.58, -armL * 0.18 + 0.12 * h * flail, -armL * 0.45 + 0.15 * h * flail))
        ko_R = Vector((-armR * 0.58, -armR * 0.15 + 0.12 * h * flail, -armR * 0.42 + 0.15 * h * flail))
        st["arm_L"] = _guard_arm_target(m, "L").lerp(ko_L, smooth(frame / 14.0))
        st["arm_R"] = _guard_arm_target(m, "R").lerp(ko_R, smooth(frame / 14.0))
        st["pole_L"] = Vector((0.35 * h, 0.10 * h, -0.10 * h))
        st["pole_R"] = Vector((-0.35 * h, 0.10 * h, -0.10 * h))
        st["wing_L"] = (10.0 * t_fall, 18.0 * t_fall, -10.0 * t_fall)
        st["wing_R"] = (10.0 * t_fall, -18.0 * t_fall, 10.0 * t_fall)
        return st

    # -------------------------------------------------------------- DIZZY (48 frames, loop)
    if clip == "Dizzy":
        ph = u * TAU
        s1 = math.sin(ph)
        c1 = math.cos(ph)
        s2 = math.sin(ph - 0.8)
        # Drunken figure-8 wobble, slumped torso, lolling head, drooping swaying arms!
        st["hip_off"] = Vector((s1 * 0.045 * h, c1 * 0.030 * h, g["hip_drop"] - 0.055 * h + math.sin(ph * 2.0) * 0.015 * h))
        st["hips_rot"] = (8.0 + c1 * 5.0, s1 * 7.0, s1 * 12.0)
        st["spine_rot"] = (12.0 + c1 * 6.0, s2 * 10.0, s2 * 8.0)
        st["chest_rot"] = (14.0 + c1 * 7.0, s2 * 12.0, s2 * 10.0)
        st["head_world_rot"] = (24.0 + c1 * 10.0, s2 * 22.0, s1 * 18.0)
        st["clav_L"] = (8.0, -6.0, 0.0)
        st["clav_R"] = (8.0, 6.0, 0.0)
        # Drooping arms swaying loosely
        st["arm_L"] = Vector((0.12 * h + s2 * 0.05 * h, -armL * 0.34 + c1 * 0.05 * h, -armL * 0.56))
        st["arm_R"] = Vector((-0.12 * h + s2 * 0.05 * h, -armR * 0.34 - c1 * 0.05 * h, -armR * 0.56))
        st["tail_1"] = (-15.0, 0.0, 20.0 * s2)
        st["tail_2"] = (-15.0, 0.0, 30.0 * math.sin(ph - 1.4))
        return st

    # -------------------------------------------------------------- VICTORY (42 frames, loop)
    if clip == "Victory":
        # COOL, PERSONALITY-MATCHED HEROIC VICTORY POSES! (NO MORE stiff double-hands-straight-up!)
        ph = u * TAU
        pump = 0.5 - 0.5 * math.cos(ph)  # 0 -> 1 -> 0 smooth celebratory pulse
        s1 = math.sin(ph)

        if m.hopped:
            # Joyful Pocong victory hops!
            hop = abs(math.sin(ph))
            st["hip_off"].z += hop * 0.14 * h
            st["foot_L"].z += hop * 0.13 * h
            st["foot_R"].z += hop * 0.13 * h
            st["chest_rot"] = (-6.0 - hop * 6.0, 0.0, s1 * 10.0)
            st["head_world_rot"] = (-10.0 - hop * 6.0, s1 * 8.0, 0.0)
            st["arm_L"] = Vector((0.18 * h, -armL * 0.45, 0.08 * h + hop * 0.10 * h))
            st["arm_R"] = Vector((-0.18 * h, -armR * 0.45, 0.08 * h + hop * 0.10 * h))
            return st

        if s == "martial":
            # Heroic Pencak Silat / Ksatria stance: proud chest, right fist/weapon raised heroically at diagonal,
            # left hand poised cleanly in silat flourish!
            st["hip_off"] = Vector((0.0, -0.02 * h, g["hip_drop"] + 0.025 * h * pump))
            st["hips_rot"] = (-4.0, 0.0, -18.0)
            st["spine_rot"] = (-4.0 - 3.0 * pump, 0.0, 8.0)
            st["chest_rot"] = (-8.0 - 4.0 * pump, 0.0, 12.0)
            st["head_world_rot"] = (-6.0 - 3.0 * pump, 0.0, 0.0)
            st["clav_R"] = (0.0, -10.0 - 5.0 * pump, 6.0)
            st["clav_L"] = (0.0, 4.0, -6.0)
            st["arm_R"] = Vector((-0.16 * h, -armR * 0.52, armR * (0.42 + 0.14 * pump)))
            st["arm_L"] = Vector((0.16 * h, -armL * 0.65, -0.04 * h + 0.04 * h * pump))
            st["pole_R"] = Vector((-0.30 * h, 0.04 * h, -0.05 * h))
            st["pole_L"] = Vector((0.26 * h, 0.06 * h, -0.22 * h))
        elif s == "brute":
            # Massive double-bicep champion flex & roar (elbows out at shoulder height — badass AND zero armpit stretch!)
            st["hip_off"] = Vector((0.0, 0.0, g["hip_drop"] + 0.025 * h * pump))
            st["hips_rot"] = (-4.0, 0.0, 0.0)
            st["spine_rot"] = (-6.0 - 5.0 * pump, 0.0, 0.0)
            st["chest_rot"] = (-10.0 - 6.0 * pump, 0.0, 0.0)
            st["head_world_rot"] = (-14.0 - 8.0 * pump, 0.0, 0.0)
            st["foot_L"] = Vector((0.13 * h, -0.04 * h, m.rest_h["foot.L"].z))
            st["foot_R"] = Vector((-0.13 * h, -0.04 * h, m.rest_h["foot.R"].z))
            st["clav_L"] = (0.0, 8.0 + 4.0 * pump, 8.0)
            st["clav_R"] = (0.0, -8.0 - 4.0 * pump, -8.0)
            # Muscular flex: fists curled outward & slightly up, elbows wide!
            lx = armL * 0.44 if m.prop_L != "briefcase" else armL * 0.52
            lz = armL * (0.34 + 0.10 * pump) if m.prop_L != "briefcase" else armL * (0.16 + 0.14 * pump)
            st["arm_L"] = Vector((lx, -armL * 0.34, lz))
            st["arm_R"] = Vector((-armR * 0.44, -armR * 0.34, armR * (0.34 + 0.10 * pump)))
            st["pole_L"] = Vector((0.42 * h, 0.06 * h, -0.06 * h))
            st["pole_R"] = Vector((-0.42 * h, 0.06 * h, -0.06 * h))
        elif s == "beast":
            # Feral triumphant roar! Coiled low -> rearing chest out, clawed arms splayed wide, head roaring!
            st["hip_off"] = Vector((0.0, 0.0, g["hip_drop"] + 0.04 * h * pump))
            st["hips_rot"] = (-6.0 * pump, 0.0, 0.0)
            st["spine_rot"] = (-8.0 * pump, 0.0, 0.0)
            st["chest_rot"] = (-12.0 * pump, 0.0, 0.0)
            st["head_world_rot"] = (-20.0 * pump - 6.0, 0.0, 0.0)
            st["arm_L"] = Vector((armL * 0.54, -armL * 0.40, armL * (0.18 + 0.18 * pump)))
            st["arm_R"] = Vector((-armR * 0.54, -armR * 0.40, armR * (0.18 + 0.18 * pump)))
            st["pole_L"] = Vector((0.36 * h, 0.10 * h, -0.14 * h))
            st["pole_R"] = Vector((-0.36 * h, 0.10 * h, -0.14 * h))
        elif s == "agile":
            # Stylish energetic champ celebration: right fist/prop pumping high-diagonal, left hand cool at side/prop!
            st["hip_off"] = Vector((s1 * 0.025 * h, 0.0, g["hip_drop"] + 0.045 * h * pump))
            st["hips_rot"] = (-2.0, s1 * 5.0, -14.0)
            st["spine_rot"] = (-4.0, -s1 * 4.0, 6.0)
            st["chest_rot"] = (-6.0 - 4.0 * pump, -s1 * 4.0, 10.0)
            st["head_world_rot"] = (-6.0 - 4.0 * pump, s1 * 6.0, 0.0)
            st["clav_R"] = (0.0, -12.0 - 6.0 * pump, 4.0)
            st["arm_R"] = Vector((-armR * 0.36, -armR * 0.38, armR * (0.48 + 0.18 * pump)))
            st["pole_R"] = Vector((-0.32 * h, 0.04 * h, -0.04 * h))
            if m.prop_L == "guitar":
                st["arm_L"] = Vector((armL * 0.34, -armL * 0.55, armL * (0.18 + 0.14 * pump)))
            else:
                st["arm_L"] = Vector((armL * 0.30, -armL * 0.42, -0.06 * h + 0.06 * h * pump))
            st["pole_L"] = Vector((0.30 * h, 0.06 * h, -0.22 * h))
        elif s == "mystic":
            # Regal / eerie mystic levitation flourish: majestic chest lift, sweeping arms, flaring wings!
            st["hip_off"] = Vector((0.0, 0.0, g["hip_drop"] + (0.07 if m.floating else 0.02) * h * pump))
            st["hips_rot"] = (-4.0, s1 * 3.0, -10.0)
            st["spine_rot"] = (-6.0 * pump, 0.0, 6.0)
            st["chest_rot"] = (-8.0 * pump, 0.0, 8.0)
            st["head_world_rot"] = (-8.0 * pump, s1 * 5.0, 0.0)
            st["arm_R"] = Vector((-armR * 0.40, -armR * 0.52, armR * (0.34 + 0.16 * pump)))
            st["arm_L"] = Vector((armL * 0.42, -armL * 0.46, armL * (0.14 + 0.14 * pump)))
            st["pole_L"] = Vector((0.32 * h, 0.08 * h, -0.18 * h))
            st["pole_R"] = Vector((-0.32 * h, 0.08 * h, -0.14 * h))
            if m.floating:
                st["foot_L"].z += 0.06 * h + 0.03 * h * pump
                st["foot_R"].z += 0.04 * h + 0.03 * h * pump
                st["foot_L_pitch"] = -28.0
                st["foot_R_pitch"] = -32.0
        else:  # brawler
            # Cocky street-fighter victory: proud fist pump with right arm, left fist cocked low-ready!
            st["hip_off"] = Vector((0.0, 0.0, g["hip_drop"] + 0.03 * h * pump))
            st["hips_rot"] = (-4.0, 0.0, -16.0)
            st["spine_rot"] = (-5.0 * pump, 0.0, 6.0)
            st["chest_rot"] = (-7.0 * pump, 0.0, 12.0)
            st["head_world_rot"] = (-6.0 - 4.0 * pump, 0.0, 0.0)
            st["clav_R"] = (0.0, -12.0 * (0.6 + 0.4 * pump), 8.0)
            st["arm_R"] = Vector((-armR * 0.34, -armR * 0.42, armR * (0.44 + 0.18 * pump)))
            st["pole_R"] = Vector((-0.32 * h, 0.05 * h, -0.06 * h))
            st["arm_L"] = Vector((armL * 0.34, -armL * 0.44, -0.08 * h + 0.04 * h * pump))
            st["pole_L"] = Vector((0.30 * h, 0.06 * h, -0.22 * h))

        st["tail_1"] = (16.0 * pump, 0.0, 24.0 * s1)
        st["tail_2"] = (20.0 * pump, 0.0, 34.0 * math.sin(ph - 0.6))
        st["wing_L"] = (-14.0 * pump, -30.0 * pump, -26.0 * pump)
        st["wing_R"] = (-14.0 * pump, 30.0 * pump, 26.0 * pump)
        return st

    return st


# (name, loop, total_frames) — all 15 clips!
CLIP_SPECS = [
    ("Idle",     True,  48),
    ("Walk",     True,  24),
    ("Crouch",   True,  36),
    ("Jump",     False, 24),
    ("Jab",      False, 12),
    ("Heavy",    False, 22),
    ("Kick",     False, 18),
    ("Uppercut", False, 20),
    ("Special",  False, 28),
    ("Grab",     False, 24),
    ("Hit",      False, 14),
    ("Block",    False, 12),
    ("KO",       False, 30),
    ("Dizzy",    True,  48),
    ("Victory",  True,  42),
]


def apply_frame_pose(rig, m, st, prev_quats):
    """Evaluate exact closed-form FK + 2-bone IK for one frame and return per-bone basis quaternions & hips loc."""
    I3 = Matrix.Identity(3)
    deltas = {}   # bone_name -> cumulative armature-space 3x3 rotation delta
    quats = {}    # bone_name -> pose bone rotation_quaternion

    # 1. Root
    D_root = euler_m(*st["root_rot"])
    deltas["root"] = D_root
    quats["root"] = basis_quat(m.rest_m["root"], I3, D_root, prev_quats.get("root"))

    # 2. Hips (with translation expressed in hips bone rest space!)
    hip_off_arm = st["hip_off"]
    # hips.location is in hips bone local space (relative to root!)
    hips_loc_local = m.rest_m["hips"].inverted() @ hip_off_arm
    D_hips = D_root @ euler_m(*st["hips_rot"])
    deltas["hips"] = D_hips
    quats["hips"] = basis_quat(m.rest_m["hips"], D_root, D_hips, prev_quats.get("hips"))
    # Posed world position of hips head
    P_hips = D_root @ (m.rest_h["hips"] + hip_off_arm)

    # 3. Spine -> Chest
    D_spine = D_hips @ euler_m(*st["spine_rot"])
    deltas["spine"] = D_spine
    quats["spine"] = basis_quat(m.rest_m["spine"], D_hips, D_spine, prev_quats.get("spine"))
    P_spine = P_hips + D_hips @ m.rest_v["hips"]

    D_chest = D_spine @ euler_m(*st["chest_rot"])
    deltas["chest"] = D_chest
    quats["chest"] = basis_quat(m.rest_m["chest"], D_spine, D_chest, prev_quats.get("chest"))
    P_chest = P_spine + D_spine @ m.rest_v["spine"]

    # 4. Neck -> Head (world-space gaze stabilization unless None, as in KO!)
    if st["head_world_rot"] is not None:
        D_head_target = D_root @ euler_m(*st["head_world_rot"])
        rel_q = (D_chest.inverted() @ D_head_target).to_quaternion()
        # Split smoothly: 40% neck, 60% head
        q_neck = Quaternion().slerp(rel_q, 0.40)
        D_neck = D_chest @ q_neck.to_matrix()
        D_head = D_head_target
    else:
        D_neck = D_chest @ euler_m(-10.0, 0.0, 0.0)
        D_head = D_neck @ euler_m(-12.0, 0.0, 0.0)
    deltas["neck"] = D_neck
    quats["neck"] = basis_quat(m.rest_m["neck"], D_chest, D_neck, prev_quats.get("neck"))
    deltas["head"] = D_head
    quats["head"] = basis_quat(m.rest_m["head"], D_neck, D_head, prev_quats.get("head"))

    # 5. Clavicles & 2-Bone Arm IK (in chest space so arms track torso twist naturally!)
    for side in ("L", "R"):
        clav_n = f"shoulder.{side}"
        ua_n = f"upper_arm.{side}"
        fa_n = f"forearm.{side}"
        ha_n = f"hand.{side}"

        D_clav = D_chest @ euler_m(*st[f"clav_{side}"])
        deltas[clav_n] = D_clav
        quats[clav_n] = basis_quat(m.rest_m[clav_n], D_chest, D_clav, prev_quats.get(clav_n))

        # Exact posed shoulder socket position in armature space
        P_clav = P_chest + D_chest @ (m.rest_h[clav_n] - m.rest_h["chest"])
        P_sh = P_clav + D_clav @ m.rest_v[clav_n]

        # Transform chest-relative target & pole into armature space
        # Keep chest-relative clearance: ensure wrist never clips behind torso front plane!
        arm_local = st[f"arm_{side}"].copy()
        pole_local = st[f"pole_{side}"].copy()
        target_p = P_sh + D_chest @ arm_local
        pole_p = P_sh + D_chest @ pole_local

        P_el, P_wr = solve_2bone_ik(P_sh, target_p, pole_p, m.rest_len[ua_n], m.rest_len[fa_n])

        D_ua = parallel_transport_dir(m.rest_v[ua_n], D_clav, P_el - P_sh)
        D_fa = parallel_transport_dir(m.rest_v[fa_n], D_ua, P_wr - P_el)
        D_ha = D_fa @ euler_m(*st[f"hand_{side}_rot"])

        deltas[ua_n] = D_ua
        deltas[fa_n] = D_fa
        deltas[ha_n] = D_ha
        quats[ua_n] = basis_quat(m.rest_m[ua_n], D_clav, D_ua, prev_quats.get(ua_n))
        quats[fa_n] = basis_quat(m.rest_m[fa_n], D_ua, D_fa, prev_quats.get(fa_n))
        quats[ha_n] = basis_quat(m.rest_m[ha_n], D_fa, D_ha, prev_quats.get(ha_n))

    # 6. Legs (Grounded 2-Bone IK OR FK override for kicks/jumps/KO)
    for side, sx in (("L", 1.0), ("R", -1.0)):
        th_n = f"thigh.{side}"
        sh_n = f"shin.{side}"
        ft_n = f"foot.{side}"

        fk = st[f"leg_fk_{side}"]
        if fk is not None:
            th_r, sh_r, ft_r = fk
            D_th = D_hips @ euler_m(*th_r)
            D_sh = D_th @ euler_m(*sh_r)
            D_ft = D_sh @ euler_m(*ft_r)
        else:
            P_th = P_hips + D_hips @ (m.rest_h[th_n] - m.rest_h["hips"])
            target_an = D_root @ st[f"foot_{side}"]
            # Knee pole forward (-Y) and slightly outward (sx * X)
            mid_y_dir = D_hips @ Vector((sx * 0.14 * m.h, -0.45 * m.h, 0.0))
            pole_kn = (P_th + target_an) * 0.5 + mid_y_dir
            P_kn, P_an = solve_2bone_ik(P_th, target_an, pole_kn, m.rest_len[th_n], m.rest_len[sh_n])
            D_th = parallel_transport_dir(m.rest_v[th_n], D_hips, P_kn - P_th)
            D_sh = parallel_transport_dir(m.rest_v[sh_n], D_th, P_an - P_kn)
            # Keep foot flat on ground (facing forward + natural stance turnout + walk pitch)
            D_ft = D_root @ euler_m(st[f"foot_{side}_pitch"], 0.0, st[f"foot_{side}_yaw"])

        deltas[th_n] = D_th
        deltas[sh_n] = D_sh
        deltas[ft_n] = D_ft
        quats[th_n] = basis_quat(m.rest_m[th_n], D_hips, D_th, prev_quats.get(th_n))
        quats[sh_n] = basis_quat(m.rest_m[sh_n], D_th, D_sh, prev_quats.get(sh_n))
        quats[ft_n] = basis_quat(m.rest_m[ft_n], D_sh, D_ft, prev_quats.get(ft_n))

    # 7. Secondary Bones (Tail & Wings!)
    if m.has_tail:
        D_t1 = D_hips @ euler_m(*st["tail_1"])
        D_t2 = D_t1 @ euler_m(*st["tail_2"])
        quats["tail_1"] = basis_quat(m.rest_m["tail_1"], D_hips, D_t1, prev_quats.get("tail_1"))
        quats["tail_2"] = basis_quat(m.rest_m["tail_2"], D_t1, D_t2, prev_quats.get("tail_2"))

    if m.has_wings:
        for side in ("L", "R"):
            wn = f"wing.{side}"
            D_w = D_chest @ euler_m(*st[f"wing_{side}"])
            quats[wn] = basis_quat(m.rest_m[wn], D_chest, D_w, prev_quats.get(wn))

    return quats, hips_loc_local


def generate_all_animations(rig, rig_entry):
    """Author all 15 fighting clips onto the armature and push each to an NLA track for glTF export."""
    bpy.context.scene.render.fps = FPS
    bpy.ops.object.select_all(action="DESELECT")
    rig.select_set(True)
    bpy.context.view_layer.objects.active = rig
    bpy.ops.object.mode_set(mode="POSE")

    for pb in rig.pose.bones:
        pb.rotation_mode = "QUATERNION"
        pb.location = (0.0, 0.0, 0.0)
        pb.rotation_quaternion = Quaternion((1.0, 0.0, 0.0, 0.0))
        pb.scale = (1.0, 1.0, 1.0)

    metrics = CharacterRigMetrics(rig, rig_entry)

    if rig.animation_data is None:
        rig.animation_data_create()
    for tr in list(rig.animation_data.nla_tracks):
        rig.animation_data.nla_tracks.remove(tr)

    # Sample every 2nd frame for smooth loops/longer clips, every frame for snappy short attacks!
    for name, loop, total in CLIP_SPECS:
        action = bpy.data.actions.new(name)
        action.use_fake_user = True
        rig.animation_data.action = action
        if action.slots:
            rig.animation_data.action_slot = action.slots[0]

        step = 1 if total <= 24 else 2
        frames = list(range(0, total, step))
        if frames[-1] != total:
            frames.append(total)

        prev_quats = {}
        for f in frames:
            # Exact seamless loop: frame == total uses frame 0 pose (with sign continuity!)
            eval_f = 0 if (loop and f == total) else f
            st = sample_clip_frame(name, eval_f, total, metrics)
            quats, hips_loc = apply_frame_pose(rig, metrics, st, prev_quats)
            prev_quats = quats

            for pb in rig.pose.bones:
                q = quats.get(pb.name)
                if q is not None:
                    pb.rotation_quaternion = q
                    pb.keyframe_insert("rotation_quaternion", frame=f, group=pb.name)
            hips_pb = rig.pose.bones["hips"]
            hips_pb.location = hips_loc
            hips_pb.keyframe_insert("location", frame=f, group="hips")

        # Set clean linear/auto interpolation (dense 1-2 frame sampling gives exact smooth easing with zero overshoot!)
        for layer in action.layers:
            for strip in layer.strips:
                for bag in strip.channelbags:
                    for fc in bag.fcurves:
                        for kp in fc.keyframe_points:
                            kp.interpolation = "LINEAR"

        track = rig.animation_data.nla_tracks.new()
        track.name = name
        track.strips.new(name, 0, action)
        track.mute = True

    rig.animation_data.action = None
    for pb in rig.pose.bones:
        pb.location = (0.0, 0.0, 0.0)
        pb.rotation_quaternion = Quaternion((1.0, 0.0, 0.0, 0.0))
    bpy.ops.object.mode_set(mode="OBJECT")
    return [spec[0] for spec in CLIP_SPECS]
