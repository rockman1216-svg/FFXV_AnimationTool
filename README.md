# FFXV Standalone Animation Converter — Source & Developer Package

Self-contained, **pure Python standard library** source distribution for the *Final Fantasy XV* bidirectional animation converter (**`.ani` / `.pka` ↔ `.glb`**), bundled alongside a prebuilt `FFXV_Ani_Converter.exe` and reproducible PyInstaller build scripts.

---

## Package Contents

```text
source/
├── FFXV_Ani_Converter.exe       # Prebuilt standalone Windows 64-bit GUI executable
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
└── README.md                    # This developer & user guide
```

> **Zero External Runtime Dependencies:** Requires only Python 3.10+ with standard `tkinter` (included in official Windows Python installers). Neither Noesis nor any *Final Fantasy XV* game assets are bundled.

---

## Supported FFXV Builds

| Build | Platform | Skeleton (`.amdl`) | Animation (`.ani` / `.pka`) | Support |
| :--- | :--- | :--- | :--- | :--- |
| **Episode Duscae** | PS4 | v0.63 | v0.61 (loose & `.pka`) | Read, `.glb` export, retarget to PC |
| **Platinum Demo** | PS4 | v0.63 | v0.66 (loose & `.pka`) | Read, `.glb` export, retarget to PC |
| **Retail PC** | Windows | v0.67 | v0.67 (loose & `.pka`) | Read, `.glb` export, compile from `.glb` |

Build profiles are auto-detected from binary headers, with an optional manual override in both the GUI and CLI.

---

## Technical Architecture & Codec Details

### `.ani` / `.pka` → `.glb` (+ Optional Retail PC `.ani`)
- **True Bind-Pose Extraction:** Parses `LmPoseData` local bind poses alongside `LmSkeletalAnimInfo` (`modelSpaceBoneRotations` and `inverseBindMatrices`), including Retail PC multi-tier skeletons (`boneCountFullSkeleton > boneCount`).
- **Native Constant-Part Preservation:** Preserves `mask[1]` constant parts inside `constantData` with shared per-raw-type `unpackConstants`.
- **Self-Contained Skinned Previews:** Exports skeleton-only `.glb` files or full skinned `.glb` previews (auto-reading companion `.gpubin` buffers and sparse `.gmdl` bone-ID tables) that pass structural glTF 2.0 validation and LBS deformation checks.

### `.glb` → Retail PC `v0.67` `.ani`
- **Clean-Room glTF 2.0 Reader:** Pure-stdlib binary `.glb` parser supporting node TRS and `matrix` decomposition, `byteStride` / normalized / sparse accessors, and `LINEAR` (SLERP/LERP), `STEP`, and `CUBICSPLINE` interpolation.
- **Uniform Resampling & Continuity:** Resamples onto a uniform FFXV frame grid (default `30.0 FPS`, configurable) with strict quaternion hemisphere continuity (`dot(q_prev, q_curr) >= 0`).
- **Retail Binary Encoding:**
  - Rebases glTF skin-space transforms back into target PC `.amdl` `LmPoseData` space.
  - Encodes retail `LmPackedQuat<48,short,3,1>` (`scale = 2 / 32767`, `offset = 1.0`) and engine `seedFrame` + `frames[f]` next-key timelines.
  - Encodes static non-bind tracks as sparse chunk-boundary keys in `mask[0]` by default so both Retail PC FFXV and Noesis evaluate static poses identically (`use_constant_parts=True` remains available in Python for `mask[1]` `constantData` packing).
  - Enforces Frame 0 presence, 16-frame chunk boundaries, final-frame `frameCount % 16` nibbles, > 255-part `onOffBits` run splitting, 4-byte section alignment, `0xFF` padding, and post-write self-verification.
- **Donor-Free or Donor-Assisted Headers:** Synthesizes clean Retail PC `v0.67` headers with no donor required, or optionally inherits `customUserData`, flags, and duration-clamped event triggers from a Retail PC donor `.ani`.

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

### 2. Command-Line Interface (`assets\ani_cross_build.py`)

**`.ani` → Retail PC `.ani` (+ optional `.glb` preview):**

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

Run the included PowerShell build script inside this `source\` directory:

```powershell
powershell -ExecutionPolicy Bypass -File .\build_ani_gui_exe.ps1
```

You can target a specific Python interpreter via `-PythonExe C:\Path\To\python.exe`.

**What `build_ani_gui_exe.ps1` does:**
1. Locates a clean standalone CPython 3.10+ interpreter (avoiding bloated Conda `base` environments that can hang during `import PyInstaller`).
2. Creates or reuses an isolated `.build_venv_ani\` virtual environment containing only the standard library and PyInstaller.
3. Builds `dist\FFXV_Ani_Converter.exe` (`--onefile --windowed --clean --noconfirm`) using `FFXV_Ani_Converter.spec`.
4. Smoke-tests the generated executable headlessly via `FFXV_Ani_Converter.exe --self-test` and verifies exit code `0`.

---

## Direct Noesis Integration

Noesis is **not** bundled with this package. Download it from Rich Whitehouse's official page:

**https://www.richwhitehouse.com/index.php?content=inc_projects.php&showproject=91**

- Point **Section 2 — Direct Noesis Launcher** to `Noesis64.exe` or `Noesis.exe` (or click **Auto-Scan**). Your path persists in `%APPDATA%\FFXVAniToGLB\config.json`.
- Press **`F6`** in Noesis to toggle the skeleton overlay when inspecting skeleton-only `.glb` previews, or supply a `.gmdl.gfxbin` + `.gpubin` mesh for a self-contained skinned preview.
- In **`.glb -> Retail PC .ani`** mode, double-clicking a row or clicking **Preview in Noesis** launches either the round-tripped `.glb` preview (if enabled) or the source `.glb` directly.

### Previewing Compiled `.ani` Files Directly in Noesis (Required Folder Tree)

Noesis does not ask for a skeleton when loading an FFXV `.ani` file—instead, it walks up parent directories looking for the character's extracted `.amdl`. To make sure compiled `.ani` files load reliably in Noesis:

1. **Extract the character's Retail PC `.amdl`** into its character root folder (e.g., `nh16\nh16.amdl` or `nh00\nh00.amdl`).
2. **Save or copy compiled `.ani` files into `anim\clip\`** inside that same character tree:

```text
<character_folder>\
├── nh16.amdl                   # Extracted Retail PC skeleton (required)
├── model_000\
│   └── nh16_000.gmdl.gfxbin    # Extracted character model (+ companion .gpubin)
└── anim\
    └── clip\
        └── your_animation.ani  # Place compiled .ani files here
```

3. **Apply in Noesis:**
   - Open `<char>_000.gmdl.gfxbin` in Noesis first.
   - Drag your compiled `.ani` from `anim\clip\` onto the 3D viewport (or load it via `-loadanim`).
   - When Noesis asks *"Would you like to open this file as a new model, rather than apply it to the preview scene?"*, click **No**.

> **Important:** Saving a compiled `.ani` outside a folder tree containing the extracted `<char>.amdl` (such as on your Desktop or in a standalone output folder) causes Noesis to silently skip the animation even though the `.ani` file is valid.

---

## Using Converted `.ani` Files In-Game

To test compiled Retail PC `.ani` files inside *Final Fantasy XV Windows Edition*, repack them into the appropriate `.earc` archive using **Flagrum** or your preferred FFXV archive tool at the target character's animation path.

---

## Troubleshooting

- **Noesis ignores my compiled `.ani`:** Confirm `<char>.amdl` is extracted in a parent folder above the `.ani` (ideally `<char>\anim\clip\`) and click **No** on the drag-and-drop prompt.
- **Noesis viewport looks empty on a `.glb`:** Press **`F6`** to toggle the skeleton overlay, or re-export with a `.gmdl.gfxbin` mesh selected to generate a skinned `.glb`.
- **PyInstaller stalls during `.exe` build:** Pass a clean standalone CPython 3.10+ path with `-PythonExe` instead of a heavily populated Conda `base` environment.

---

## License

This software is free and open-source software licensed under the **GNU General Public License v3.0 (GPLv3)** — see [LICENSE](LICENSE) for the full text.

Exported assets derived from Square Enix's *Final Fantasy XV* require legal ownership of the game and are strictly for personal, non-commercial use.

---

## Credits & AI Development Disclosure

- **Rich Whitehouse** for Noesis.
- **Kizari** and the **Flagrum** / **FFXVTemplates** / FFXV modding community for Luminous Engine format documentation.

**AI Development Disclosure:** This standalone converter, reverse-engineered Luminous Engine codec pipeline, GUI, build scripts, and documentation were developed with assistance from:
- **GLM 5.3 / 5.4**
- **Claude Opus 5.5**
- **Gemini Neon**
- **Gemini Carbon**