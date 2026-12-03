"""Batch re-rig & re-animate Rodin fighters from uncut baseline GLBs.

Usage:
    blender -b --python-exit-code 1 -P tools/blender/rebuild_characters.py -- \
        --models out/character-audit/original-models \
        --output out/character-audit/rerig-v1 \
        [--only pesilat,orang-utan,...] [--captures out/character-audit/rerig-v1-caps]
"""
import argparse
import sys
from pathlib import Path

import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rerig_character import ROOT, load_rig_data, rerig_model
from fighting_anims import generate_all_animations


def render_pose_strip(rig, body, height, cid, cap_dir):
    """Render key animation poses (front 3/4 and profile) for fast visual inspection."""
    scene = bpy.context.scene
    scene.render.engine = "BLENDER_WORKBENCH"
    scene.render.resolution_x = 300
    scene.render.resolution_y = 360
    scene.render.resolution_percentage = 100
    scene.render.image_settings.file_format = "PNG"
    scene.render.film_transparent = False
    sh = scene.display.shading
    sh.light = "STUDIO"
    sh.color_type = "TEXTURE"
    sh.show_shadows = True
    sh.show_cavity = True
    sh.cavity_type = "BOTH"
    sh.background_type = "WORLD"
    if scene.world is None:
        scene.world = bpy.data.worlds.new("ReviewWorld")
    scene.world.color = (0.06, 0.08, 0.12)

    cam_d = bpy.data.cameras.new("ReviewCam")
    cam_d.type = "PERSP"
    cam_d.lens = 58
    cam = bpy.data.objects.new("ReviewCam", cam_d)
    scene.collection.objects.link(cam)
    scene.camera = cam

    rig.data.pose_position = "POSE"
    for tr in rig.animation_data.nla_tracks:
        tr.mute = True

    # (label, clip, frame, cam_vec_mult)
    shots = [
        ("idle",     "Idle",     0,  (0.75, -2.55, 0.56)),
        ("jab",      "Jab",      4,  (2.45, -0.35, 0.56)),
        ("heavy",    "Heavy",    10, (1.95, -1.75, 0.55)),
        ("kick",     "Kick",     7,  (2.55, -0.25, 0.55)),
        ("uppercut", "Uppercut", 8,  (2.15, -1.55, 0.62)),
        ("crouch",   "Crouch",   10, (1.75, -1.95, 0.44)),
        ("block",    "Block",    5,  (1.20, -2.30, 0.52)),
        ("special",  "Special",  13, (1.55, -2.20, 0.55)),
        ("ko",       "KO",       26, (2.75, -0.40, 0.42)),
        ("victory",  "Victory",  21, (0.65, -2.65, 0.58)),
    ]
    target = Vector((0.0, 0.0, 0.50 * height))
    for label, clip_name, fr, cvec in shots:
        act = bpy.data.actions.get(clip_name)
        if not act:
            continue
        rig.animation_data.action = act
        if act.slots:
            rig.animation_data.action_slot = act.slots[0]
        scene.frame_set(fr)
        bpy.context.view_layer.update()
        cam.location = Vector((cvec[0] * height, cvec[1] * height, cvec[2] * height))
        tgt = Vector((0.0, 0.25 * height if label == "ko" else 0.0, (0.28 if label == "ko" else 0.50) * height))
        cam.rotation_euler = (tgt - cam.location).to_track_quat("-Z", "Y").to_euler()
        scene.render.filepath = str(cap_dir / f"{cid}_{label}.png")
        bpy.ops.render.render(write_still=True)

    rig.animation_data.action = None
    bpy.data.objects.remove(cam, do_unlink=True)
    bpy.data.cameras.remove(cam_d, do_unlink=True)


def process_one(src_path, dst_path, rig_entry, cap_dir=None):
    cid = src_path.stem
    rig, body, cut_faces = rerig_model(src_path, cid, rig_entry)
    clips = generate_all_animations(rig, rig_entry)

    # Export clean GLB
    bpy.ops.object.select_all(action="DESELECT")
    rig.select_set(True)
    body.select_set(True)
    bpy.context.view_layer.objects.active = rig
    bpy.ops.export_scene.gltf(
        filepath=str(dst_path),
        export_format="GLB",
        use_selection=True,
        export_animations=True,
        export_animation_mode="ACTIONS",
        export_skins=True,
        export_yup=True,
        export_apply=False,
        export_image_format="AUTO",
    )
    print(f"[rebuild] {cid:22s} bones={len(rig.data.bones):2d} cut={cut_faces:3d} clips={len(clips)} -> {dst_path.name}", flush=True)

    if cap_dir is not None:
        render_pose_strip(rig, body, rig_entry["height"], cid, cap_dir)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", type=Path, default=ROOT / "out/character-audit/original-models")
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--only", default="")
    ap.add_argument("--captures", type=Path, default=None)
    args = ap.parse_args(sys.argv[sys.argv.index("--") + 1:])

    source = (ROOT / args.models).resolve()
    output = (ROOT / args.output).resolve()
    if source == output:
        raise SystemExit("Refusing to overwrite source directory; choose a separate staging output.")
    output.mkdir(parents=True, exist_ok=True)
    cap_dir = (ROOT / args.captures).resolve() if args.captures else None
    if cap_dir:
        cap_dir.mkdir(parents=True, exist_ok=True)

    rig_data = load_rig_data()
    only = {s.strip() for s in args.only.split(",") if s.strip()}
    for path in sorted(source.glob("*.glb")):
        if only and path.stem not in only:
            continue
        if path.stem not in rig_data:
            print(f"[rebuild] SKIP unknown {path.stem}", flush=True)
            continue
        process_one(path, output / path.name, rig_data[path.stem], cap_dir)
    print("REBUILD_ALL_DONE", flush=True)


if __name__ == "__main__":
    main()
