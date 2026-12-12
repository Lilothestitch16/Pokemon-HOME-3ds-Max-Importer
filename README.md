# Pokémon HOME .unity3d → 3ds Max importer  (3ds Max 2011 … 2020, and newer)

Files (keep together in one folder):
- `HOME_Unity3D_Importer.ms`  – the importer + UI (pure MAXScript, builds the scene natively)
- `home_unity_convert.py`     – converter run by an external Python 3 (reads the bundles, writes a neutral scene file + textures)

## Why two parts?
3ds Max 2011-2013 have no Python, 2014-2020 only Python 2.7 (UnityPy needs Python 3).
So Python 3 runs *outside* Max; the .ms only needs MAXScript features available since 2011.

## Setup (once)
1. Install Python 3.9+ (python.org), Windows, "Add to PATH" ticked.
2. In Max: *MAXScript > Run Script* → `HOME_Unity3D_Importer.ms`.
3. Section 0: leave `python` or browse to python.exe, press **Install UnityPy**, then **Test**.

## Use
The importer is a floater: sections are collapsible and the window can be resized and scrolled.

Add the model bundle (e.g. `pm0001_00_00.unity3d`). Dependency bundles (meshes/textures) are found by
file name next to the model or in the *Dependency folder*. Press **IMPORT**.

## Options
Meshes, skeleton, skin weights, materials, vertex colours, mesh normals, auto-smooth,
UV layers **split** (one map channel per layer) or **merge** (one channel, layer chosen per material),
split object by **none / material / triangle set**, Bones or Point helpers, scale, texture extraction
(png/tga, all textures or only used ones, `materials.json`), Normals: auto-smooth by angle, mesh normals as split edges (robust), or exact mesh normals via Edit Normals (stack: Edit Normals below, Skin on top); optional Unity tiling/offset (off by default: HOME shaders use `_Col0Tex` scale/offset in a shader-specific way, e.g. atlases), animation clip picker (or all clips in sequence).

**Root + UV-animation nodes as bones** (section 2): the root node and the `CusAnimMat_*` UV-scroll nodes are created as bones like the rest of the skeleton instead of a Dummy / Point helpers (needs *Skeleton* ticked).

**Yellow bones** (section 2): sets the wire colour of all bones / bone points to yellow (255, 255, 0).

**Disable self-illumination** (section 4): materials get no self-illumination map (the emission texture is not assigned), so only the diffuse texture is used.

## Texture fixing (section 4)
HOME stores the Body / Eye colour and emission textures as **half-width** images that the game mirrors at runtime.
- **Fix half textures** bakes the mirroring into a normal image (originals are kept in `textures/original/`):
  - `Body*` (`_col`, `_emi`, `_lyc`): `[ orig | flipped ]`. `Eye*_col` atlas: column 0 -> `[flip, orig]`, column 1 -> `[orig, flip]`. Width is doubled (e.g. 512x512 -> 1024x512, 256x512 -> 512x512); this is what the shader's U scale 2 + mirror wrap produced.
  - The eye atlas is the mirrored strip rotated by one cell, so the **eye mesh UVs can be shifted in U** (spinner **Eye UV shift (U)** in section 4, default 0 = off).
  - All bitmaps get U/V offset 0 and U tiling = shader scale/2 (2 -> 1). Set `"fix_uv": false` to leave tiling/offset alone.
  - Which textures are touched is a regex on the texture name (`fix_tex_pattern`, default `(?:Body[A-Za-z0-9]*_(?:col|emi|lyc)|Eye[A-Za-z0-9]*_(?:col|emi))$`).
- **Merge eye layers** (always on when *Fix half textures* is ticked) bakes the iris (`_L1Col0Tex`, e.g. `Iris_lyc`) into the eye atlas: the shader tiles the iris once per atlas cell (mirrored for column 0), the eye colour texture goes over it, then the mirror fix is applied (offset 0). Writes `<name>_merged.png`; the eye materials then use that single bitmap.

## Bundle layout (reverse engineered)
| Bundle | Contains |
|---|---|
| `pmXXXX_YY_ZZ.unity3d` (+`_rare`) | prefab: skeleton, SkinnedMeshRenderers, materials, UV-scroll helper nodes |
| dependency `<hash>.unity3d` | Mesh objects |
| dependency `<hash>.unity3d` | Texture2D objects (ASTC) |
| animation bundle(s) | AnimationClip objects |

Conversion: Unity (x,y,z) → Max (-x,-z,y), winding reversed, model faces -Y (Front viewport).
