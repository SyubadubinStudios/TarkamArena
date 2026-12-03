"""Clean full-body re-rigging for Rodin-generated Tarkam Arena fighters.

Replaces the fragile bone-heat + destructive seam-cutting workflow with:
  1. Full 21-24 bone connected humanoid+ armature (hips, spine, chest, neck, head,
     clavicles, upper arms, forearms, rigid hands, thighs, shins, feet, plus optional
     tail/wing bones) driven by verified per-character 3D landmarks.
  2. Surgical rest-pose separation ONLY on the localized welded hand/prop contacts
     (closing both torso and palm openings cleanly so hands remain solid 3D volumes
     and shirts/vests never tear).
  3. Geodesic mesh-graph multi-source Voronoi skinning restricted to kinematic chains:
     weights never jump across air gaps (thighs, wings, capes, hair, backpacks),
     hands and held weapons remain 100% rigid on hand.L/R, and joints blend smoothly.
"""
import heapq
import json
import math
from collections import deque
from pathlib import Path

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector

ROOT = Path(__file__).resolve().parents[2]
RIG_DATA_PATH = Path(__file__).resolve().parent / "character_rig_data.json"


def load_rig_data():
    return json.loads(RIG_DATA_PATH.read_text(encoding="utf-8"))


def seg_dist(p, a, b):
    ab = b - a
    l2 = ab.length_squared
    if l2 < 1e-12:
        return (p - a).length, 0.0
    t = max(0.0, min(1.0, (p - a).dot(ab) / l2))
    return (p - (a + ab * t)).length, t


def smoothstep(x):
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def sample_vertex_colors(body):
    """Sample base-color texture RGB (0..1) per vertex from active UV map."""
    n = len(body.data.vertices)
    rgb = np.full((n, 3), 0.5, dtype=np.float32)
    if not body.data.materials or not body.data.uv_layers.active:
        return rgb
    mat = body.data.materials[0]
    if not mat or not mat.use_nodes:
        return rgb
    shader = next((nd for nd in mat.node_tree.nodes if nd.type == "BSDF_PRINCIPLED"), None)
    if not shader:
        return rgb
    links = shader.inputs["Base Color"].links
    tex = links[0].from_node if links else None
    if not tex or tex.type != "TEX_IMAGE" or not tex.image:
        return rgb
    img = tex.image
    w, h = img.size[0], img.size[1]
    if w == 0 or h == 0:
        return rgb
    pix = np.empty(len(img.pixels), dtype=np.float32)
    img.pixels.foreach_get(pix)
    pix = pix.reshape(h, w, 4)
    uv_data = body.data.uv_layers.active.data
    accum = np.zeros((n, 3), dtype=np.float32)
    counts = np.zeros(n, dtype=np.int32)
    for loop in body.data.loops:
        uv = uv_data[loop.index].uv
        ix = int(uv.x % 1.0 * (w - 1))
        iy = int(uv.y % 1.0 * (h - 1))
        accum[loop.vertex_index] += pix[iy, ix, :3]
        counts[loop.vertex_index] += 1
    mask = counts > 0
    rgb[mask] = accum[mask] / counts[mask, None]
    return rgb


def is_skin_color(c):
    """Heuristic for warm human skin tone in linear sRGB (Blender image pixels are linear)."""
    r, g, b = float(c[0]), float(c[1]), float(c[2])
    if r < 0.04:
        return False
    # Skin: red dominates green, green dominates blue, moderate saturation (not bright/shadowed orange vest!)
    if r > g * 1.08 and g > b * 1.06 and r > b * 1.35:
        # Exclude bright and shadowed orange vest (tukang-parkir: very low B relative to R)
        if b < r * 0.22:
            return False
        return True
    return False


def build_welded_graph(body):
    """Build edge graph over welded 3D positions so UV-seam duplicate vertices stay synced."""
    mw = body.matrix_world
    raw = [mw @ v.co for v in body.data.vertices]
    pos_map = {}
    vid_to_u = np.empty(len(raw), dtype=np.int32)
    u_coords = []
    u_members = []
    for i, p in enumerate(raw):
        k = (round(p.x, 5), round(p.y, 5), round(p.z, 5))
        u = pos_map.get(k)
        if u is None:
            u = len(u_coords)
            pos_map[k] = u
            u_coords.append(p)
            u_members.append([])
        vid_to_u[i] = u
        u_members[u].append(i)
    n_u = len(u_coords)
    adj = [dict() for _ in range(n_u)]
    for e in body.data.edges:
        a, b = int(vid_to_u[e.vertices[0]]), int(vid_to_u[e.vertices[1]])
        if a != b:
            d = (u_coords[a] - u_coords[b]).length
            adj[a][b] = d
            adj[b][a] = d
    adj_list = [[(nb, w) for nb, w in d.items()] for d in adj]
    return u_coords, vid_to_u, u_members, adj_list


def multi_source_dijkstra(adj_list, seeds_by_label, edge_cost_fn=None):
    """Multi-source Dijkstra returning (dist_array, owner_label_array)."""
    n = len(adj_list)
    dist = np.full(n, np.inf, dtype=np.float64)
    owner = np.full(n, -1, dtype=np.int32)
    heap = []
    for label, verts in seeds_by_label.items():
        for v in verts:
            if dist[v] > 0.0:
                dist[v] = 0.0
                owner[v] = label
                heapq.heappush(heap, (0.0, label, v))
    while heap:
        d, lab, u = heapq.heappop(heap)
        if d > dist[u] + 1e-12:
            continue
        for nb, w in adj_list[u]:
            cost = edge_cost_fn(u, nb, w) if edge_cost_fn else w
            nd = d + cost
            if nd < dist[nb]:
                dist[nb] = nd
                owner[nb] = lab
                heapq.heappush(heap, (nd, lab, nb))
    return dist, owner


def single_source_dijkstra(adj_list, seed_verts, allowed_mask=None):
    n = len(adj_list)
    dist = np.full(n, np.inf, dtype=np.float64)
    heap = []
    for v in seed_verts:
        if allowed_mask is not None and not allowed_mask[v]:
            continue
        if dist[v] > 0.0:
            dist[v] = 0.0
            heapq.heappush(heap, (0.0, v))
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist[u] + 1e-12:
            continue
        for nb, w in adj_list[u]:
            if allowed_mask is not None and not allowed_mask[nb]:
                continue
            nd = d + w
            if nd < dist[nb]:
                dist[nb] = nd
                heapq.heappush(heap, (nd, nb))
    return dist


# Per-character localized rest-pose separation configuration for genuinely welded contacts.
# Only characters whose Rodin mesh actually fused a hand or prop onto torso/hip/vest are listed here!
WELD_SPECS = {
    # Both hands akimbo on waist (blue shirt / black pants vs skin) -> clean trim + sculpted skin fists!
    "kasir-minimarket": {
        "sides": ("L", "R"),
        "mode": "hands_on_hips_fist",
        "contact_radius": 0.095,
        "fist_sides": ("L", "R"),
        "fist_scale": 1.00,
    },
    # Both hands akimbo on bright orange vest pockets -> keep intact bare arms, erase buried waist bumps, graft solid fists!
    "tukang-parkir": {
        "sides": ("L", "R"),
        "mode": "tukang_vest",
        "contact_radius": 0.100,
        "fist_sides": ("L", "R"),
        "fist_scale": 1.08,
    },
    # Left hand akimbo on pastel jacket hip (R arm holds selfie stick freely!)
    "influencer": {
        "sides": ("L",),
        "mode": "hands_on_hips_fist",
        "contact_radius": 0.090,
        "fist_sides": ("L",),
        "fist_scale": 0.95,
    },
    # Right hand holds flip-flop near chest; left hand is a sculpted closed fist resting on purple daster hip!
    "emak-emak-komplek": {
        "sides": ("L", "R"),
        "mode": "emak_special",
        "contact_radius": 0.11,
        "cap_hand_dome": 0.006,
    },
    # Right hand is a sculpted closed fist gripping backpack strap near right chest; L arm holds belt freely!
    "anak-stm": {
        "sides": ("R",),
        "mode": "anak_stm_strap",
        "contact_radius": 0.085,
        "cap_hand_dome": 0.006,
    },
    # Right hand holds microphone close to chin/lapel
    "anggota-dpr": {
        "sides": ("R",),
        "mode": "dpr_mic",
        "contact_radius": 0.085,
        "cap_hand_dome": 0.006,
    },
    # Right hand & elbow sit right in front of billowing white cape (L arm holds bow freely!)
    "jaka-tarub": {
        "sides": ("R",),
        "mode": "jaka_cape",
        "contact_radius": 0.11,
        "cap_hand_dome": 0.008,
    },
    # Guitar across chest: keep ENTIRE guitar rigidly on L hand, cleanly free R arm + sculpted skin fist!
    "anak-punk": {
        "sides": ("L", "R"),
        "mode": "guitar_front",
        "contact_radius": 0.15,
        "fist_sides": ("R",),
        "fist_scale": 1.02,
    },
    # Right forearm touches back-slung ukulele behind right elbow -> separate ukulele cleanly
    "gembel-lampu-merah": {
        "sides": ("R",),
        "mode": "gembel_uku",
        "cap_hand_dome": 0.005,
    },
    # Right fist kisses belt-holstered black baton -> separate skin fist from black baton!
    "satpam-komplek": {
        "sides": ("R",),
        "mode": "satpam_baton",
        "contact_radius": 0.085,
        "cap_hand_dome": 0.006,
    },
    # Green rain poncho drapes behind both forearms -> separate poncho flap onto chest/spine!
    "kang-ojol": {
        "sides": ("L", "R"),
        "mode": "kang_poncho",
        "cap_hand_dome": 0.005,
    },
    # Left arm sits right in front of back-slung cardboard box; R megaphone kisses blue face mask!
    "mahasiswi-demo": {
        "sides": ("L", "R"),
        "mode": "mahasiswi_sign",
        "contact_radius": 0.10,
        "cap_hand_dome": 0.004,
    },
}


def sample_forearm_skin_uv(body, arms, side, h):
    """Find a clean light-skin UV coordinate on the fighter's forearm/face for seamless fist texturing."""
    if not body.data.uv_layers.active or not body.data.materials:
        return Vector((0.5, 0.5))
    colors = sample_vertex_colors(body)
    el = Vector(arms[side]["elbow"])
    wr = Vector(arms[side]["wrist"])
    mw = body.matrix_world
    uv_data = body.data.uv_layers.active.data
    v_to_uv = {}
    for loop in body.data.loops:
        if loop.vertex_index not in v_to_uv:
            v_to_uv[loop.vertex_index] = uv_data[loop.index].uv.copy()
    # Collect bright, clean skin candidates on forearm/cheek (avoiding dark shadows & saturated red/orange cloth!)
    cands = []
    for v in body.data.vertices:
        if v.index not in v_to_uv:
            continue
        p = mw @ v.co
        d, t = seg_dist(p, el, wr)
        c = colors[v.index]
        r, g, b = float(c[0]), float(c[1]), float(c[2])
        # Clean illuminated peach/tan skin in linear sRGB: bright, warm, never red leather or orange vest
        if r > 0.24 and g >= r * 0.56 and b >= r * 0.34 and r > b * 1.12 and 0.20 < t < 0.72 and d < 0.042 * h:
            cands.append((r + g + b, v_to_uv[v.index]))
    if cands:
        # 70th percentile brightness picks clean mid-lit skin (never dark crease shadows!)
        cands.sort(key=lambda item: item[0])
        return cands[int(len(cands) * 0.70)][1]
    # Fallback: bright clean face/cheek skin
    face_cands = []
    for v in body.data.vertices:
        if v.index not in v_to_uv:
            continue
        c = colors[v.index]
        r, g, b = float(c[0]), float(c[1]), float(c[2])
        if r > 0.26 and g >= r * 0.56 and b >= r * 0.34 and r > b * 1.12:
            face_cands.append((r + g + b, v_to_uv[v.index]))
    if face_cands:
        face_cands.sort(key=lambda item: item[0])
        return face_cands[int(len(face_cands) * 0.70)][1]
    return Vector((0.5, 0.5))


def graft_stylized_fist(bm, uv_layer, reg_layer, reg_val, wrist_co, hand_co, side, h, scale, skin_uv):
    """Add a clean, solid stylized closed fighting fist (palm + 4 curled knuckles + thumb)
    attached cleanly at the wrist and UV-mapped to the character's own skin tone."""
    sx = 1.0 if side == "L" else -1.0
    fwd = (hand_co - wrist_co)
    if fwd.length < 1e-4:
        fwd = Vector((-sx, 0.0, 0.0))
    fwd = fwd.normalized()
    # Build orthonormal frame: +Z_loc along fwd (wrist->knuckles), +Y_loc roughly toward front (-Y)
    ref = Vector((0.0, -1.0, 0.0)) if abs(fwd.y) < 0.85 else Vector((0.0, 0.0, 1.0))
    x_ax = ref.cross(fwd).normalized()
    y_ax = fwd.cross(x_ax).normalized()
    # Frame matrix mapping local fist coords -> mesh space
    basis = Matrix((
        (x_ax.x, y_ax.x, fwd.x, wrist_co.x),
        (x_ax.y, y_ax.y, fwd.y, wrist_co.y),
        (x_ax.z, y_ax.z, fwd.z, wrist_co.z),
        (0.0,    0.0,    0.0,   1.0),
    ))
    r = 0.024 * h * scale

    def add_blob(loc_center, loc_scale):
        res = bmesh.ops.create_icosphere(bm, subdivisions=2, radius=1.0)
        verts = res["verts"]
        vset = set(verts)
        for v in verts:
            p = Vector((
                v.co.x * loc_scale[0] + loc_center[0],
                v.co.y * loc_scale[1] + loc_center[1],
                v.co.z * loc_scale[2] + loc_center[2],
            ))
            v.co = basis @ p
            v[reg_layer] = reg_val
        for f in bm.faces:
            if all(v in vset for v in f.verts):
                f.smooth = True
                if uv_layer is not None:
                    for lp in f.loops:
                        lp[uv_layer].uv = skin_uv

    # Wrist cuff bridge so fist overlaps seamlessly into forearm end
    add_blob((0.0, 0.0, r * 0.25), (r * 0.82, r * 0.72, r * 0.65))
    # Main palm / fist core
    add_blob((0.0, 0.0, r * 1.15), (r * 1.08, r * 0.85, r * 1.10))
    # Four curled finger knuckles across the front
    for i in range(4):
        fx = (i - 1.5) * r * 0.50
        add_blob((fx, r * 0.42, r * 1.75), (r * 0.34, r * 0.52, r * 0.58))
    # Tucked thumb across the side
    add_blob((sx * r * 0.72, r * 0.58, r * 1.10), (r * 0.42, r * 0.44, r * 0.75))


def separate_welded_contacts(body, spec, rig_entry):
    """Surgically separate ONLY genuine rest-pose hand/prop welds to the torso,
    cap torso & hand openings cleanly, and graft solid skin-matched fists where Rodin
    buried the hands inside hips/vests."""
    h = rig_entry["height"]
    arms = rig_entry["arms"]
    torso = rig_entry["torso"]

    bpy.ops.object.select_all(action="DESELECT")
    body.select_set(True)
    bpy.context.view_layer.objects.active = body
    bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.mesh.remove_doubles(threshold=5e-5)
    bpy.ops.object.mode_set(mode="OBJECT")

    colors = sample_vertex_colors(body)
    u_coords, vid_to_u, u_members, adj_list = build_welded_graph(body)
    n_u = len(u_coords)
    u_rgb = np.zeros((n_u, 3), dtype=np.float32)
    for u, mems in enumerate(u_members):
        u_rgb[u] = colors[mems].mean(axis=0)
    u_skin = np.array([is_skin_color(u_rgb[u]) for u in range(n_u)], dtype=bool)

    t_pts = [Vector(torso[k]) for k in ("hips", "spine", "chest", "neck", "head")]
    t_segs = list(zip(t_pts[:-1], t_pts[1:]))

    mode = spec["mode"]
    sides = spec["sides"]
    fist_sides = spec.get("fist_sides", ())
    c_rad = spec.get("contact_radius", 0.095) * h

    # Pre-sample clean skin UV for any side getting a grafted fist (BEFORE any edits!)
    skin_uvs = {s: sample_forearm_skin_uv(body, arms, s, h) for s in fist_sides}

    seeds = {0: [], 1: [], 2: []}
    sh_L_x = arms["L"]["shoulder"][0]
    sh_R_x = arms["R"]["shoulder"][0]
    l_pts = [Vector(rig_entry["legs"][s][k]) for s in ("L", "R") for k in ("thigh", "knee", "ankle", "toe")]
    l_segs = [(l_pts[0], l_pts[1]), (l_pts[1], l_pts[2]), (l_pts[2], l_pts[3]),
              (l_pts[4], l_pts[5]), (l_pts[5], l_pts[6]), (l_pts[6], l_pts[7])]
    for u, p in enumerate(u_coords):
        dt = min(seg_dist(p, a, b)[0] for a, b in t_segs)
        dl = min(seg_dist(p, a, b)[0] for a, b in l_segs)
        medial_torso = (sh_R_x + 0.018 * h < p.x < sh_L_x - 0.018 * h)
        if dt < 0.062 * h or dl < 0.055 * h or medial_torso:
            near_hand = False
            for s in ("L", "R"):
                el = Vector(arms[s]["elbow"])
                wr = Vector(arms[s]["wrist"])
                ha = Vector(arms[s]["hand"])
                d_fa, t_fa = seg_dist(p, el, wr)
                if (d_fa < 0.042 * h and t_fa < 0.78) or (s not in fist_sides and seg_dist(p, wr, ha)[0] < 0.048 * h):
                    near_hand = True
            if mode == "guitar_front" and p.y < torso["chest"][1] - 0.040 * h and torso["hips"][2] - 0.06 * h < p.z < torso["neck"][2]:
                near_hand = True
            if not near_hand:
                seeds[0].append(u)

    for s_idx, side in ((1, "L"), (2, "R")):
        el = Vector(arms[side]["elbow"])
        wr = Vector(arms[side]["wrist"])
        ha = Vector(arms[side]["hand"])
        for u, p in enumerate(u_coords):
            d_el = (p - el).length
            d_fa, t_fa = seg_dist(p, el, wr)
            # For fist_sides, stop seeding slightly before the buried wrist so NO vest/hip skin enters arm!
            max_t = 0.72 if side in fist_sides else 0.85
            if d_el < 0.038 * h or (d_fa < 0.030 * h and 0.12 < t_fa < max_t):
                seeds[s_idx].append(u)

    if mode == "guitar_front":
        # Guitar body + neck sits strictly in front of y = chest_y - 0.042*h -> ALL guitar seeds go to Arm_L (1)!
        chest_y = torso["chest"][1]
        for u, p in enumerate(u_coords):
            if p.y < chest_y - 0.042 * h and torso["hips"][2] - 0.06 * h < p.z < torso["neck"][2]:
                seeds[1].append(u)

    def edge_cost(a, b, w):
        pa, pb = u_coords[a], u_coords[b]
        mid = (pa + pb) * 0.5
        in_zone = False
        for side in sides:
            wr = Vector(arms[side]["wrist"])
            ha = Vector(arms[side]["hand"])
            if seg_dist(mid, wr, ha)[0] < c_rad:
                in_zone = True
                break
        if not in_zone:
            return w
        col_diff = float(np.linalg.norm(u_rgb[a] - u_rgb[b]))
        skin_flip = (u_skin[a] != u_skin[b])
        mult = 1.0 + col_diff * 5.0
        if mode in ("hands_on_hips_fist", "emak_special") and skin_flip:
            mult *= 8.0
        return w * mult

    _, owner = multi_source_dijkstra(adj_list, seeds, edge_cost_fn=edge_cost)

    # Mode-specific crisp overrides:
    # For buried hands-on-hips (`fist_sides`), mark the old buried skin hand as label 3 (DELETE!)
    # AND push any stray non-skin clothing/orange vest near the waist strictly onto Body (0) so ZERO flaps pull!
    if mode == "hands_on_hips_fist":
        cx_t = torso["chest"][0]
        is_long_sleeve = (spec.get("contact_radius", 0.095) <= 0.091)  # influencer wears long pastel sleeve to wrist
        for s_idx, side in ((1, "L"), (2, "R")):
            if side not in fist_sides:
                continue
            wr = Vector(arms[side]["wrist"])
            ha = Vector(arms[side]["hand"])
            el = Vector(arms[side]["elbow"])
            sh = Vector(arms[side]["shoulder"])
            fa_dir = (wr - el).normalized()
            sx = 1.0 if side == "L" else -1.0
            for u, p in enumerate(u_coords):
                if (p - sh).length < 0.105 * h:
                    continue
                c = u_rgb[u]
                is_orange_vest = (c[0] > 0.12 and c[0] > c[1] * 1.35 and c[2] < c[0] * 0.28)
                is_light_skin_or_spec = u_skin[u] or (c[0] > 0.24 and c[0] >= c[2] * 1.04 and c[1] > 0.18 and not is_orange_vest)
                d_wh = seg_dist(p, wr, ha)[0]
                along_from_wr = (p - wr).dot(fa_dir)
                if is_orange_vest and owner[u] == s_idx:
                    owner[u] = 0
                elif not is_long_sleeve and spec.get("contact_radius", 0.095) >= 0.100 and owner[u] == s_idx and not u_skin[u] and (p.z < sh.z - 0.04 * h or abs(p.x - cx_t) < 0.255):
                    # tukang-parkir has bare skin forearms below short blue sleeves: any orange/grey vest fabric -> Body (0)!
                    owner[u] = 0
                elif not is_long_sleeve and d_wh < 0.078 * h and along_from_wr > -0.008 * h and is_light_skin_or_spec:
                    owner[u] = 3
                elif not is_long_sleeve and abs(p.x - cx_t) < 0.150 * h and wr.z - 0.068 * h < p.z < wr.z + 0.032 * h and is_light_skin_or_spec:
                    owner[u] = 3
                elif owner[u] == s_idx:
                    if is_long_sleeve:
                        if along_from_wr > 0.006 * h or sx * (p.x - cx_t) < 0.195:
                            owner[u] = 0
                    else:
                        if along_from_wr > 0.002 * h:
                            owner[u] = 3 if is_light_skin_or_spec else 0
                        elif not u_skin[u] and (p - wr).length < 0.068 * h and sx * (p.x - cx_t) < abs(el.x - cx_t) * 0.78:
                            owner[u] = 0

    if mode == "tukang_vest":
        # Keep BOTH of Tukang Parkir's bare skin forearms 100% intact up to the wrist (ZERO orange flaps!),
        # delete ONLY the buried skin fist bumps on the vest pockets (label 3 -> capped smoothly!), and graft solid fists!
        cx_t = torso["chest"][0]
        z0 = rig_entry["z0"]
        for s_idx, side in ((1, "L"), (2, "R")):
            sh = Vector(arms[side]["shoulder"])
            wr = Vector(arms[side]["wrist"])
            ha = Vector(arms[side]["hand"])
            el = Vector(arms[side]["elbow"])
            fa_dir = (wr - el).normalized()
            for u, p in enumerate(u_coords):
                if (p - sh).length < 0.095 * h:
                    continue
                ax = abs(p.x - cx_t)
                c = u_rgb[u]
                is_pure_vest = (c[0] > 0.14 and c[2] < c[0] * 0.15)
                is_dark_pants = (max(c) < 0.10)
                along_wr = (p - wr).dot(fa_dir)
                # Delete ONLY the buried skin fist resting against the vest pocket (keep bare forearm intact!)
                if seg_dist(p, wr, ha)[0] < 0.056 * h and along_wr > -0.004 * h and not is_pure_vest and not is_dark_pants:
                    owner[u] = 3
                elif 0.195 < ax < 0.275 and 0.81 < p.z - z0 < 0.94 and not is_pure_vest and not is_dark_pants and owner[u] == 0:
                    owner[u] = 3
                elif owner[u] == s_idx:
                    if is_dark_pants or (ax < 0.218 and p.z < sh.z - 0.02 * h) or (ax < 0.245 and is_pure_vest and p.z < sh.z - 0.02 * h):
                        owner[u] = 0

    if mode == "anak_stm_strap":
        # Keep Anak STM's real sculpted R skin fist intact, push black backpack strap & white shirt strictly to Body (0)!
        wr_r = Vector(arms["R"]["wrist"])
        ha_r = Vector(arms["R"]["hand"])
        sh_r = Vector(arms["R"]["shoulder"])
        for u, p in enumerate(u_coords):
            if owner[u] == 2 and (p - sh_r).length > 0.10 * h:
                c = u_rgb[u]
                is_dark_strap = (max(c) < 0.14)
                is_white_shirt = (min(c) > 0.30 and (max(c) - min(c)) < 0.12)
                if (is_dark_strap or (is_white_shirt and p.x > arms["R"]["elbow"][0] + 0.05 * h)) and (p - ha_r).length < 0.11 * h:
                    owner[u] = 0
                elif p.y > wr_r.y + 0.025 * h and p.x > arms["R"]["elbow"][0] + 0.055 * h:
                    owner[u] = 0

    if mode == "emak_special":
        # Keep BOTH of Emak's real sculpted fists + brown sandal intact!
        # Purple daster cloth & yellow hijab stay 100% on Body (0); brown sandal in front stays 100% on Arm_R (2)!
        sh_l = Vector(arms["L"]["shoulder"])
        sh_r = Vector(arms["R"]["shoulder"])
        cx_t = torso["chest"][0]
        for u, p in enumerate(u_coords):
            c = u_rgb[u]
            is_purple = (c[2] > c[1] * 1.14 and c[0] > c[1] * 1.04 and c[2] > 0.05)
            is_yellow_hijab = (c[0] > 0.18 and c[1] > 0.14 and c[2] < 0.08)
            if owner[u] == 1 and (p - sh_l).length > 0.10 * h:
                if is_purple or is_yellow_hijab:
                    owner[u] = 0
            elif owner[u] == 2 and (p - sh_r).length > 0.10 * h:
                if is_purple or is_yellow_hijab:
                    owner[u] = 0
            # Ensure dark brown sandal sole/strap floating in front of right chest stays cleanly on Arm_R (2)
            if not is_purple and not is_yellow_hijab and p.y < -0.11 and p.x < cx_t + 0.04 * h and 0.94 < p.z - rig_entry["z0"] < 1.16:
                owner[u] = 2

    if mode == "dpr_mic":
        # Anggota DPR holds grey mic near chin/lapel: dark navy suit & red tie stay 100% Body (0)!
        wr_r = Vector(arms["R"]["wrist"])
        for u, p in enumerate(u_coords):
            if owner[u] == 2:
                c = u_rgb[u]
                is_red_tie = (c[0] > 0.15 and c[0] > c[1] * 1.8 and c[0] > c[2] * 1.8)
                if is_red_tie or (p.x > torso["chest"][0] - 0.045 * h and p.y > wr_r.y + 0.015 * h):
                    owner[u] = 0

    if mode == "guitar_front":
        # Exact 3D separation plane at y = chest_y - 0.024*h so 100% of orange guitar body stays intact on Arm_L (1)
        # while black vest & R arm stay cleanly behind!
        chest_y = torso["chest"][1]
        y_split = chest_y - 0.024 * h
        for u, p in enumerate(u_coords):
            if torso["hips"][2] - 0.06 * h < p.z < torso["neck"][2]:
                if p.y < y_split:
                    owner[u] = 1
                elif abs(p.x - torso["chest"][0]) < 0.105 * h and p.y > y_split + 0.008 * h:
                    owner[u] = 0

    if mode == "jaka_cape":
        chest_y = torso["chest"][1]
        wr_r = Vector(arms["R"]["wrist"])
        for u, p in enumerate(u_coords):
            if owner[u] != 2:
                continue
            c = u_rgb[u]
            is_white_cape = (c[0] > 0.35 and c[1] > 0.35 and c[2] > 0.35 and (max(c) - min(c)) < 0.18)
            if p.y > chest_y + 0.005 * h and p.z < arms["R"]["shoulder"][2] - 0.02 * h:
                owner[u] = 0
            elif is_white_cape and p.z < arms["R"]["shoulder"][2] - 0.04 * h:
                owner[u] = 0
            elif p.z < wr_r.z - 0.055 * h:
                owner[u] = 0

    if mode == "gembel_uku":
        # Separate ONLY the warm-brown wooden ukulele sitting behind/medial to right forearm onto Body (0)
        el_r = Vector(arms["R"]["elbow"])
        wr_r = Vector(arms["R"]["wrist"])
        for u, p in enumerate(u_coords):
            if owner[u] == 2 and (p - Vector(arms["R"]["shoulder"])).length > 0.12 * h:
                c = u_rgb[u]
                is_wood = (c[0] > c[1] * 1.12 and c[1] > c[2] * 1.20 and not u_skin[u])
                if (p.x > el_r.x + 0.015 * h and p.z < arms["R"]["shoulder"][2] - 0.06 * h) or (is_wood and p.y > wr_r.y + 0.010 * h) or (p.y > el_r.y + 0.025 * h and p.z < arms["R"]["shoulder"][2] - 0.06 * h):
                    owner[u] = 0

    if mode == "kang_poncho":
        # Separate ONLY the green superhero rain cape behind his torso/elbows (NEVER cutting his green short sleeves!)
        el_L_y = arms["L"]["elbow"][1]
        el_R_y = arms["R"]["elbow"][1]
        el_L_z = arms["L"]["elbow"][2]
        for u, p in enumerate(u_coords):
            c = u_rgb[u]
            is_green_poncho = (c[1] > c[0] * 1.25 and c[1] > c[2] * 1.25 and c[1] > 0.08)
            if owner[u] == 1 and p.z < arms["L"]["shoulder"][2] - 0.04 * h:
                if (not u_skin[u] and p.y > el_L_y + 0.032 * h) or (is_green_poncho and p.z < el_L_z - 0.03 * h):
                    owner[u] = 0
            elif owner[u] == 2 and p.z < arms["R"]["shoulder"][2] - 0.05 * h:
                if not u_skin[u] and p.y > el_R_y + 0.045 * h:
                    owner[u] = 0

    if mode == "satpam_baton":
        # Separate belt-holstered black baton (dark, below right wrist) onto Body (0) while keeping R skin fist free!
        wr_r = Vector(arms["R"]["wrist"])
        ha_r = Vector(arms["R"]["hand"])
        for u, p in enumerate(u_coords):
            if owner[u] == 2:
                if p.z < ha_r.z - 0.020 * h and not u_skin[u]:
                    owner[u] = 0
                elif p.z < wr_r.z - 0.045 * h and (p - ha_r).length > 0.040 * h:
                    owner[u] = 0

    if mode == "mahasiswi_sign":
        # L side: cardboard protest box sits BEHIND her left forearm/hand (y > 0.128) -> keep ENTIRE box on Body (0),
        # keeping her bright yellow L sleeve + bare L skin hand cleanly free on Arm_L (1)!
        # R side: separate red/grey megaphone strictly from her blue mask & grey hijab!
        cx_t = torso["chest"][0]
        sh_l_z = arms["L"]["shoulder"][2]
        el_l_z = arms["L"]["elbow"][2]
        sh_r_z = arms["R"]["shoulder"][2]
        for u, p in enumerate(u_coords):
            c = u_rgb[u]
            is_bright_yellow = (c[0] > 0.38 and c[1] > 0.25 and c[2] < 0.06)
            is_dark_pants = (max(c) < 0.09)
            is_blue_mask = (c[2] > c[0] * 1.45 and c[2] > 0.05)
            # L side: cardboard box behind arm -> Body (0)
            if owner[u] == 1 and p.z < sh_l_z - 0.04 * h:
                if is_dark_pants or (not is_bright_yellow and p.y > 0.122) or p.y > 0.195 or (p.z < el_l_z - 0.01 * h and p.y > 0.120) or (not is_bright_yellow and p.x > cx_t + 0.215 * h and p.y > 0.095):
                    owner[u] = 0
            # R side: blue mask / grey hijab / head stays 100% Body (0), while megaphone in front stays Arm_R (2)!
            if p.z > sh_r_z + 0.020 * h:
                if is_blue_mask or (p.x > cx_t - 0.115 * h and p.y > -0.045):
                    owner[u] = 0
                elif p.y < -0.025 and p.x < cx_t - 0.095 * h:
                    owner[u] = 2

    # Morphological majority-vote smoothing (2 passes) so cut seam is a single clean ring
    for _ in range(2):
        next_own = owner.copy()
        for u in range(n_u):
            nbs = [owner[nb] for nb, _ in adj_list[u]]
            if not nbs:
                continue
            counts = {}
            for lab in nbs:
                counts[lab] = counts.get(lab, 0) + 1
            best_lab = max(counts, key=counts.get)
            if counts[best_lab] > len(nbs) * 0.58:
                next_own[u] = best_lab
        owner = next_own

    # Enforce single contiguous connected component per arm (anchored at elbow!)
    for s_idx, side in ((1, "L"), (2, "R")):
        el = Vector(arms[side]["elbow"])
        arm_verts = [u for u in range(n_u) if owner[u] == s_idx]
        if not arm_verts:
            continue
        start_u = min(arm_verts, key=lambda u: (u_coords[u] - el).length)
        comp = {start_u}
        q = deque([start_u])
        while q:
            cu = q.popleft()
            for nb, _ in adj_list[cu]:
                if owner[nb] == s_idx and nb not in comp:
                    comp.add(nb)
                    q.append(nb)
        for u in arm_verts:
            if u not in comp:
                owner[u] = 0

    # Cut EVERY non-shoulder face bridging a welded arm label and body (or L-R on guitar)
    bm = bmesh.new()
    bm.from_mesh(body.data)
    bm.verts.ensure_lookup_table()
    bm.faces.ensure_lookup_table()
    mw = body.matrix_world

    # Store region & touched flags in native BMesh custom int layers!
    # (Blender 5.2 reallocates BMVert mempools on create_icosphere, invalidating Python BMVert dict keys,
    #  whereas native BMesh custom-data layers survive ALL bmesh.ops cleanly!)
    reg_layer = bm.verts.layers.int.new("reg")
    touched_layer = bm.verts.layers.int.new("touched")
    v_owner = [int(owner[vid_to_u[v.index]]) for v in bm.verts]
    v_pos = [mw @ v.co for v in bm.verts]
    for v in bm.verts:
        v[reg_layer] = v_owner[v.index]
        v[touched_layer] = 0

    sh_L = Vector(arms["L"]["shoulder"])
    sh_R = Vector(arms["R"]["shoulder"])
    cx_t = torso["chest"][0]

    seam_faces = []
    for f in bm.faces:
        labs = {v_owner[v.index] for v in f.verts}
        # Delete any buried skin-hand face (label 3) directly!
        if 3 in labs:
            seam_faces.append(f)
            continue
        if len(labs) < 2:
            continue
        if 1 in labs and "L" not in sides:
            continue
        if 2 in labs and "R" not in sides:
            continue
        fc = sum((v_pos[v.index] for v in f.verts), Vector()) / len(f.verts)
        if 1 in labs and 0 in labs and (fc - sh_L).length < 0.140 * h:
            continue
        if 2 in labs and 0 in labs and (fc - sh_R).length < 0.140 * h:
            # On mahasiswi-demo, DO cut the megaphone-to-mask/hijab bridge sitting above sh_R!
            # On emak-emak-komplek, DO cut the brown-sandal-to-purple-chest bridge in front of sh_R!
            cut_override = (
                (mode == "mahasiswi_sign" and fc.z > sh_R.z + 0.020 * h)
                or (mode == "emak_special" and fc.y < sh_R.y - 0.015 * h and fc.x > sh_R.x - 0.03 * h)
            )
            if not cut_override:
                continue
        seam_faces.append(f)

    if not seam_faces:
        bm.free()
        return 0

    for f in seam_faces:
        for v in f.verts:
            v[touched_layer] = 1
    bmesh.ops.delete(bm, geom=seam_faces, context="FACES")

    # Remove tiny disconnected crumbs (< 45 faces) that touched the cut
    seen = set()
    crumbs = []
    for f in bm.faces:
        if f in seen:
            continue
        comp = []
        q = deque([f])
        seen.add(f)
        while q:
            cf = q.popleft()
            comp.append(cf)
            for e in cf.edges:
                for nf in e.link_faces:
                    if nf not in seen:
                        seen.add(nf)
                        q.append(nf)
        if len(comp) < 45 and any(v[touched_layer] == 1 for cf in comp for v in cf.verts):
            crumbs.extend(comp)
    if crumbs:
        bmesh.ops.delete(bm, geom=crumbs, context="FACES")

    # Close boundary loops created by the cut cleanly — NEVER bridge different reg_layer owners!
    uv_layer = bm.loops.layers.uv.active
    cut_boundary = [
        e for e in bm.edges
        if e.is_boundary
        and any(v[touched_layer] == 1 for v in e.verts)
        and e.verts[0][reg_layer] == e.verts[1][reg_layer]
        and e.verts[0][reg_layer] in (0, 1, 2)
    ]
    b_adj = {}
    for e in cut_boundary:
        v0, v1 = e.verts
        b_adj.setdefault(v0, []).append(e)
        b_adj.setdefault(v1, []).append(e)

    visited_e = set()
    dome = spec.get("cap_hand_dome", 0.008) * h
    for start_e in cut_boundary:
        if start_e in visited_e:
            continue
        loop_owner = start_e.verts[0][reg_layer]
        loop_edges = []
        q = deque([start_e])
        visited_e.add(start_e)
        while q:
            ce = q.popleft()
            loop_edges.append(ce)
            for v in ce.verts:
                for ne in b_adj.get(v, ()):
                    if ne not in visited_e and ne.verts[0][reg_layer] == loop_owner and ne.verts[1][reg_layer] == loop_owner:
                        visited_e.add(ne)
                        q.append(ne)
        if len(loop_edges) < 3 or len(loop_edges) > 160:
            continue
        loop_verts = list({v for e in loop_edges for v in e.verts})
        if any(v[reg_layer] != loop_owner for v in loop_verts):
            continue

        center = sum((v.co for v in loop_verts), Vector()) / len(loop_verts)
        avg_n = Vector()
        for v in loop_verts:
            for lf in v.link_faces:
                avg_n += lf.normal
        if avg_n.length > 1e-6:
            avg_n.normalize()

        # Slightly recess body cap flush with clothing; dome hand cap outward
        cap_co = center + (avg_n * dome if loop_owner in (1, 2) else avg_n * (0.001 * h))
        cv = bm.verts.new(cap_co)
        cv[reg_layer] = loop_owner
        cv[touched_layer] = 0
        rep_uv = Vector((0.5, 0.5))
        if uv_layer is not None:
            uvs = []
            for v in loop_verts:
                for l in v.link_loops:
                    uvs.append(l[uv_layer].uv.copy())
                    break
            if uvs:
                rep_uv = sum(uvs, Vector((0.0, 0.0))) / len(uvs)

        for e in loop_edges:
            if not e.link_faces:
                continue
            adj_f = e.link_faces[0]
            adj_loop = next(l for l in adj_f.loops if l.edge == e)
            v_a = adj_loop.vert
            v_b = adj_loop.link_loop_next.vert
            try:
                nf = bm.faces.new((v_b, v_a, cv))
                nf.smooth = True
                if uv_layer is not None:
                    uv_a = adj_loop[uv_layer].uv.copy()
                    uv_b = adj_loop.link_loop_next[uv_layer].uv.copy()
                    for nl in nf.loops:
                        if nl.vert == v_a:
                            nl[uv_layer].uv = uv_a
                        elif nl.vert == v_b:
                            nl[uv_layer].uv = uv_b
                        else:
                            nl[uv_layer].uv = rep_uv
            except ValueError:
                pass

    # Graft clean stylized fists stamped directly into native reg_layer (1 for L, 2 for R)
    # Start wrist_pt 0.024*h inside the distal forearm so the wrist cuff bridges seamlessly with ZERO gap!
    mw_inv = mw.inverted()
    fist_scale = spec.get("fist_scale", 1.0)
    for side in fist_sides:
        el = Vector(arms[side]["elbow"])
        wr = Vector(arms[side]["wrist"])
        fa_dir = (wr - el).normalized()
        wrist_pt = mw_inv @ (wr - fa_dir * (0.024 * h))
        hand_pt = mw_inv @ (wr + fa_dir * (0.042 * h))
        reg_val = 1 if side == "L" else 2
        graft_stylized_fist(bm, uv_layer, reg_layer, reg_val, wrist_pt, hand_pt, side, h, fist_scale, skin_uvs[side])

    loose = [v for v in bm.verts if not v.link_faces]
    if loose:
        bmesh.ops.delete(bm, geom=loose, context="VERTS")
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)

    bm.verts.ensure_lookup_table()
    pre_labels = [0 if v[reg_layer] == 3 else int(v[reg_layer]) for v in bm.verts]

    bm.to_mesh(body.data)
    bm.free()
    body.data.update()

    # Persist pre-separated region labels on body via vertex groups `_reg_1` / `_reg_2`
    for nm in ("_reg_0", "_reg_1", "_reg_2"):
        if nm in body.vertex_groups:
            body.vertex_groups.remove(body.vertex_groups[nm])
    g0 = body.vertex_groups.new(name="_reg_0")
    g1 = body.vertex_groups.new(name="_reg_1")
    g2 = body.vertex_groups.new(name="_reg_2")
    for idx, lab in enumerate(pre_labels):
        (g0 if lab == 0 else (g1 if lab == 1 else g2)).add([idx], 1.0, "REPLACE")
    return len(seam_faces)


def build_armature(rig_entry, recenter_x=True, cid=""):
    """Build a clean, connected 21-24 bone humanoid+ armature from verified 3D landmarks."""
    h = rig_entry["height"]
    z0 = rig_entry["z0"]
    cx = rig_entry["torso_x"] if recenter_x else 0.0

    def pt(v):
        return Vector((v[0] - cx, v[1], v[2] - z0))

    arm_data = bpy.data.armatures.new("Rig")
    rig = bpy.data.objects.new("Rig", arm_data)
    bpy.context.collection.objects.link(rig)
    bpy.ops.object.select_all(action="DESELECT")
    rig.select_set(True)
    bpy.context.view_layer.objects.active = rig
    bpy.ops.object.mode_set(mode="EDIT")
    eb = arm_data.edit_bones

    def add_bone(name, head, tail, parent=None, connect=False, roll_axis=Vector((0, -1, 0))):
        b = eb.new(name)
        b.head = head
        if (tail - head).length < 1e-4:
            tail = head + Vector((0, 0, 0.02 * h))
        b.tail = tail
        b.align_roll(roll_axis)
        if parent:
            b.parent = eb[parent]
            b.use_connect = connect
        return b

    t = rig_entry["torso"]
    add_bone("root", Vector((0, 0, 0)), Vector((0, 0.14 * h, 0)), roll_axis=Vector((0, 0, 1)))
    add_bone("hips", pt(t["hips"]), pt(t["spine"]), "root", False, Vector((0, -1, 0)))
    add_bone("spine", pt(t["spine"]), pt(t["chest"]), "hips", True, Vector((0, -1, 0)))
    add_bone("chest", pt(t["chest"]), pt(t["neck"]), "spine", True, Vector((0, -1, 0)))
    add_bone("neck", pt(t["neck"]), pt(t["head"]), "chest", True, Vector((0, -1, 0)))
    add_bone("head", pt(t["head"]), pt(t["head_top"]), "neck", True, Vector((0, -1, 0)))

    for side in ("L", "R"):
        a = rig_entry["arms"][side]
        clav = pt(a["clavicle"])
        sh = pt(a["shoulder"])
        el = pt(a["elbow"])
        wr = pt(a["wrist"])
        ha = pt(a["hand"])
        # Ensure non-degenerate lengths; on anak-punk keep hand.R at wrist (outside guitar!)
        if cid == "anak-punk" and side == "R":
            ha = wr + (wr - el).normalized() * (0.045 * h)
        elif (ha - wr).length < 0.02 * h:
            ha = wr + (wr - el).normalized() * (0.04 * h)
        add_bone(f"shoulder.{side}", clav, sh, "chest", False, Vector((0, 0, 1)))
        add_bone(f"upper_arm.{side}", sh, el, f"shoulder.{side}", True, Vector((0, -1, 0)))
        add_bone(f"forearm.{side}", el, wr, f"upper_arm.{side}", True, Vector((0, -1, 0)))
        add_bone(f"hand.{side}", wr, ha, f"forearm.{side}", True, Vector((0, -1, 0)))

        l = rig_entry["legs"][side]
        th = pt(l["thigh"])
        kn = pt(l["knee"])
        an = pt(l["ankle"])
        to = pt(l["toe"])
        add_bone(f"thigh.{side}", th, kn, "hips", False, Vector((0, -1, 0)))
        add_bone(f"shin.{side}", kn, an, f"thigh.{side}", True, Vector((0, -1, 0)))
        add_bone(f"foot.{side}", an, to, f"shin.{side}", True, Vector((0, 0, 1)))

    if rig_entry.get("tail"):
        tl = rig_entry["tail"]
        add_bone("tail_1", pt(tl["root"]), pt(tl["mid"]), "hips", False, Vector((0, 0, 1)))
        add_bone("tail_2", pt(tl["mid"]), pt(tl["tip"]), "tail_1", True, Vector((0, 0, 1)))

    if rig_entry.get("wings"):
        for side in ("L", "R"):
            w = rig_entry["wings"][side]
            add_bone(f"wing.{side}", pt(w["root"]), pt(w["tip"]), "chest", False, Vector((0, 0, 1)))

    bpy.ops.object.mode_set(mode="OBJECT")
    return rig


def compute_geodesic_skin_weights(cid, body, rig, rig_entry):
    """Assign clean, kinematic-chain-constrained geodesic weights to every vertex.

    Guarantees:
      - Zero weight bleeding across air gaps (arms vs thighs, wings, capes, hair, backpacks)
      - 100% rigid hands & held weapons (zero finger/prop collapse or stretching)
      - Smooth organic blending along kinematic parent-child joints
      - Exact weight sync across UV seams, max 4 influences, normalized to 1.0
    """
    h = rig_entry["height"]
    meta = rig_entry["meta"]
    robe = bool(meta.get("robe", False))
    has_tail = rig_entry.get("tail") is not None
    has_wings = rig_entry.get("wings") is not None

    # Bone segment lookup in rig/world space (body and rig share world space after normalization)
    bones = rig.data.bones
    b_seg = {b.name: (b.head_local.copy(), b.tail_local.copy()) for b in bones if b.name != "root"}

    u_coords, vid_to_u, u_members, adj_list = build_welded_graph(body)
    n_u = len(u_coords)

    # Identify connected topological islands
    island_id = np.full(n_u, -1, dtype=np.int32)
    islands = []
    for start in range(n_u):
        if island_id[start] != -1:
            continue
        comp = []
        q = deque([start])
        island_id[start] = len(islands)
        while q:
            u = q.popleft()
            comp.append(u)
            for nb, _ in adj_list[u]:
                if island_id[nb] == -1:
                    island_id[nb] = len(islands)
                    q.append(nb)
        islands.append(comp)
    main_island = max(range(len(islands)), key=lambda i: len(islands[i]))

    # ---------------- Phase 1: Topological region partition (Body=0, Arm_L=1, Arm_R=2) ----------------
    sh_L, el_L = b_seg["upper_arm.L"]
    _, wr_L = b_seg["forearm.L"]
    _, ha_L = b_seg["hand.L"]
    sh_R, el_R = b_seg["upper_arm.R"]
    _, wr_R = b_seg["forearm.R"]
    _, ha_R = b_seg["hand.R"]

    torso_names = ["hips", "spine", "chest", "neck", "head"]
    leg_names = ["thigh.L", "shin.L", "foot.L", "thigh.R", "shin.R", "foot.R"]
    extra_body = []
    if has_tail:
        extra_body += ["tail_1", "tail_2"]
    if has_wings:
        extra_body += ["wing.L", "wing.R"]

    body_seeds = []
    arm_seeds = {1: [], 2: []}
    wing_seeds = []

    arm_info = {
        1: (sh_L, el_L, wr_L, ha_L, 1.0),
        2: (sh_R, el_R, wr_R, ha_R, -1.0),
    }

    # For each side, find arm radius at elbow/mid-forearm so seed selection adapts to brutes vs slim chars
    arm_r_scale = 0.042 * h if meta["style"] == "brute" else 0.030 * h

    # If separate_welded_contacts ALREADY computed and cut the clean region partition,
    # reuse its exact vertex ownership directly (zero chance of re-infecting separated vests/waists/guitars!)
    has_pre_reg = ("_reg_0" in body.vertex_groups and "_reg_1" in body.vertex_groups and "_reg_2" in body.vertex_groups)
    region = np.zeros(n_u, dtype=np.int32)
    if has_pre_reg:
        i0 = body.vertex_groups["_reg_0"].index
        i1 = body.vertex_groups["_reg_1"].index
        i2 = body.vertex_groups["_reg_2"].index
        v_lab = np.zeros(len(body.data.vertices), dtype=np.int32)
        for v in body.data.vertices:
            for g in v.groups:
                if g.group == i1 and g.weight > 0.5:
                    v_lab[v.index] = 1
                elif g.group == i2 and g.weight > 0.5:
                    v_lab[v.index] = 2
        for u, mems in enumerate(u_members):
            labs = [int(v_lab[m]) for m in mems]
            region[u] = max(set(labs), key=labs.count)
    else:
        for u in islands[main_island]:
            p = u_coords[u]
            d_torso = min(seg_dist(p, *b_seg[bn])[0] for bn in torso_names)
            d_legs = min(seg_dist(p, *b_seg[bn])[0] for bn in leg_names)
            d_extra = min((seg_dist(p, *b_seg[bn])[0] for bn in extra_body), default=1e9)
            d_body = min(d_torso, d_legs, d_extra)

            best_arm_lab, best_arm_d = 0, 1e9
            for lab, (sh, el, wr, ha, sx) in arm_info.items():
                u_start = sh.lerp(el, 0.30)
                d1, _ = seg_dist(p, u_start, el)
                d2, _ = seg_dist(p, el, wr)
                d3, _ = seg_dist(p, wr, ha)
                da = min(d1, d2, d3)
                if has_wings and p.y > max(sh.y, el.y) + 0.055 * h:
                    da = 1e9
                if da < best_arm_d:
                    best_arm_d = da
                    best_arm_lab = lab

            if best_arm_d < arm_r_scale and best_arm_d < d_body * 0.72:
                arm_seeds[best_arm_lab].append(u)
            # Strong unambiguous body seeds: strictly near spine/legs OR strictly inside the inner 65%
            # of torso width between the armpits (never reaching the inner bicep/upper arm under the shoulder!).
            elif (
                (d_body < 0.062 * h and best_arm_d > 0.085 * h)
                or (sh_R.x * 0.65 < p.x < sh_L.x * 0.65 and best_arm_d > 0.085 * h)
                or (p.z > b_seg["neck"][0].z - 0.015 * h and sh_R.x * 0.78 < p.x < sh_L.x * 0.78 and best_arm_d > 0.065 * h)
            ):
                body_seeds.append(u)
            elif has_wings and d_extra < 0.09 * h and p.y > b_seg["chest"][0].y + 0.05 * h:
                body_seeds.append(u)
            elif has_tail and d_extra < 0.08 * h and p.y > b_seg["hips"][0].y + 0.09 * h:
                body_seeds.append(u)

        for lab, (sh, el, wr, ha, _) in arm_info.items():
            if len(arm_seeds[lab]) < 10:
                nearest = sorted(islands[main_island], key=lambda u: min(seg_dist(u_coords[u], el, wr)[0], (u_coords[u] - el).length))
                arm_seeds[lab].extend(nearest[:25])

        d_geo_body = single_source_dijkstra(adj_list, body_seeds)
        d_geo_armL = single_source_dijkstra(adj_list, arm_seeds[1])
        d_geo_armR = single_source_dijkstra(adj_list, arm_seeds[2])

        body_bias = np.zeros(n_u, dtype=np.float64)
        if cid == "gatotkaca":
            sh_y = 0.5 * (sh_L.y + sh_R.y)
            for u in islands[main_island]:
                p = u_coords[u]
                if p.y > sh_y + 0.040 * h and p.z < b_seg["neck"][0].z:
                    body_bias[u] = -0.35 * h
        d_geo_body_eff = d_geo_body + body_bias

        for u in islands[main_island]:
            db, dl, dr = d_geo_body_eff[u], d_geo_armL[u], d_geo_armR[u]
            if dl < db and dl <= dr:
                region[u] = 1
            elif dr < db and dr < dl:
                region[u] = 2
            else:
                region[u] = 0

    # Assign secondary (disconnected) islands 100% rigidly to their logical owning bone
    secondary_bone = {}
    for isl_idx, comp in enumerate(islands):
        if isl_idx == main_island:
            continue
        cent = sum((u_coords[u] for u in comp), Vector()) / len(comp)
        if cid == "sangkuriang" and cent.y > 0.04 * h:
            owner_bone = "chest"  # Oar carried across back
        elif cid == "kuyang" and cent.z < b_seg["hips"][0].z:
            owner_bone = "hips"   # Trailing mystic aura/organs
        elif cid == "jaka-tarub":
            owner_bone = "hand.L"  # Bow/arrow component
        elif cid == "dukun-santet":
            owner_bone = "hand.R" if cent.x < 0 else "hand.L"  # Voodoo doll straw bits
        elif cid == "anak-punk":
            # Small grafted fist spheres (< 70 unique verts) near R wrist -> hand.R;
            # ANY guitar body/neck piece (> 70 verts or in front of chest) -> hand.L!
            d_wr_r = (cent - b_seg["hand.R"][0]).length
            if len(comp) < 70 and d_wr_r < 0.075 * h:
                owner_bone = "hand.R"
            elif cent.y < 0.02 * h and cent.z > b_seg["hips"][0].z - 0.08 * h:
                owner_bone = "hand.L"
            else:
                owner_bone = "hips"
        elif cid in WELD_SPECS and WELD_SPECS[cid].get("fist_sides"):
            # Grafted fist islands attach 100% rigidly to their matching hand.{side} bone!
            best_s = min(WELD_SPECS[cid]["fist_sides"], key=lambda s: seg_dist(cent, *b_seg[f"hand.{s}"])[0])
            if seg_dist(cent, *b_seg[f"hand.{best_s}"])[0] < 0.08 * h:
                owner_bone = f"hand.{best_s}"
            else:
                owner_bone = min(b_seg.keys(), key=lambda bn: seg_dist(cent, *b_seg[bn])[0])
        else:
            owner_bone = min(b_seg.keys(), key=lambda bn: seg_dist(cent, *b_seg[bn])[0])
        for u in comp:
            secondary_bone[u] = owner_bone

    # ---------------- Phase 2: Per-Region Smooth Kinematic Weighting ----------------
    weights = [dict() for _ in range(n_u)]

    # 2A. Arms (L & R): Geodesic longitudinal parameterization along shoulder -> elbow -> wrist -> hand!
    # Everything distal to the wrist gets 100% rigid hand.{side} = 1.0!
    for lab, side in ((1, "L"), (2, "R")):
        sh, el, wr, ha, sx = arm_info[lab]
        clav_head = b_seg[f"shoulder.{side}"][0]
        len_ua = max(1e-4, (el - sh).length)
        len_fa = max(1e-4, (wr - el).length)

        arm_mask = (region == lab)
        # Shoulder root ring: ONLY arm-body boundary vertices actually AT THE SHOULDER SOCKET!
        # Never include waist/hip/thigh/prop contact borders in sh_ring (otherwise lower forearms get shoulder weight!).
        sh_ring = []
        for u in islands[main_island]:
            if arm_mask[u] and (u_coords[u] - sh).length < 0.135 * h:
                if cid == "mahasiswi-demo" and side == "R" and u_coords[u].z > sh.z + 0.028 * h:
                    continue
                if cid == "emak-emak-komplek" and side == "R" and u_coords[u].y < sh.y - 0.015 * h:
                    continue
                if any(region[nb] == 0 for nb, _ in adj_list[u]):
                    sh_ring.append(u)
        if not sh_ring:
            sh_ring = sorted((u for u in islands[main_island] if arm_mask[u]), key=lambda u: (u_coords[u] - sh).length)[:16]
        # Also include body vertices close to the shoulder joint for clavicle/deltoid transition
        sh_blend_r = min(0.085 * h, len_ua * 0.48)

        # Inside arm: compute geodesic distance from shoulder ring, elbow seeds, wrist seeds, hand seeds
        el_seeds = [u for u in islands[main_island] if arm_mask[u] and (u_coords[u] - el).length < 0.038 * h]
        wr_seeds = [u for u in islands[main_island] if arm_mask[u] and (u_coords[u] - wr).length < 0.032 * h]
        ha_seeds = [u for u in islands[main_island] if arm_mask[u] and seg_dist(u_coords[u], wr, ha)[0] < 0.032 * h and (u_coords[u] - wr).dot(ha - wr) > 0]
        if not el_seeds:
            el_seeds = [min((u for u in islands[main_island] if arm_mask[u]), key=lambda u: (u_coords[u] - el).length, default=-1)]
            el_seeds = [u for u in el_seeds if u >= 0]
        if not wr_seeds:
            wr_seeds = [min((u for u in islands[main_island] if arm_mask[u]), key=lambda u: (u_coords[u] - wr).length, default=-1)]
            wr_seeds = [u for u in wr_seeds if u >= 0]
        if not ha_seeds:
            ha_seeds = [min((u for u in islands[main_island] if arm_mask[u]), key=lambda u: (u_coords[u] - ha).length, default=-1)]
            ha_seeds = [u for u in ha_seeds if u >= 0]

        g_sh = single_source_dijkstra(adj_list, sh_ring, allowed_mask=arm_mask)
        g_el = single_source_dijkstra(adj_list, el_seeds, allowed_mask=arm_mask)
        g_wr = single_source_dijkstra(adj_list, wr_seeds, allowed_mask=arm_mask)
        g_ha = single_source_dijkstra(adj_list, ha_seeds, allowed_mask=arm_mask)

        # Geodesic distance along the arm from shoulder to elbow and shoulder to wrist
        arm_finite_g = [g_sh[u] for u in islands[main_island] if arm_mask[u] and np.isfinite(g_sh[u])]
        max_arm_g = float(np.percentile(arm_finite_g, 97)) if arm_finite_g else (len_ua + len_fa + 0.05 * h)
        el_pos_g = float(np.median([g_sh[u] for u in el_seeds if np.isfinite(g_sh[u])])) if el_seeds else len_ua
        wr_pos_g = float(np.median([g_sh[u] for u in wr_seeds if np.isfinite(g_sh[u])])) if wr_seeds else (len_ua + len_fa)
        # Sanity bounds if arm was very short/bent so the distal hand/fist ALWAYS receives rigid hand.{side} weight!
        if not np.isfinite(el_pos_g) or el_pos_g < 0.02 * h:
            el_pos_g = min(len_ua, max_arm_g * 0.45)
        el_pos_g = min(el_pos_g, max_arm_g * 0.60)
        if not np.isfinite(wr_pos_g) or wr_pos_g <= el_pos_g + 0.015 * h:
            wr_pos_g = el_pos_g + len_fa
        wr_pos_g = min(wr_pos_g, max(el_pos_g + 0.015 * h, min(max_arm_g * 0.84, max_arm_g - 0.032 * h)))

        el_blend = max(0.018 * h, min(0.042 * h, 0.22 * (wr_pos_g - el_pos_g)))
        wr_blend = max(0.008 * h, min(0.018 * h, 0.10 * (wr_pos_g - el_pos_g)))
        sh_blend = max(0.020 * h, min(0.055 * h, 0.30 * el_pos_g))

        # Geodesic Voronoi between forearm (elbow..wrist) and hand (palm + held prop):
        # Any vertex whose geodesic path to hand is strictly shorter than to elbow (past the wrist)
        # gets 100% rigid hand.{side} = 1.0, keeping both ends of held weapons completely straight!
        for u in islands[main_island]:
            if not arm_mask[u]:
                continue
            p = u_coords[u]
            gs = g_sh[u]
            if not np.isfinite(gs):
                d1, t1 = seg_dist(p, sh, el)
                d2, t2 = seg_dist(p, el, wr)
                d3, _ = seg_dist(p, wr, ha)
                if d3 <= d2 and d3 <= d1:
                    gs = wr_pos_g + 0.05 * h
                elif d2 <= d1:
                    gs = el_pos_g + t2 * (wr_pos_g - el_pos_g)
                else:
                    gs = t1 * el_pos_g

            # Special case: pemadam-karhutla fire hose loops down from hand.R to right boot/tank!
            if cid == "pemadam-karhutla" and side == "R" and p.z < wr.z - 0.08 * h:
                t_hose = smoothstep((wr.z - 0.08 * h - p.z) / (0.38 * h))
                if p.y > 0.02 * h:
                    t_hose = max(t_hose, smoothstep((p.y - 0.02 * h) / (0.08 * h)))
                weights[u] = {"hand.R": 1.0 - t_hose, "shin.R": t_hose * 0.55, "hips": t_hose * 0.45}
                continue

            # Held-prop rigidity law: MUST be past the elbow (gs > el_pos_g * 0.95) AND clearly protruding
            # outside the forearm/sleeve tube so held weapons stay 100% rigid without ever touching sleeves/back!
            d_ua_tube, _ = seg_dist(p, sh, el)
            d_fa_tube, t_fa_tube = seg_dist(p, el, wr)
            has_prop = (meta.get(f"prop_{side}") is not None)
            if has_prop and gs > el_pos_g * 0.95 and t_fa_tube > 0.60 and d_ua_tube > 0.062 * h and d_fa_tube > 0.054 * h:
                weights[u] = {f"hand.{side}": 1.0}
                continue
            # Guru Matematika wooden ruler extends vertically in front of hand (never touching khaki sleeve!)
            if cid == "guru-matematika" and side == "R" and gs > el_pos_g * 0.85 and p.y < wr.y - 0.015 * h and (p.z > wr.z + 0.025 * h or p.z < wr.z - 0.025 * h or p.y < wr.y - 0.028 * h):
                weights[u] = {"hand.R": 1.0}
                continue
            # Mahasiswi Demo megaphone (R, strictly forward of wrist/fist!) -> 100% rigid!
            if cid == "mahasiswi-demo" and side == "R" and gs > el_pos_g * 0.92 and (p.y < wr.y - 0.020 * h or p.z > wr.z + 0.025 * h):
                weights[u] = {"hand.R": 1.0}
                continue
            # Emak-emak Komplek brown flip-flop sandal held in R fist -> 100% rigid!
            if cid == "emak-emak-komplek" and side == "R" and p.y < wr.y - 0.005 * h and p.x > el.x + 0.02 * h:
                weights[u] = {"hand.R": 1.0}
                continue
            # Anak STM hanging black belt below L hand stays 100% rigid on hand.L!
            if cid == "anak-stm" and side == "L" and p.z < wr.z - 0.01 * h:
                weights[u] = {"hand.L": 1.0}
                continue
            # Anak Punk entire guitar in front of chest is 100% rigid hand.L!
            if cid == "anak-punk" and side == "L" and p.y < b_seg["chest"][0].y - 0.060 * h:
                weights[u] = {"hand.L": 1.0}
                continue

            # Hand & held weapon: everything distal to wrist along geodesic graph OR wrist plane -> 100% rigid hand!
            t_hand = smoothstep((gs - (wr_pos_g - wr_blend)) / (2.0 * wr_blend))
            if np.isfinite(g_ha[u]) and np.isfinite(g_wr[u]) and g_ha[u] < g_wr[u] and gs > el_pos_g + 0.45 * (wr_pos_g - el_pos_g):
                t_hand = max(t_hand, smoothstep((g_wr[u] - g_ha[u] + 0.005 * h) / (0.015 * h)))
            fa_dir_u = (wr - el).normalized() if (wr - el).length > 1e-5 else (ha - wr).normalized()
            along_wr = (p - wr).dot(fa_dir_u)
            if seg_dist(p, wr, ha)[0] < 0.055 * h and along_wr > -0.004 * h and (p - sh).length > 0.12 * h:
                t_hand = max(t_hand, smoothstep((along_wr + 0.004 * h) / max(0.014 * h, wr_blend)))

            if t_hand >= 0.999:
                weights[u] = {f"hand.{side}": 1.0}
                continue

            # Upper arm -> forearm blend across elbow
            t_fore = smoothstep((gs - (el_pos_g - el_blend)) / (2.0 * el_blend))
            # Shoulder/clavicle -> upper arm blend near shoulder root
            t_ua = smoothstep(gs / sh_blend)

            w_hand = t_hand
            w_fore = (1.0 - t_hand) * t_fore
            w_ua = (1.0 - t_hand) * (1.0 - t_fore) * (0.25 + 0.75 * t_ua)
            w_clav = (1.0 - t_hand) * (1.0 - t_fore) * (1.0 - t_ua) * 0.75
            weights[u] = {
                f"shoulder.{side}": w_clav,
                f"upper_arm.{side}": w_ua,
                f"forearm.{side}": w_fore,
                f"hand.{side}": w_hand,
            }

    # 2B. Body Region (Torso, Neck, Head, Clavicle Shoulder Socket, Wings, Tail, Legs)
    body_mask = (region == 0)
    # Partition body into sub-regions via Geodesic Voronoi restricted to body_mask:
    # 0=torso/head, 1=leg_L, 2=leg_R, 3=tail, 4=wing_L, 5=wing_R
    sub_seeds = {0: [], 1: [], 2: [], 3: [], 4: [], 5: []}
    hip_z = b_seg["hips"][0].z
    chest_y = b_seg["chest"][0].y
    hip_y = b_seg["hips"][0].y

    for u in islands[main_island]:
        if not body_mask[u]:
            continue
        p = u_coords[u]
        if has_wings:
            for w_lab, side, sx in ((4, "L", 1.0), (5, "R", -1.0)):
                dw, tw = seg_dist(p, *b_seg[f"wing.{side}"])
                if tw > 0.18 and dw < 0.16 * h and p.y > chest_y + 0.04 * h and sx * p.x > 0.14 * h:
                    sub_seeds[w_lab].append(u)
                    break
            else:
                pass
            if u in sub_seeds[4] or u in sub_seeds[5]:
                continue
        if has_tail:
            dt1, tt1 = seg_dist(p, *b_seg["tail_1"])
            dt2, _ = seg_dist(p, *b_seg["tail_2"])
            if (dt1 < 0.07 * h and tt1 > 0.25) or dt2 < 0.08 * h:
                if p.y > hip_y + 0.10 * h:
                    sub_seeds[3].append(u)
                    continue
        if p.z > hip_z + 0.02 * h:
            sub_seeds[0].append(u)
        elif p.z < hip_z - 0.05 * h:
            d_lL = min(seg_dist(p, *b_seg[bn])[0] for bn in ("thigh.L", "shin.L", "foot.L"))
            d_lR = min(seg_dist(p, *b_seg[bn])[0] for bn in ("thigh.R", "shin.R", "foot.R"))
            if d_lL < d_lR - 0.015 * h and p.x > 0.008 * h:
                sub_seeds[1].append(u)
            elif d_lR < d_lL - 0.015 * h and p.x < -0.008 * h:
                sub_seeds[2].append(u)

    # Compute geodesic distance per active sub-region
    sub_dists = {}
    for k, s in sub_seeds.items():
        if s:
            sub_dists[k] = single_source_dijkstra(adj_list, s, allowed_mask=body_mask)

    hips_p, spine_p = b_seg["hips"]
    _, chest_p = b_seg["spine"]
    _, neck_p = b_seg["chest"]
    _, head_p = b_seg["neck"]

    for u in islands[main_island]:
        if not body_mask[u]:
            continue
        p = u_coords[u]

        # Check wings first (smooth root blend into chest)
        if has_wings:
            d_t = sub_dists[0][u]
            wing_assigned = False
            for w_lab, side in ((4, "L"), (5, "R")):
                if w_lab not in sub_dists:
                    continue
                dw = sub_dists[w_lab][u]
                if dw < d_t + 0.04 * h and p.y > chest_y + 0.02 * h:
                    t_w = smoothstep((d_t - dw + 0.03 * h) / (0.06 * h))
                    if t_w > 0.01:
                        weights[u] = {f"wing.{side}": t_w, "chest": 1.0 - t_w}
                        wing_assigned = True
                        break
            if wing_assigned:
                continue

        # Check tail (smooth hips -> tail_1 -> tail_2)
        if has_tail and 3 in sub_dists:
            d_t = sub_dists[0][u]
            d_tail = sub_dists[3][u]
            d_leg = min(sub_dists[1][u] if 1 in sub_dists else 1e9, sub_dists[2][u] if 2 in sub_dists else 1e9)
            if d_tail < min(d_t, d_leg) + 0.035 * h and p.y > hip_y + 0.06 * h:
                t_in = smoothstep((min(d_t, d_leg) - d_tail + 0.035 * h) / (0.07 * h))
                d1, t1 = seg_dist(p, *b_seg["tail_1"])
                d2, t2 = seg_dist(p, *b_seg["tail_2"])
                if d2 < d1:
                    w_t2 = smoothstep(t2 / 0.35 + 0.4)
                    weights[u] = {"tail_2": t_in * w_t2, "tail_1": t_in * (1.0 - w_t2), "hips": 1.0 - t_in}
                else:
                    w_t1 = smoothstep(t1 / 0.45)
                    weights[u] = {"tail_1": t_in * w_t1, "hips": 1.0 - t_in * w_t1}
                continue

        # Check legs vs torso
        d_lL = sub_dists[1][u] if 1 in sub_dists else 1e9
        d_lR = sub_dists[2][u] if 2 in sub_dists else 1e9
        if p.z < hip_z + 0.03 * h:
            # Blend smoothly from hips down into legs (scaled to thigh length for short-legged beasts!)
            thigh_h = max(0.05 * h, abs(b_seg["thigh.L"][0].z - b_seg["thigh.L"][1].z))
            t_below = smoothstep((hip_z + 0.025 * h - p.z) / min(0.08 * h, thigh_h * 0.65))

            def leg_chain_weights(side):
                th0, kn0 = b_seg[f"thigh.{side}"]
                _, an0 = b_seg[f"shin.{side}"]
                _, to0 = b_seg[f"foot.{side}"]
                # Vertical + segment projection for knee & ankle
                kn_z, an_z = kn0.z, an0.z
                kn_b = max(0.025 * h, 0.24 * abs(th0.z - kn_z))
                an_b = max(0.015 * h, 0.14 * abs(kn_z - an_z))
                t_shin = smoothstep((kn_z + kn_b - p.z) / (2.0 * kn_b))
                t_foot = smoothstep((an_z + an_b - p.z) / (2.0 * an_b))
                return {
                    f"thigh.{side}": (1.0 - t_shin),
                    f"shin.{side}": t_shin * (1.0 - t_foot),
                    f"foot.{side}": t_foot,
                }

            if robe:
                # Smooth L/R blend across the center of robes/dresses/sarongs so cloth drapes cleanly
                w_L_share = smoothstep((p.x + 0.08 * h) / (0.16 * h))
                # Damp leg sway slightly on robes so hems never tear
                lwL = leg_chain_weights("L")
                lwR = leg_chain_weights("R")
                w = {"hips": 1.0 - t_below * 0.85}
                for k, val in lwL.items():
                    w[k] = w.get(k, 0.0) + t_below * 0.85 * w_L_share * val
                for k, val in lwR.items():
                    w[k] = w.get(k, 0.0) + t_below * 0.85 * (1.0 - w_L_share) * val
                weights[u] = w
            else:
                # Geodesic L vs R leg assignment (never jumps across crotch gap!)
                if not (math.isfinite(d_lL) and math.isfinite(d_lR)):
                    diff_lr = 1.0 if p.x >= 0.0 else -1.0
                else:
                    diff_lr = d_lR - d_lL
                # Only blend right at the crotch/pelvis seam
                if p.z > hip_z - 0.06 * h:
                    w_L_share = smoothstep((diff_lr + 0.03 * h) / (0.06 * h))
                else:
                    w_L_share = 1.0 if d_lL <= d_lR else 0.0
                lwL = leg_chain_weights("L")
                lwR = leg_chain_weights("R")
                w = {"hips": 1.0 - t_below}
                if w_L_share > 0.001:
                    for k, val in lwL.items():
                        w[k] = w.get(k, 0.0) + t_below * w_L_share * val
                if 1.0 - w_L_share > 0.001:
                    for k, val in lwR.items():
                        w[k] = w.get(k, 0.0) + t_below * (1.0 - w_L_share) * val
                weights[u] = w
            continue

        # Torso -> Neck -> Head smooth vertical chain
        z = p.z
        # Head / headdress above neck
        if z >= neck_p.z - 0.02 * h:
            # Long back hair (y significantly behind neck) below head base blends softly to chest
            if z < head_p.z + 0.02 * h and p.y > neck_p.y + 0.075 * h and cid in ("kuntilanak", "wewe-gombel", "nyi-roro-kidul", "kuyang", "gembel-lampu-merah", "leak-bali", "sangkuriang"):
                t_hd = smoothstep((z - (neck_p.z - 0.02 * h)) / (0.06 * h))
                weights[u] = {"head": t_hd * 0.5, "neck": t_hd * 0.3, "chest": 1.0 - t_hd * 0.8}
            else:
                t_head = smoothstep((z - neck_p.z) / max(0.045 * h, head_p.z - neck_p.z))
                t_neck = smoothstep((z - (neck_p.z - 0.030 * h)) / (0.050 * h))
                w_head = t_head
                w_neck = (1.0 - t_head) * t_neck
                w_chest = (1.0 - t_head) * (1.0 - t_neck)
                weights[u] = {"chest": w_chest, "neck": w_neck, "head": w_head}
        else:
            # Hips -> Spine -> Chest
            t_sp = smoothstep((z - hips_p.z) / max(0.03 * h, spine_p.z - hips_p.z))
            t_ch = smoothstep((z - spine_p.z) / max(0.03 * h, chest_p.z - spine_p.z))
            w_hips = (1.0 - t_sp)
            w_spine = t_sp * (1.0 - t_ch)
            w_chest = t_ch
            w = {"hips": w_hips, "spine": w_spine, "chest": w_chest}

            # Subtle clavicle blend on upper torso right next to the shoulder socket (deltoid skin)
            for side, sh_pt in (("L", sh_L), ("R", sh_R)):
                d_sh = (p - sh_pt).length
                if d_sh < 0.065 * h and p.y < sh_pt.y + 0.055 * h:
                    t_cl = smoothstep((0.065 * h - d_sh) / (0.045 * h)) * 0.45
                    for k in list(w.keys()):
                        w[k] *= (1.0 - t_cl)
                    w[f"shoulder.{side}"] = w.get(f"shoulder.{side}", 0.0) + t_cl
            weights[u] = w

    # Secondary islands
    for u, bn in secondary_bone.items():
        weights[u] = {bn: 1.0}

    # ---------------- Phase 3: Kinematic-Safe Laplacian Weight Smoothing ----------------
    # Smooth weights gently along mesh edges, NEVER softening rigid hands (hand.L/R == 1.0)
    # and NEVER bleeding arm weights onto non-shoulder torso/wings/legs!
    rigid_hand = np.array([
        (weights[u].get("hand.L", 0.0) >= 0.999 or weights[u].get("hand.R", 0.0) >= 0.999)
        for u in range(n_u)
    ], dtype=bool)

    for _ in range(6):
        new_w = [None] * n_u
        for u in range(n_u):
            if rigid_hand[u] or u in secondary_bone:
                new_w[u] = weights[u]
                continue
            ru = region[u]
            pu = u_coords[u]
            # Check if near shoulder boundary (only place where arm <-> body smoothing is permitted!)
            near_sh = ((pu - sh_L).length < 0.11 * h) or ((pu - sh_R).length < 0.11 * h)
            acc = {k: v * 0.55 for k, v in weights[u].items()}
            nbs = []
            for nb, _ in adj_list[u]:
                if rigid_hand[nb] or nb in secondary_bone:
                    continue
                if region[nb] != ru and not near_sh:
                    continue
                nbs.append(nb)
            if not nbs:
                new_w[u] = weights[u]
                continue
            share = 0.45 / len(nbs)
            for nb in nbs:
                for k, v in weights[nb].items():
                    acc[k] = acc.get(k, 0.0) + v * share
            tot = sum(acc.values())
            if tot > 1e-8:
                new_w[u] = {k: v / tot for k, v in acc.items() if v / tot > 1e-4}
            else:
                new_w[u] = weights[u]
        weights = new_w

    # ---------------- Phase 4: Write Normalized Vertex Groups (Max 4 Influences) ----------------
    for vg in list(body.vertex_groups):
        body.vertex_groups.remove(vg)
    vgroups = {b.name: body.vertex_groups.new(name=b.name) for b in rig.data.bones}

    for v_idx in range(len(body.data.vertices)):
        u = int(vid_to_u[v_idx])
        wmap = weights[u]
        if not wmap:
            wmap = {"hips": 1.0}
        # Top-4 influences normalized to 1.0
        items = sorted(wmap.items(), key=lambda kv: kv[1], reverse=True)[:4]
        tot = sum(val for _, val in items)
        if tot <= 1e-8:
            items = [("hips", 1.0)]
            tot = 1.0
        for name, val in items:
            if name in vgroups and val > 1e-5:
                vgroups[name].add([v_idx], val / tot, "REPLACE")

    # Parent body to rig cleanly with single Armature modifier
    for m in list(body.modifiers):
        if m.type == "ARMATURE":
            body.modifiers.remove(m)
    body.parent = rig
    body.matrix_parent_inverse = Matrix.Identity(4)
    mod = body.modifiers.new("Armature", "ARMATURE")
    mod.object = rig
    mod.use_vertex_groups = True
    mod.use_bone_envelopes = False


def rerig_model(src_path, cid, rig_entry):
    """Import uncut source GLB, normalize & recenter on true torso midline, surgically separate
    any genuine rest-pose hand/prop welds, build full-body rig, and apply geodesic skinning."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.import_scene.gltf(filepath=str(src_path))
    old_rigs = [o for o in bpy.context.scene.objects if o.type == "ARMATURE"]
    meshes = [o for o in bpy.context.scene.objects if o.type == "MESH" and (not old_rigs or o.find_armature() in old_rigs)]
    if not meshes:
        meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
    body = max(meshes, key=lambda o: len(o.data.vertices))

    # Strip old armature & actions while baking mesh world transform in REST pose
    for r in old_rigs:
        r.data.pose_position = "REST"
    bpy.context.view_layer.update()
    mw = body.matrix_world.copy()
    body.parent = None
    body.matrix_world = mw
    for m in list(body.modifiers):
        if m.type == "ARMATURE":
            body.modifiers.remove(m)
    for obj in list(bpy.data.objects):
        if obj != body:
            bpy.data.objects.remove(obj, do_unlink=True)
    for act in list(bpy.data.actions):
        bpy.data.actions.remove(act, do_unlink=True)

    bpy.ops.object.select_all(action="DESELECT")
    body.select_set(True)
    bpy.context.view_layer.objects.active = body
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    body.name = "Body"

    # Surgical rest-pose weld separation BEFORE recentering (uses original rig_entry coords!)
    cut_faces = 0
    if cid in WELD_SPECS:
        cut_faces = separate_welded_contacts(body, WELD_SPECS[cid], rig_entry)

    # Recenter X on true anatomical torso midline and place feet at Z = 0
    cx = rig_entry["torso_x"]
    z0 = rig_entry["z0"]
    body.location = (-cx, 0.0, -z0)
    bpy.ops.object.transform_apply(location=True, rotation=False, scale=False)

    # Build full-body connected armature
    rig = build_armature(rig_entry, recenter_x=True, cid=cid)

    # Compute clean geodesic kinematic-chain skin weights
    compute_geodesic_skin_weights(cid, body, rig, rig_entry)
    return rig, body, cut_faces
