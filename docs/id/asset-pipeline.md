# Pipeline aset

```
Concept Art ──► Rodin MCP ──► Blender MCP ──► Optimasi ──► ThreeNet ──► Build
 (Nano Banana)  (teks→glb 3D)  (rig, animasi)  (pangkas, 1K)  (muat glTF)  (disalin ke output)
```

Semua aset seni dalam game dibuat dengan pipeline ini:

| Aset | Alat | Lokasi |
|---|---|---|
| 42 model petarung | Rodin MCP `Generate3DFromPrompt` (prompt di `tools/rodin/characters.json`) | `assets/source/rodin/*.glb` (tidak di git, 404 MB) |
| Rigging, 15 klip animasi, pemangkasan, optimasi tekstur, render pratinjau | Blender 5.2 tanpa UI lewat `tools/blender/rebuild_characters.py` (`rerig_character.py` + `fighting_anims.py`) | `assets/models/characters/*.glb`, `assets/generated/previews/*.png` |
| 4 figuran penonton (instancing) | Rodin MCP + `tools/blender/process_prop.py` (2,5 ribu segitiga) | `assets/models/crowd/` |
| Concept art, key art, 18 backdrop arena lukis, 4 tekstur tanah, siluet wayang | Rodin MCP `GenerateImageWithNanoBanana2` | `assets/concept`, `assets/ui`, `assets/backdrops`, `assets/textures` |
| 13 suara announcer | Rodin MCP `GenerateVoiceWithElevenLabsV3` | `assets/audio/voice/*.mp3` |
| Musik dan efek suara | Sintesis prosedural di `TarkamArena.Engine.Audio` | dibuat saat runtime |

## Pemrosesan karakter

```bash
python tools/blender/process_all.py            # setiap assets/source/rodin/*.glb yang berubah
python tools/blender/process_all.py --only pesilat --force
```

`process_character.py` berjalan di Blender tanpa UI (`blender -b`):

1. Mengimpor glb Rodin, menggabungkan mesh, menyatukan vertex ganda.
2. Memangkas ke 24.000 segitiga.
3. Menskalakan ke tinggi petarung dari `Roster.cs` (agar model cocok dengan hurtbox), kaki di tanah,
   posisi di tengah.
4. Membuat armature humanoid 15 tulang dari mesh: bahu di 82 % tinggi, tangan di vertex terjauh dari
   garis tengah (cocok untuk T-pose maupun A-pose), lalu skinning dengan bobot otomatis, cadangan
   envelope bila bone-heat gagal.
5. Membuat set klip yang dibutuhkan runtime: `Idle, Walk, Jab, Heavy, Kick, Uppercut, Special, Grab,
   Hit, Block, Jump, KO, Dizzy, Victory`. Pose ditulis untuk T-pose dan dikompensasi dengan kemiringan
   lengan yang terukur.
6. Mengecilkan tekstur ke JPEG 1024 px dan mengekspor glb dengan satu animasi glTF per action, lalu
   merender pratinjau transparan (dipakai sebagai potret di UI). Tambahkan argumen kelima `sheet` untuk
   merender lembar pose dari samping.

Nama klip adalah kontrak dengan `GltfFighterModel`. Petarung tanpa glb memakai `ProceduralFighterModel`.

## Rigging ulang penuh dan validasi ekspor

Rig bone-heat otomatis lama + pemotongan jahitan destruktif dapat melubangi tangan, membengkokkan senjata,
atau meninggalkan lengan yang menempel pada karakter bertolak pinggang. Seluruh 42 petarung kini dibangun
ulang secara bersih dari baseline utuh (`out/character-audit/original-models/`) menggunakan pipeline
rigging geodesik penuh:

- `tools/blender/character_rig_data.json` — landmark 3D terverifikasi (garis tengah torso, klavikula,
  lengan, kaki, ekor/sayap opsional, gaya bertarung, dan metadata properti/gerak) untuk 42 petarung.
- `tools/blender/rerig_character.py` — membangun armature terhubung 20–22 tulang, memisahkan kontak
  pose-dasar yang benar-benar ter-weld secara lokal + menutup lubang + membentuk kepalan solid bila perlu,
  lalu menghitung bobot skinning Voronoi geodesik (tangan dan senjata 100% kaku, transisi sendi mulus).
- `tools/blender/fighting_anims.py` — mensintesis seluruh 15 klip pada 30 FPS (`Idle, Walk, Crouch, Jump,
  Jab, Heavy, Kick, Uppercut, Special, Grab, Hit, Block, KO, Dizzy, Victory`) dalam 6 gaya bertarung
  (`martial`, `brawler`, `agile`, `brute`, `beast`, `mystic`) dengan IK kaki 2-tulang memijak tanah,
  IK lengan bebas-pelintir, protraksi klavikula, stabilisasi kepala, ruang aman properti, serta gerak
  ekor dan sayap.
- `tools/blender/rebuild_characters.py` — skrip batch headless (mendukung `--only id,id`).

Gunakan GLB baseline utuh di `out/character-audit/original-models/` sebagai masukan; jangan memproses
ulang hasil ekspor berulang kali. Dengan Blender 5.2 terpasang:

```bash
blender -b --python-exit-code 1 -P tools/blender/rebuild_characters.py -- --models out/character-audit/original-models --output out/character-audit/rerig-all
blender -b --python-exit-code 1 -P tools/blender/audit_characters.py -- --models out/character-audit/rerig-all --output out/character-audit/rerig-audit --no-capture
dotnet run --project tools/TarkamArena.Tools -- previews out/character-audit/review/idle - out/character-audit/rerig-all idle
dotnet run --project tools/TarkamArena.Tools -- previews out/character-audit/review/heavy - out/character-audit/rerig-all heavy
dotnet run --project tools/TarkamArena.Tools -- previews out/character-audit/review/victory - out/character-audit/rerig-all victory
```

`previews <dir> [id,id|-] [folder model|-] [idle|crouch|jab|heavy|kick|uppercut|special|block|ko|victory]`
merender lewat jalur glTF ThreeNet game sendiri, sehingga yang ditinjau sama dengan yang dilihat pemain.
Seluruh 42 dari 42 petarung (termasuk **genderuwo** dan **tukang-parkir** yang sebelumnya tertahan) lolos
audit Blender maupun tinjauan ThreeNet dan dipromosikan ke `assets/models/characters/`. Lalu capture ulang
potret UI dan audit runtime:

```bash
dotnet run --project tools/TarkamArena.Tools -- previews          # potret transparan -> assets/generated/previews
dotnet run --project tools/TarkamArena.Tools -- characters out/character-audit/engine
```

Perintah `characters` mengambil lima pose setiap petarung melalui model runtime, menolak GLB dengan
kurang dari 15 klip tanpa menyembunyikan masalah lewat model cadangan, dan menulis manifest.
Sembilan petarung DLC prosedural juga diperiksa. Set `TARKAM_ASSETS` ke path absolut folder `assets`
repositori saat memeriksa build pengembangan; build ulang aplikasi sesudahnya untuk memperbarui salinan
aset di samping executable.

## Menambah petarung

1. Tambahkan `CharacterDefinition` di `Roster.cs` (di akhir; id dipakai sebagai kunci data simpanan).
2. Tambahkan prompt di `tools/rodin/characters.json`, buat modelnya dengan Rodin MCP, simpan sebagai
   `assets/source/rodin/<id>.glb`.
3. `python tools/blender/process_all.py --only <id>`.
4. `dotnet run --project tools/TarkamArena.Tools -- docs` untuk memperbarui dokumentasi petarung.

## Arena

Sebuah arena adalah `StageDefinition` di `Stages.cs` ditambah `assets/backdrops/<id>.jpg` (lukisan 21:9).
`StageBuilder` menambahkan pencahayaan, tekstur tanah, dan properti set. Lingkungan buatan yang
diekspor dari Blender sebagai `assets/models/stages/<id>.glb` menggantikan set prosedural bila ada.
