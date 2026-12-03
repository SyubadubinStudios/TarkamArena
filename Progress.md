# Progress — development tracking / Pelacakan pengembangan

*Dibuat oleh Ariana Mischa Fadhila dari Syubadubin Studios.*

## 2026-12-03 — v0.2.3

### Done / Selesai

- **Full-body re-rig & lifelike animations (42/42) / Rigging ulang penuh & animasi lebih hidup (42/42)**:
  Re-rigged all 42 Rodin fighter models cleanly from the intact uncut baseline (`out/character-audit/original-models/*.glb`)
  using the new geodesic full-body rigging pipeline (`tools/blender/rerig_character.py`, `tools/blender/character_rig_data.json`,
  `tools/blender/fighting_anims.py`, `tools/blender/rebuild_characters.py`). Every fighter now ships a connected 20–22 bone
  armature (hips, spine, chest, neck, head, clavicles, upper arms, forearms, rigid hands, thighs, shins, feet, plus tails on
  `bekantan`/`komodo`/`harimau-sumatra` and wings on `baphomet`/`cenderawasih`), kinematic-chain geodesic Voronoi skinning
  with 100% rigid hands and held weapons, and localized rest-pose weld separation + fist grafting only on genuinely fused contacts.
  All 42/42 fighters — including previously stuck **genderuwo** and **tukang-parkir** — pass Blender `audit_characters.py`
  with 0 errors and runtime ThreeNet inspection across Idle, Heavy, and Victory.
  Seluruh 42 model petarung hasil Rodin di-rig ulang dari baseline utuh menggunakan pipeline skinning geodesik penuh dan
  animasi baru bergaya bertarung; 42/42 lolos audit Blender & ThreeNet termasuk `genderuwo` dan `tukang-parkir`.
- **15 fighting-game animation clips (30 FPS) / 15 klip animasi pertarungan (30 FPS)**:
  Regenerated all 15 clips (`Idle, Walk, Crouch, Jump, Jab, Heavy, Kick, Uppercut, Special, Grab, Hit, Block, KO, Dizzy, Victory`)
  across six distinct combat styles (`martial`, `brawler`, `agile`, `brute`, `beast`, `mystic`) with grounded 2-bone leg IK,
  twist-free parallel-transport arm IK, clavicle protraction, spine counter-rotation, head gaze stabilization, prop-aware
  guard clearance, floating/hopping locomotion, and secondary wing/tail motion.
- **Engine (`GltfFighterModel`)**: plays authored `FighterClip.Crouch` natively without root `scaleY = 0.8f` squash (falling
  back to `Block` + squash only on procedural or legacy 14-clip models).
- **Assets & Audit**: all 42 UI portraits (`assets/generated/previews/*.png`) and character review sheets
  (`docs/screenshots/characters/`) regenerated through ThreeNet; `TarkamArena.Tools -- characters` validates all 15 clips.

## 2026-10-19 — v0.2.2

### Done / Selesai

- **Hands / Tangan**: 40 of the 42 authored fighters now fight with free arms and closed fists.
  The arm repair (`repair_character_arms.py`, reviewed landmarks) re-binds the arms; the new
  `cut_arm_seams.py` then frees the welded Rodin surface where hands rested on hips or thighs,
  without damaging props, hair or faces. Reviewed in idle, heavy and victory through the runtime.
  40 dari 42 petarung kini bertarung dengan lengan bebas dan tangan mengepal.
- **Kept on the original model / Tetap model asli**: genderuwo (hand landmarks do not match the
  hand geometry, so the claws float) and tukang-parkir (vest lifts with the arms in Victory).
- **Procedural fallback fighters** get a proper fist (palm, knuckles, thumb).
- **Tools**: `previews [dir] [ids|-] [models|-] [pose]` renders transparent UI portraits through the
  game's glTF path (black/white difference matting, auto-fit framing); the `characters` audit command;
  `signatures` now uses a fresh offscreen renderer per scene (reused scene handles mixed resources).
- **Assets**: all 42 UI portraits re-rendered; all README/docs screenshots retaken (app tour,
  signature moves, arenas); announcer voice lines restored.

## 2026-10-18 — v0.2.0

### Done / Selesai

- **Signature moves / Jurus pamungkas**: every fighter has three signature moves of their own
  (`↓↘→+S`, `↓↙←+S`, `↓↓+S`) paid for with the new Jurus meter (costs 250/400/700). Nine kinds:
  summoned spirits and creatures, crowd charges (protesters, ojol convoys, arisan moms, sound trucks),
  giant weapons (including Jaka Tarub's pacul), weather strikes (lightning, fire rain, water bombs),
  lift & slam, tornadoes, barrages, quakes and waves. 126 hand-authored moves for the 42 main fighters,
  themed fallbacks for DLC and creator fighters.
  Setiap petarung punya tiga jurus pamungkas sendiri dengan meter Jurus baru dan sembilan jenis efek.
- **Simulation**: signature effects live in `MatchState.Summons` (fixed-size, rolls back with the
  match); super freeze, invulnerable wind-up, super cancel from normals; meter gain on hit, on being
  hit and on parry; Training refills the meter. Step stays allocation-free.
- **AI**: the CPU performs the motions and spends its meter (more often on harder levels).
- **VFX**: `SignatureRenderer` builds a rig per fighter and signature from primitives (ghosts,
  flying heads, birds, beasts, protesters with placards, ojol bikes, sound trucks, carts, poles,
  blades, the pacul, storm clouds and bolts, lift rings, wind funnels, quake shards, wave walls,
  sound rings) with a themed particle emitter each; super flash dims the arena; shockwaves, shake and
  camera punch on impacts; per-kind sounds.
- **HUD**: Jurus meter with cost diamonds and shimmer; full-width cut-in banner in the move's colours
  with the fighter portrait, kind and input; move list in character select and the pause menu.
- **UI/UX pass** (commit 1c06e63): animated title and menus, spanduk banner-wipe transitions, VS
  loading card with Rodin 2D art, battle HUD with portrait plates, brush callouts, letterbox,
  vignette, KO slow motion, more VFX (counter sparks, shockwaves, aura, projectile trails).
- **Tools**: `signatures <dir> [ids]` renders one offscreen frame per signature (used for the docs);
  the app takes `--fight --jurus --fighters a,b` for a CPU signature demo.
- **Quality**: 65 automated tests passing (new: every signature of every fighter deals damage, meter
  cost, input slots, determinism, CPU usage, meter gain).
- **Docs**: signature section in the EN/ID gameplay guides with screenshots; every fighter page lists
  its three signatures.
- **Living arenas / Arena yang hidup**: new Rodin ground textures for the arenas that had plain floors
  (jungle floor, burnt peat, Bromo volcanic sand, beach sand, Borobudur andesite slabs, courtroom
  parquet); 46 decor models placed per arena by `StageDressing` — 22 from Rodin (trees, bushes, ferns,
  rocks, rice, carts, scooters, jukung, ponies, guardian lions, Buddhas, penjor, ondel-ondel, reog mask,
  sound truck…) and 24 modelled procedurally in Blender via MCP once the Rodin credits ran out (fire
  truck, water cannon, jeep, ontel, colonial lamps, gubuk, scarecrow, hornbill totem, sesajen, canang,
  bale kulkul, sasando, judges' bench, Garuda, frangipani…); instanced ground clutter; wind sway with gusts for trees,
  bushes, grass, flags and umbul-umbul; chasing string lights and flickering lamps; speaker cabinets that
  rattle on the beat; more locals in the peatland and courtroom.
  Lantai bertekstur baru, dekor dari Rodin, vegetasi bergoyang kena angin, lampu kelap-kelip, speaker bergetar.
- **Kampung Ambon** houses replaced by three colourful kampung-house models (porches, shutters,
  laundry, plants) built in Blender via MCP; each arena's signature decor moved into the fight camera's view.
- **Screenshot tour** waits for the arena to be live (GPU-independent) and adds the signature cut-in,
  its effect and the pause-menu move list; all docs screenshots retaken. `TARKAM_TRACE=1` logs load timings.

### Known issues / Masalah yang diketahui (v0.2.0)

- On a busy or integrated GPU (or while the window is covered) the first frames of an arena can take
  tens of seconds (pipeline and texture warm-up); the VS card stays up until the arena is ready.
- Signature props and summons are primitive rigs, not authored models yet.

## 2026-10-18 — v0.1.0

### Done / Selesai

- **Solution**: 7 projects + tools + tests on .NET 10 (`TarkamArena.slnx`), central package management.
- **Simulation (Core)**: fixed-point `MatchSimulation` with full combat system, projectiles, hazards,
  crowd meter, rounds, finisher window, mercy, tag battle and FFA. Zero-allocation step (tested).
- **Content**: 51 fighters, 18 arenas (7 added on request: Sound Horeg carnival, Riau peatland,
  Ponorogo square, Pengerupukan night, Protest avenue, Under the flyover, Courtroom), new NPC roles,
  arena events and music styles; `solution-design.md` updated.
- **AI**: `CpuBrain` with four difficulties (combo, anti-air, block/parry, finisher execution).
- **Modes**: Story (9 chapters), Tournament bracket, Survival, Training, Custom.
- **Progression**: XP/levels/coins, 42 achievements, unlockables, secret legends, Elo tiers, creator.
- **Assets** (Rodin MCP + Blender): 42 fighter glTFs (rigged, 14 clips, 24k tris, 1K textures),
  4 instanced crowd extras, 18 painted backdrops, 4 ground textures, key art, wayang silhouettes,
  13 announcer lines; headless Blender pipeline scripts (`tools/blender`).
- **Engine**: ThreeNet presenter, stage builder, crowd instancing, BepuPhysics props & debris,
  particles, volumetric rage fire, weather, camera director, procedural music & SFX, input mapper.
- **App**: Avalonia 12 — title, main menu, mode/character/stage select, fight HUD, pause, results,
  story, tournament, survival, online, creator (live 3D), collection, settings, credits.
- **Online**: rollback netcode (tested with latency + 20 % loss and real UDP), LAN handshake,
  SignalR server with matchmaking, Elo, leaderboard, clans; PostgreSQL or SQLite.
- **Persistence**: SQLite profile/settings/match history.
- **Quality**: 58 automated tests passing (simulation, determinism, rollback, UDP, content,
  localisation, progression, physics, persistence, audio).
- **Packaging**: Inno Setup, MSIX, AppImage/deb/rpm, dmg scripts; CI and release workflows.
- **Docs**: bilingual README and docs, generated roster/arena pages, screenshots from the real build.

### Known issues / Masalah yang diketahui

- Attack animations are shared across fighters (one clip set); signature moves reuse a generic
  wind-up clip, and the summoned props are built from primitives rather than authored models.
- Costumes and poses are unlockable but not yet visible in matches.
- The DLC fighters and creator fighters use the procedural body (no Rodin model yet).
- ThreeNet 0.12 `CreateCapsuleGeometry` shades inverted; the engine builds its own capsule mesh.
- Ranked play needs a reachable UDP port on one peer (no NAT punch-through yet).
- Builds are unsigned (SmartScreen / Gatekeeper warnings).

### Next / Berikutnya

See [PLAN.md](PLAN.md) milestone 0.2.
