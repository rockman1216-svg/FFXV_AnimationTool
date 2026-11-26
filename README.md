# FFXV Standalone Animation Converter — Source & Developer Package

Self-contained, **pure Python standard library** source distribution for the Final Fantasy XV bidirectional animation converter (**`.ani` / `.pka` ↔ `.glb`**), bundled alongside a prebuilt `FFXV_Ani_Converter.exe` and the reproducible PyInstaller build scripts.

---

## Contents

```text
source/
├── FFXV_Ani_Converter.exe       # Prebuilt standalone Windows GUI executable
├── FFXV_Ani_Converter.spec      # PyInstaller one-file windowed build specification
├── build_ani_gui_exe.ps1        # Clean isolated-venv (.build_venv_ani) EXE builder
├── standalone_ani_gui.py        # Tkinter dark-themed bidirectional desktop GUI
├── assets/
│   ├── __init__.py              # Shared coverage/alignment primitives
│   ├── ani_cross_build.py       # Luminous .amdl/.ani/.pka <-> glTF 2.0 .glb codecs & CLI
│   ├── gmdl_to_gltf.py          # .gmdl.gfxbin mesh parser & glTF 2.0 writer/validator
│   ├── license_guardrails.py    # Square Enix FFXV licensed-content metadata/warnings
│   └── msgpack_lite.py          # MessagePack-lite reader for .gmdl.gfxbin
├── LICENSE                      # GNU General Public License v3.0 (GPLv3)
└── README.md                    # This file
```

No external Python packages are required to run from source (Python 3.10+ with `tkinter` included in standard Windows Python installers). Noesis and game binaries are never bundled.

---

## Supported FFXV Builds & Codecs

- **Episode Duscae (PS4):** `.amdl` v0.63 + `.ani` v0.61 (loose or inside `.pka` packages)
- **Platinum Demo (PS4):** `.amdl` v0.63 + `.ani` v0.66 (loose or inside `.pka` packages)
- **Retail PC (Windows):** `.amdl` v0.67 + `.ani` v0.67 (loose, `.pka`, and compiled from `.glb`)

### Technical Highlights

- **`.ani` / `.pka` → `.glb` (+ Optional Retail PC `.ani`):**
  - Parses `LmPoseData` local bind poses and `LmSkeletalAnimInfo` (`modelSpaceBoneRotations` + `inverseBindMatrices`) including Retail PC multi-tier skeletons (`boneCountFullSkeleton > boneCount`).
  - Preserves `mask[1]` constant parts natively inside `constantData` with shared per-raw-type `unpackConstants`.
  - Exports skeleton-only `.glb` or self-contained skinned `.glb` (auto-reading companion `.gpubin`) that passes structural glTF 2.0 validation and clean LBS deformation.
- **`.glb` → Retail PC `v0.67` `.ani`:**
  - Clean-room stdlib glTF 2.0 binary `.glb` reader supporting node TRS & `matrix` decomposition, `byteStride`/normalized/sparse accessors, and `LINEAR` (SLERP/LERP), `STEP`, and `CUBICSPLINE` interpolation.
  - Resamples onto a uniform FFXV frame grid (default `30.0 FPS`, configurable) with strict quaternion hemisphere continuity (`dot(q_prev, q_curr) >= 0`).
  - Rebases glTF skin-space transforms back into target PC `.amdl` `LmPoseData` space, classifies unchanged (omitted) vs. static offset (`mask[1]` `constantData`) vs. animated (`mask[0]` cache parts with `Quat_48` / `Vector3_48` / `Scale_XSI_GS_Data`), enforces Frame 0 / 16-frame chunk boundaries / final-frame `frameCount % 16` nibbles / `seedFrame` / `0xFF` alignment, and self-verifies every output clip.
  - Supports both clean donor-free `v0.67` header synthesis and optional donor Retail PC `.ani` inheritance (triggers, `customUserData`, flags).

---

## Running from Source

### 1. Desktop GUI

```powershell
python standalone_ani_gui.py
```

Headless import & codec smoke test:

```powershell
python standalone_ani_gui.py --self-test
```

### 2. Command-Line Interface (`assets/ani_cross_build.py`)

**`.ani` → Retail PC `.ani` (+ optional `.glb` / skinned `.glb`):**

```powershell
# Single clip retarget + preview .glb
python assets\ani_cross_build.py `
  --ani path\to\clip.ani `
  --src-amdl path\to\ps4_nh16.amdl `
  --dst-amdl path\to\pc_nh16.amdl `
  --out out\clip_pc.ani `
  --glb out\clip_pc.glb

# Batch folder retarget
python assets\ani_cross_build.py `
  --batch-dir path\to\ps4_clips `
  --src-amdl path\to\ps4_nh16.amdl `
  --dst-amdl path\to\pc_nh16.amdl `
  --out-dir out\pc_clips `
  --glb-dir out\pc_glbs
```

**`.glb` → Retail PC `v0.67` `.ani` (single file or batch folder):**

```powershell
# Single .glb -> Retail PC .ani (donor-free, 30 FPS)
python assets\ani_cross_build.py --glb-to-ani `
  --glb path\to\anim.glb `
  --dst-amdl path\to\pc_nh16.amdl `
  --out out\anim.ani `
  --fps 30.0

# Single .glb -> Retail PC .ani with optional donor + round-trip preview .glb
python assets\ani_cross_build.py --glb-to-ani `
  --glb path\to\anim.glb `
  --dst-amdl path\to\pc_nh16.amdl `
  --donor path\to\donor_pc.ani `
  --out out\anim.ani `
  --preview-glb out\anim_preview.glb

# Batch folder of .glb files -> Retail PC .ani
python assets\ani_cross_build.py --glb-to-ani `
  --batch-dir path\to\glb_folder `
  --dst-amdl path\to\pc_nh16.amdl `
  --out-dir out\pc_ani_folder
```

---

## Rebuilding `FFXV_Ani_Converter.exe`

Run the included PowerShell build script inside this `source\` folder:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_ani_gui_exe.ps1
```

What `build_ani_gui_exe.ps1` does:
1. Locates a clean standalone CPython 3.10+ interpreter (explicitly avoiding bloated `miniconda3` base environments that can hang on `import PyInstaller`).
2. Creates or reuses an isolated `.build_venv_ani\` virtual environment containing only stdlib + PyInstaller.
3. Builds `dist\FFXV_Ani_Converter.exe` (`--onefile --windowed --clean --noconfirm`) using `FFXV_Ani_Converter.spec`.
4. Smoke-tests the built `.exe` headlessly with `--self-test` and confirms exit code `0`.

You can pass a specific Python interpreter via `-PythonExe C:\Path\To\python.exe`.

---

## Direct Noesis Integration

Noesis is **not** bundled. Download it from Rich Whitehouse's official page:

**https://www.richwhitehouse.com/index.php?content=inc_projects.php&showproject=91**

- Point Section 2 of the GUI to `Noesis64.exe` or `Noesis.exe` (or click **Auto-Scan**). Settings persist in `%APPDATA%\FFXVAniToGLB\config.json`.
- Press **`F6`** in Noesis to toggle the skeleton overlay when inspecting skeleton-only `.glb` clips, or pair a `.gmdl.gfxbin` + `.gpubin` mesh for an instant skinned preview.
- In **`.glb -> Retail PC .ani`** mode, double-clicking a row or clicking **Preview in Noesis** previews either the round-tripped `.glb` (if enabled) or the source `.glb` directly.

---

## License

This software is free software licensed under the **GNU General Public License v3.0 (GPLv3)** — see [LICENSE](LICENSE) for the full text.

Exported assets derived from Square Enix's *Final Fantasy XV* require legal ownership of the game and are strictly for personal, non-commercial use.

---

## AI Credits / Development Acknowledgments

Thanks to the Exineris group for Reverse Engineering the FFXV files 
Kizari, Alex Cup, Sai and the others couldn't do this without them.

This standalone converter, reverse-engineered Luminous Engine codec pipeline, and packaging were developed with assistance from:

- **GLM 5.3 / 5.4**
- **Claude Opus 5.5**
- **Gemini Neon**
- **Gemini Carbon**
