# -*- coding: utf-8 -*-
"""
Pokemon HOME .unity3d  ->  neutral scene file (for the 3ds Max MAXScript importer)
==================================================================================
Runs on a normal Python 3.8+ (outside 3ds Max), so the MAXScript importer works in
3ds Max 2011 ... 2020 (and newer) - those versions have no usable Python 3.

    python home_unity_convert.py --check
    python home_unity_convert.py options.json

options.json keys: mode ("convert"|"scan"), out_dir, files[], dep_dirs[], scale,
import_meshes/skeleton/skin/materials/anims, anim_choice, uv_mode (split|merge),
split_mode (none|material|submesh), vcolors, use_normals, bone_style,
extract_textures, tex_dir, tex_fmt, all_textures,
fix_textures (bool), fix_uv (bool, default true), merge_eye_layers (bool), fix_eye_uv_shift (float, default 0), fix_no_flip (comma-separated name parts that are never flipped), fix_skip_symmetric (bool, default true),
bone_width_pct (float, default 25: bone width as % of bone length),
no_self_illum (bool: no emission / self-illumination map), fix_tex_pattern (regex),
nodes_as_bones (bool, default true: root + CusAnim* nodes become bones; needs import_skeleton).

Output (out_dir): scene.hsc (binary, little endian), log.txt, clips.txt (scan),
and the textures.

Coordinates: Unity (x,y,z) -> Max (-x,-z,y), triangle winding reversed.
"""
import os
import sys
import re
import json
import math
import zlib
import struct
import tempfile
import traceback

import numpy as np

try:
    import UnityPy
    from UnityPy.helpers.MeshHelper import MeshHandler
except Exception:                                   # pragma: no cover
    UnityPy = None
    MeshHandler = None

LOG = []


def log(msg):
    LOG.append(str(msg))
    try:
        print(msg)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
#  Math helpers
# --------------------------------------------------------------------------- #
P4 = np.array([[-1, 0, 0, 0],
               [0, 0, -1, 0],
               [0, 1, 0, 0],
               [0, 0, 0, 1]], dtype=float)


def to_max_basis(m):
    """Conjugate a Unity 4x4 (column-vector) transform into Max axes."""
    return P4 @ m @ P4.T


def quat_to_rot(q):
    x, y, z, w = [float(v) for v in q]
    n = x * x + y * y + z * z + w * w
    if n < 1e-12:
        return np.eye(3)
    s = 2.0 / n
    xx, yy, zz = x * x * s, y * y * s, z * z * s
    xy, xz, yz = x * y * s, x * z * s, y * z * s
    wx, wy, wz = w * x * s, w * y * s, w * z * s
    return np.array([[1 - (yy + zz), xy - wz, xz + wy],
                     [xy + wz, 1 - (xx + zz), yz - wx],
                     [xz - wy, yz + wx, 1 - (xx + yy)]])


def euler_to_rot(e_deg):
    """Unity eulerAngles order: Z then X then Y  ->  R = Ry*Rx*Rz."""
    x, y, z = [math.radians(float(v)) for v in e_deg]
    cx, sx, cy, sy, cz, sz = math.cos(x), math.sin(x), math.cos(y), math.sin(y), math.cos(z), math.sin(z)
    rx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]])
    ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
    rz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]])
    return ry @ rx @ rz


def make_trs(t, rot3, s):
    m = np.eye(4)
    m[:3, :3] = rot3 @ np.diag([float(s[0]), float(s[1]), float(s[2])])
    m[:3, 3] = [float(t[0]), float(t[1]), float(t[2])]
    return m


def crc_path(path):
    return zlib.crc32(path.encode("utf-8")) & 0xFFFFFFFF


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|]', "_", str(s)) or "unnamed"


# --------------------------------------------------------------------------- #
#  Bundle loading / dependency resolving
# --------------------------------------------------------------------------- #
def _index_dir(folder):
    idx = {}
    for root, _d, files in os.walk(folder):
        for f in files:
            if f.lower().endswith(".unity3d"):
                idx.setdefault(os.path.splitext(f)[0].lower(), os.path.join(root, f))
    return idx


def resolve_files(paths, dep_dirs):
    """Return (all_paths, missing_dependency_names). Follows AssetBundle.m_Dependencies."""
    index = {}
    dirs = list(dep_dirs or []) + [os.path.dirname(p) for p in paths]
    for d in dirs:
        if d and os.path.isdir(d):
            for k, v in _index_dir(d).items():
                index.setdefault(k, v)
    result, seen, missing = [], set(), []
    queue = [os.path.abspath(p) for p in paths]
    while queue:
        p = queue.pop(0)
        if p.lower() in seen:
            continue
        seen.add(p.lower())
        result.append(p)
        try:
            env = UnityPy.load(p)
            for o in env.objects:
                if o.type.name != "AssetBundle":
                    continue
                for dep in o.read_typetree().get("m_Dependencies", []):
                    stem = os.path.basename(dep).lower()
                    if "shader" in stem:
                        continue                    # shaders are not needed
                    if stem in index:
                        queue.append(index[stem])
                    elif stem not in missing:
                        missing.append(stem)
        except Exception as e:
            log("! could not read %s: %s" % (os.path.basename(p), e))
    return result, missing


class Scene(object):
    """Wrapper that gives cross-bundle PPtr resolution."""

    def __init__(self, paths):
        self.env = UnityPy.load(*paths)
        self.cabs = {k.lower(): v for k, v in self.env.cabs.items() if hasattr(v, "objects") and hasattr(v, "externals")}
        self.missing_cabs = set()
        self.last_missing = "?"
        self._tex_cache = {}

    def resolve(self, afile, ptr):
        """ptr: {'m_FileID','m_PathID'} dict  ->  ObjectReader or None."""
        if not ptr:
            return None
        pid = ptr.get("m_PathID", 0)
        fid = ptr.get("m_FileID", 0)
        if pid == 0:
            return None
        if fid == 0:
            return afile.objects.get(pid)
        try:
            ext = afile.externals[fid - 1]
        except Exception:
            return None
        cab = os.path.basename(ext.path.replace("\\", "/")).lower()
        target = self.cabs.get(cab)
        if target is None:
            self.missing_cabs.add(cab)
            self.last_missing = cab
            return None
        return target.objects.get(pid)


# --------------------------------------------------------------------------- #
#  Node hierarchy
# --------------------------------------------------------------------------- #
class Node(object):
    def __init__(self):
        self.name = ""
        self.pid = 0
        self.go = 0
        self.parent = None
        self.children = []
        self.t = (0, 0, 0)
        self.q = (0, 0, 0, 1)
        self.s = (1, 1, 1)
        self.local = np.eye(4)      # unity space
        self.world = np.eye(4)      # unity space
        self.local_max = np.eye(4)  # max space (scaled)
        self.world_max = np.eye(4)
        self.kind = "bone"          # root | bone | mesh | helper
        self.smr = None
        self.path = ""
        self.afile = None
        self.max_node = None


def _comp_ptrs(go_tt):
    out = []
    for c in go_tt.get("m_Component", []):
        out.append(c.get("component", c.get("second", c)))
    return out


def read_hierarchies(scene):
    roots = []
    for cab, af in scene.cabs.items():
        transforms, gos = {}, {}
        for pid, o in af.objects.items():
            n = o.type.name
            if n == "Transform" or n == "RectTransform":
                transforms[pid] = o.read_typetree()
            elif n == "GameObject":
                gos[pid] = o.read_typetree()
        if not transforms:
            continue
        nodes = {}
        for pid, tt in transforms.items():
            nd = Node()
            nd.pid = pid
            nd.afile = af
            nd.go = tt["m_GameObject"]["m_PathID"]
            g = gos.get(nd.go, {})
            nd.name = g.get("m_Name", "node_%d" % (pid & 0xFFFF))
            p, q, s = tt["m_LocalPosition"], tt["m_LocalRotation"], tt["m_LocalScale"]
            nd.t = (p["x"], p["y"], p["z"])
            nd.q = (q["x"], q["y"], q["z"], q["w"])
            nd.s = (s["x"], s["y"], s["z"])
            nd.local = make_trs(nd.t, quat_to_rot(nd.q), nd.s)
            nd.father = tt["m_Father"]["m_PathID"]
            nodes[pid] = nd
        for nd in nodes.values():
            par = nodes.get(nd.father) if nd.father else None
            nd.parent = par
            if par:
                par.children.append(nd)
        # SkinnedMeshRenderer per GameObject
        for pid, o in af.objects.items():
            if o.type.name == "SkinnedMeshRenderer":
                tt = o.read_typetree()
                go = tt["m_GameObject"]["m_PathID"]
                for nd in nodes.values():
                    if nd.go == go:
                        nd.kind = "mesh"
                        nd.smr = tt
        for nd in nodes.values():
            if nd.parent is None:
                nd.kind = "root"
                roots.append(nd)
                _finish(nd, None, "")
        for nd in nodes.values():
            if nd.kind == "bone" and nd.name.startswith("CusAnim"):
                nd.kind = "helper"
    return roots


def _finish(nd, parent, path):
    nd.world = (parent.world if parent is not None else np.eye(4)) @ nd.local
    nd.path = path
    for c in nd.children:
        _finish(c, nd, (path + "/" + c.name) if path else c.name)


def iter_nodes(root):
    yield root
    for c in root.children:
        for x in iter_nodes(c):
            yield x


def apply_max_space(root, scale):
    for nd in iter_nodes(root):
        lm = to_max_basis(nd.local)
        lm[:3, 3] *= scale
        nd.local_max = lm
        nd.world_max = (nd.parent.world_max if nd.parent is not None else np.eye(4)) @ lm


# --------------------------------------------------------------------------- #
#  Mesh decoding
# --------------------------------------------------------------------------- #
def _arr(x, dim=None):
    if x is None:
        return None
    a = np.asarray(x, dtype=float)
    if a.size == 0:
        return None
    if a.ndim == 1 and dim:
        a = a.reshape(-1, dim)
    return a


def mesh_from_handler(mh, submesh_tris, base_vertices=None):
    """Convert a processed MeshHandler (or stub) into plain numpy arrays (Unity space)."""
    d = {}
    v = _arr(mh.m_Vertices)
    if v is None:
        return None
    if v.ndim == 1:
        v = v.reshape(-1, 3)
    d["pos"] = v[:, :3]
    n = _arr(getattr(mh, "m_Normals", None))
    if n is not None:
        n = n.reshape(len(d["pos"]), -1)[:, :3]
    d["nrm"] = n
    d["uv"] = {}
    for i in range(8):
        u = _arr(getattr(mh, "m_UV%d" % i, None))
        if u is not None and u.size >= len(d["pos"]) * 2:
            d["uv"][i] = u.reshape(len(d["pos"]), -1)[:, :2]
    c = _arr(getattr(mh, "m_Colors", None))
    if c is not None:
        c = c.reshape(len(d["pos"]), -1)
        if c.max() > 1.5:
            c = c / 255.0
        d["col"] = c
    else:
        d["col"] = None
    bi = getattr(mh, "m_BoneIndices", None)
    bw = _arr(getattr(mh, "m_BoneWeights", None))
    if bi is not None and bw is not None:
        bi = np.asarray(bi, dtype=int).reshape(len(d["pos"]), -1)
        bw = bw.reshape(len(d["pos"]), -1)
        if bw.max() > 1.5:
            bw = bw / 255.0
        s = bw.sum(axis=1, keepdims=True)
        s[s == 0] = 1.0
        d["bi"], d["bw"] = bi, bw / s
    else:
        d["bi"] = d["bw"] = None
    d["subs"] = []
    for k, tris in enumerate(submesh_tris):
        a = np.asarray(tris, dtype=int).reshape(-1, 3) if len(tris) else np.zeros((0, 3), int)
        if base_vertices and base_vertices[k]:
            a = a + base_vertices[k]
        d["subs"].append(a)
    return d


def decode_mesh(obj):
    m = obj.read()
    mh = MeshHandler(m)
    mh.process()
    tris = mh.get_triangles()
    bases = [getattr(sm, "baseVertex", 0) or 0 for sm in (m.m_SubMeshes or [])]
    d = mesh_from_handler(mh, tris, bases)
    if d is not None:
        d["name"] = m.m_Name
    return d


# --------------------------------------------------------------------------- #
#  Textures / materials
# --------------------------------------------------------------------------- #
# Texture fixing: HOME stores Body*/Eye* colour + emission textures as half-width
# images that the game mirrors at runtime.  "Fix" bakes that mirroring into a normal
# full image:
#   Body*_col, Body*_emi, Body*_lyc : [ orig | flipped orig ]   (width x2, same as the shader's scale-2 mirror
#   wrap, so the bitmaps need U/V offset 0 and U tiling = scale/2).
#   Eye*_col atlas       : column 0 -> [flip, orig], column 1 -> [orig, flip]  (width x2).  This layout is
#   the mirrored strip rotated by one cell, so the EYE MESH UVs are shifted by fix_eye_uv_shift (default 0 = off)
#   in U; bitmaps always keep offset 0.
DEFAULT_FIX_PATTERN = r"(?:Body[A-Za-z0-9]*_(?:col|emi|lyc)|Eye[A-Za-z0-9]*_(?:col|emi))$"
FIX_CFG = {"no_flip": [], "skip_sym": True, "no_selfillum": False, "eye_uv_u": 0.0, "fix": False, "fix_uv": True, "merge": False,
           "pattern": re.compile(DEFAULT_FIX_PATTERN, re.I)}
FIXED_WIDE = set()      # normalised paths of body-type textures whose width was doubled
FIXED_EYE = set()       # same for eye atlases (kept separate for logging only)
_MERGE_CACHE = {}


def _norm(p):
    return os.path.normcase(os.path.abspath(p)) if p else p


def is_eye_name(name):
    return re.search(r"eye", name or "", re.I) is not None


def fix_half_texture(img, is_eye=False):
    """Half-width HOME texture -> full-width texture with the runtime mirroring baked in."""
    from PIL import Image
    a = np.asarray(img.convert("RGBA"))
    h, w = a.shape[:2]
    if is_eye:
        # eye atlas (2 columns of single eyes): column 0 -> [flip, orig], column 1 -> [orig, flip]
        cw = w // 2
        out = np.empty((h, w * 2, 4), a.dtype)
        left, right = a[:, :cw], a[:, cw:cw * 2]
        out[:, 0:cw], out[:, cw:2 * cw] = left[:, ::-1], left
        out[:, 2 * cw:3 * cw], out[:, 3 * cw:4 * cw] = right, right[:, ::-1]
    else:
        out = np.concatenate([a, a[:, ::-1]], axis=1)       # body / emission: [ orig | flipped ]
    return Image.fromarray(np.ascontiguousarray(out), "RGBA")


def lr_asymmetry(img):
    """Mean left/right difference of a texture (premultiplied colour, alpha); ~0 for symmetric images."""
    a = np.asarray(img.convert("RGBA")).astype(float)
    pm = a[..., :3] * a[..., 3:4] / 255.0
    return float(np.abs(pm - pm[:, ::-1]).mean()), float(np.abs(a[..., 3] - a[:, ::-1, 3]).mean())


def flip_skip_reason(name, img):
    """Why this texture should NOT be flipped/widened (None = flip it)."""
    low = (name or "").lower()
    for tok in FIX_CFG["no_flip"]:
        if tok and tok in low:
            return 'name contains "%s"' % tok
    if FIX_CFG["skip_sym"]:
        c, a = lr_asymmetry(img)
        if c < 1.5 and a < 1.0:
            return "already left/right symmetric (%.2f)" % c
    return None


def merge_eye_layers(base_path, l1_path, fmt):
    """Bake the iris layer into the eye atlas.  The material tiles the (small) iris texture once per
    atlas cell (Unity scale 4x4, -4 on the left eye), so every eye cell gets one iris: mirrored for
    atlas column 0 (left-eye shapes), unmirrored for column 1; the eye colour texture is composited
    over it.  Done on the ORIGINAL half atlas, then (if enabled) the same mirror fix is applied.
    Writes <base>_merged.<fmt>, returns its path (None if it cannot be done)."""
    key = (_norm(base_path), _norm(l1_path), FIX_CFG["fix"], _norm(base_path) in FIXED_EYE)
    if key in _MERGE_CACHE:
        return _MERGE_CACHE[key]
    out_path = None
    try:
        from PIL import Image
        src = base_path
        do_fix = FIX_CFG["fix"] and _norm(base_path) in FIXED_EYE      # atlas was widened (not skipped)
        if do_fix:                                   # use the unfixed atlas
            cand = os.path.join(os.path.dirname(base_path), "original", os.path.basename(base_path))
            if os.path.exists(cand):
                src = cand
        a = Image.open(src).convert("RGBA")
        iris = Image.open(l1_path).convert("RGBA")
        iw, ih = iris.size
        if a.size[0] % iw or a.size[1] % ih:
            log("! eye merge skipped: atlas %s is not a multiple of the iris size %s" % (a.size, iris.size))
        else:
            under = Image.new("RGBA", a.size)
            flipped = iris.transpose(Image.FLIP_LEFT_RIGHT)
            for r in range(a.size[1] // ih):
                for c in range(a.size[0] // iw):
                    under.paste(flipped if c % 2 == 0 else iris, (c * iw, r * ih))
            res = Image.alpha_composite(under, a)
            kind = ""
            if do_fix:
                res = fix_half_texture(res, True)
                kind = " + mirror fix"
            out_path = os.path.splitext(base_path)[0] + "_merged." + fmt
            res.save(out_path)
            if do_fix:
                FIXED_EYE.add(_norm(out_path))
            log("Merged eye layers%s: %s + %s -> %s" % (kind, os.path.basename(base_path), os.path.basename(l1_path), os.path.basename(out_path)))
    except Exception as e:
        log("! eye merge failed (%s): %s" % (os.path.basename(base_path), e))
        out_path = None
    _MERGE_CACHE[key] = out_path
    return out_path


def export_texture(scene, obj, out_dir, fmt):
    key = (id(obj.assets_file), obj.path_id)
    if key in scene._tex_cache:
        return scene._tex_cache[key]
    t = obj.read()
    name = safe_name(t.m_Name)
    path = os.path.join(out_dir, "%s.%s" % (name, fmt))
    try:
        os.makedirs(out_dir, exist_ok=True)
        img = t.image
        kind = None
        reason = None
        if FIX_CFG["fix"] and FIX_CFG["pattern"].search(t.m_Name or ""):
            reason = flip_skip_reason(t.m_Name, img)
            if reason:
                log("Not flipped %s: %s" % (t.m_Name, reason))
        if FIX_CFG["fix"] and FIX_CFG["pattern"].search(t.m_Name or "") and not reason:
            try:
                kind = "eye" if is_eye_name(t.m_Name) else "body"
                orig_dir = os.path.join(out_dir, "original")
                os.makedirs(orig_dir, exist_ok=True)
                img.save(os.path.join(orig_dir, "%s.%s" % (name, fmt)))
                old_size = img.size
                img = fix_half_texture(img, kind == "eye")
                log("Fixed texture %s (%s): %dx%d -> %dx%d" % (t.m_Name, kind, old_size[0], old_size[1], img.size[0], img.size[1]))
            except Exception as e:
                log("! texture fix failed for %s: %s" % (t.m_Name, e))
                kind = None
                img = t.image
        img.save(path)
        if kind == "body":
            FIXED_WIDE.add(_norm(path))
        elif kind == "eye":
            FIXED_EYE.add(_norm(path))
    except Exception as e:
        log("! texture %s failed: %s" % (t.m_Name, e))
        path = None
    scene._tex_cache[key] = path
    return path


TEX_BASE = ("_Col0Tex", "_MainTex", "_BaseMap", "_BaseColorMap")


def read_material(scene, afile, ptr, tex_dir, fmt, want_tex=True):
    obj = scene.resolve(afile, ptr)
    if obj is None:
        return None
    tt = obj.read_typetree()
    sp = tt.get("m_SavedProperties", {})
    mat = {"name": tt.get("m_Name", "material"), "tex": {}, "floats": {}, "colors": {}, "key": (id(obj.assets_file), obj.path_id)}
    for k, v in sp.get("m_Floats", []):
        mat["floats"][k] = v
    for k, c in sp.get("m_Colors", []):
        mat["colors"][k] = [c["r"], c["g"], c["b"], c["a"]]
    for k, v in sp.get("m_TexEnvs", []):
        tobj = scene.resolve(obj.assets_file, v.get("m_Texture"))
        if tobj is None or not want_tex:
            continue
        if tobj.type.name != "Texture2D":
            continue
        p = export_texture(scene, tobj, tex_dir, fmt)
        if p:
            mat["tex"][k] = {"file": p, "scale": (v["m_Scale"]["x"], v["m_Scale"]["y"]),
                             "offset": (v["m_Offset"]["x"], v["m_Offset"]["y"])}
    if FIX_CFG["merge"] and want_tex:
        b0 = next((k for k in TEX_BASE if k in mat["tex"]), None)
        if b0 and "_L1Col0Tex" in mat["tex"] and is_eye_name(os.path.basename(mat["tex"][b0]["file"])):
            mp = merge_eye_layers(mat["tex"][b0]["file"], mat["tex"]["_L1Col0Tex"]["file"], fmt)
            if mp:
                mat["tex"][b0] = dict(mat["tex"][b0], file=mp)
                del mat["tex"]["_L1Col0Tex"]
    return mat


# --------------------------------------------------------------------------- #
#  Animation decoding
# --------------------------------------------------------------------------- #
def _merge_curves(curve_list):
    """curve_list: list of [(t, v), ...] -> (times, values[n, c])"""
    ts = sorted(set(round(t, 6) for c in curve_list for (t, _v) in c))
    if not ts:
        return None
    times = np.array(ts)
    cols = []
    for c in curve_list:
        if not c:
            cols.append(np.zeros(len(times)))
            continue
        c = sorted(c, key=lambda x: x[0])
        tt = np.array([x[0] for x in c])
        vv = np.array([x[1] for x in c])
        cols.append(np.interp(times, tt, vv))
    return times, np.stack(cols, axis=1)


def decode_clip(tt):
    name = tt.get("m_Name", "clip")
    fps = float(tt.get("m_SampleRate") or 30.0)
    tracks = {}
    # explicit curves (legacy / generic "Transform" curves)
    for key, kind, comps in (("m_RotationCurves", "rot", 4), ("m_PositionCurves", "pos", 3),
                             ("m_ScaleCurves", "scl", 3), ("m_EulerCurves", "eul", 3)):
        for c in tt.get(key) or []:
            ks = c["curve"]["m_Curve"]
            if not ks:
                continue
            times = np.array([k["time"] for k in ks], dtype=float)
            vals = np.array([[k["value"][a] for a in "xyzw"[:comps]] for k in ks], dtype=float)
            tracks[(crc_path(c["path"]), kind)] = (times, vals)

    mc = tt.get("m_MuscleClip")
    bind = (tt.get("m_ClipBindingConstant") or {}).get("genericBindings") or []
    length = 0.0
    if mc and bind:
        clip = mc.get("m_Clip", {})
        clip = clip.get("data", clip)
        stream = clip.get("m_StreamedClip", {})
        dense = clip.get("m_DenseClip", {})
        const = clip.get("m_ConstantClip", {})
        scount = int(stream.get("curveCount", 0))
        dcount = int(dense.get("m_CurveCount", 0))
        ccount = len(const.get("data", []))
        total = scount + dcount + ccount
        curves = [[] for _ in range(total)]
        # streamed
        raw = stream.get("data") or []
        if len(raw):
            buf = np.asarray(raw, dtype=np.uint32).tobytes()
            pos, tmax = 0, 0.0
            while pos + 8 <= len(buf):
                t, n = struct.unpack_from("<fi", buf, pos)
                pos += 8
                if not math.isfinite(t) or t < 0:
                    t = 0.0
                for _i in range(n):
                    idx, _c0, _c1, _c2, val = struct.unpack_from("<i4f", buf, pos)
                    pos += 20
                    if 0 <= idx < total:
                        curves[idx].append((t, val))
                tmax = max(tmax, t)
            length = max(length, tmax)
        # dense
        fc = int(dense.get("m_FrameCount", 0))
        if fc and dcount:
            rate = float(dense.get("m_SampleRate", fps) or fps)
            begin = float(dense.get("m_BeginTime", 0.0))
            arr = np.asarray(dense.get("m_SampleArray") or [], dtype=float)
            if arr.size >= fc * dcount:
                arr = arr[:fc * dcount].reshape(fc, dcount)
                for j in range(dcount):
                    curves[scount + j] = [(begin + i / rate, arr[i, j]) for i in range(fc)]
                length = max(length, begin + (fc - 1) / rate)
                fps = rate
        # constant
        stop = float(mc.get("m_StopTime", length) or length)
        for j, v in enumerate(const.get("data", [])):
            curves[scount + dcount + j] = [(0.0, v), (max(stop, 1e-3), v)]
        length = max(length, stop)
        # walk bindings
        idx = 0
        for b in bind:
            typ, attr = b.get("typeID"), b.get("attribute")
            kind, comps = None, 1
            if typ == 4:
                kind, comps = {1: ("pos", 3), 2: ("rot", 4), 3: ("scl", 3), 4: ("eul", 3)}.get(attr, (None, 1))
            if kind and idx + comps <= total:
                merged = _merge_curves(curves[idx:idx + comps])
                if merged:
                    tracks[(int(b["path"]) & 0xFFFFFFFF, kind)] = merged
            idx += comps
    for (_h, _k), (times, _v) in tracks.items():
        length = max(length, float(times[-1]))
    return {"name": name, "fps": fps, "length": length, "tracks": tracks}


def collect_clips(scene):
    clips = {}
    for af in scene.cabs.values():
        for pid, o in af.objects.items():
            if o.type.name == "AnimationClip":
                try:
                    c = decode_clip(o.read_typetree())
                except Exception as e:
                    log("! clip decode failed (%s): %s" % (pid, e))
                    continue
                base, n = c["name"], 2
                while c["name"] in clips:
                    c["name"] = "%s_%d" % (base, n)
                    n += 1
                clips[c["name"]] = c
    return clips


def subset_mesh(md, sub_ids):
    """New mesh dict with only the given submeshes and a compacted vertex buffer."""
    n = len(md["pos"])
    flat = [md["subs"][i].reshape(-1) for i in sub_ids if len(md["subs"][i])]
    if not flat:
        return None
    used = np.unique(np.concatenate(flat))
    remap = -np.ones(n, dtype=int)
    remap[used] = np.arange(len(used))
    out = {"name": md.get("name"), "pos": md["pos"][used]}
    out["nrm"] = md["nrm"][used] if md.get("nrm") is not None else None
    out["uv"] = {k: v[used] for k, v in md["uv"].items()}
    out["col"] = md["col"][used] if md.get("col") is not None else None
    out["bi"] = md["bi"][used] if md.get("bi") is not None else None
    out["bw"] = md["bw"][used] if md.get("bw") is not None else None
    out["subs"] = [remap[md["subs"][i]] for i in sub_ids]
    su = md.get("sub_uv") or []
    out["sub_uv"] = [su[i] if i < len(su) else 0 for i in sub_ids]
    return out


def plan_parts(n_subs, raws, mats, mode):
    """Decide how a mesh is split.  Returns [(label, [submesh ids], [materials])].
    Unity: submesh i is drawn with material i (the last material repeats)."""
    nm = len(raws)

    def mi(i):
        return min(i, nm - 1) if nm else None

    if mode == "submesh":
        parts = []
        for i in range(n_subs):
            nmx = raws[mi(i)]["name"] if nm and raws[mi(i)] else ""
            parts.append(("%d_%s" % (i, nmx) if nmx else str(i), [i], [mats[mi(i)]] if mats else []))
        return parts
    if mode == "material" and nm:
        groups, order = {}, []
        for i in range(n_subs):
            r = raws[mi(i)]
            key = r["key"] if r else ("none", mi(i))
            if key not in groups:
                groups[key] = []
                order.append(key)
            groups[key].append(i)
        parts = []
        for key in order:
            ids = groups[key]
            r = raws[mi(ids[0])]
            parts.append((r["name"] if r else "mat%d" % mi(ids[0]), ids, [mats[mi(ids[0])]] if mats else []))
        return parts
    return [("", list(range(n_subs)), mats)]


def _interp(data, t):
    times, vals = data
    return np.array([np.interp(t, times, vals[:, c]) for c in range(vals.shape[1])])


def _sample_local(nd, tr, t, scale):
    pos = _interp(tr["pos"], t) if "pos" in tr else np.array(nd.t)
    scl = _interp(tr["scl"], t) if "scl" in tr else np.array(nd.s)
    if "rot" in tr:
        r = quat_to_rot(_interp(tr["rot"], t))
    elif "eul" in tr:
        r = euler_to_rot(_interp(tr["eul"], t))
    else:
        r = quat_to_rot(nd.q)
    m = to_max_basis(make_trs(pos, r, scl))
    m[:3, 3] *= scale
    return m



def _dump_materials(sc, root, tex_dir, fmt):
    out = []
    seen = set()
    for nd in iter_nodes(root):
        if nd.kind != "mesh":
            continue
        for mp in nd.smr.get("m_Materials", []):
            m = read_material(sc, nd.afile, mp, tex_dir, fmt)
            if m and m["key"] not in seen:
                seen.add(m["key"])
                out.append({"name": m["name"], "textures": m["tex"], "floats": m["floats"], "colors": m["colors"]})
    if out:
        os.makedirs(tex_dir, exist_ok=True)
        with open(os.path.join(tex_dir, "materials.json"), "w") as f:
            json.dump(out, f, indent=1)




# --------------------------------------------------------------------------- #
#  Scene file writer
# --------------------------------------------------------------------------- #
class W(object):
    def __init__(self):
        self.b = bytearray()

    def i(self, v):
        self.b += struct.pack("<i", int(v))

    def f(self, v):
        self.b += struct.pack("<f", float(v))

    def u8(self, v):
        self.b += struct.pack("<B", int(v))

    def s(self, t):
        t = re.sub(r"[^\x20-\x7e]", "_", str(t))
        self.b += t.encode("ascii") + b"\0"

    def fa(self, a):
        self.b += np.ascontiguousarray(a, dtype="<f4").tobytes()

    def ia(self, a):
        self.b += np.ascontiguousarray(a, dtype="<i4").tobytes()


def mat12(m):
    """4x4 column-vector matrix -> 12 floats in Max matrix3 order (x, y, z axis rows + translation)."""
    return np.concatenate([m[:3, 0], m[:3, 1], m[:3, 2], m[:3, 3]])


def uniq(name, used):
    name = re.sub(r"[^\x20-\x7e]", "_", name) or "node"
    base, n = name, 1
    while name in used:
        n += 1
        name = "%s_%d" % (base, n)
    used.add(name)
    return name


def fwd(p):
    return p.replace("\\", "/") if p else ""


def material_record(raw, uv_mode, apply_st=False):
    tex, fl, col = raw["tex"], raw["floats"], raw["colors"]
    base = next((k for k in TEX_BASE if k in tex), None)
    uvi = int(fl.get("_ColorMapUvIndex", 0))

    def blk(slot, is_base):
        if slot is None or slot not in tex:
            return None
        info = tex[slot]
        if uv_mode == "merge":
            ch = 1
        elif is_base or slot == "_EmissionMaskTex":
            ch = uvi + 1
        else:
            ch = int(fl.get("_Layer1MapUvIndex", uvi)) + 1
        sc_, of_ = (info["scale"], info["offset"]) if apply_st else ((1.0, 1.0), (0.0, 0.0))
        fp = _norm(info["file"])
        if FIX_CFG["fix"] and FIX_CFG["fix_uv"] and (fp in FIXED_WIDE or fp in FIXED_EYE):
            # The Unity shader sampled the half texture with U scale (usually 2) + mirror wrap.  The texture
            # is now 2x wider, so the equivalent bitmap U tiling is scale/2 (2 -> 1).
            sc_ = (info["scale"][0] / 2.0, sc_[1])
            of_ = (0.0, 0.0)                    # fixed bitmaps never need an offset
        return (fwd(info["file"]), sc_[0], sc_[1], of_[0], of_[1], ch)
    rec = {"name": raw["name"], "two": 1 if fl.get("_CullMode", 2.0) == 0.0 else 0,
           "color": col.get("_Color") if not base else None,
           "blocks": [blk(base, True), blk("_L1Col0Tex" if base else None, False), None if FIX_CFG["no_selfillum"] else blk("_EmissionMaskTex", True)]}
    return rec


def write_material(w, rec):
    w.s(rec["name"])
    w.u8(rec["two"])
    c = rec["color"]
    w.u8(1 if c else 0)
    for k in range(3):
        w.f(c[k] if c else 0.5)
    for b in rec["blocks"]:
        if b is None:
            w.s("")
        else:
            w.s(b[0])
            for k in range(1, 5):
                w.f(b[k])
            w.i(b[5])


def make_uv_channels(md, faces_flipped, nverts, mode):
    """-> [(channel, mapverts (k,3), mapfaces (F,3))]; faces already 1-based + flipped."""
    out = []
    if md["uv"]:
        if mode == "merge":
            sub_uv = md.get("sub_uv") or []
            fallback = md["uv"].get(0, next(iter(md["uv"].values())))
            mv, mf, off = [], [], 0
            for si, tris in enumerate(md["subs"]):
                layer = md["uv"].get(sub_uv[si] if si < len(sub_uv) else 0, fallback)
                mv.append(layer)
                t = np.asarray(tris, dtype=int).reshape(-1, 3)
                mf.append(t[:, [0, 2, 1]] + off + 1)
                off += len(layer)
            mv = np.concatenate(mv)
            out.append((1, np.column_stack([mv, np.zeros(len(mv))]), np.concatenate(mf)))
        else:
            for i, uv in sorted(md["uv"].items()):
                out.append((i + 1, np.column_stack([uv, np.zeros(len(uv))]), faces_flipped))
    return out


def bake_clip(roots, clip, scale, idx_of):
    nodes = [nd for r in roots for nd in iter_nodes(r)]
    by_hash = {}
    for r in roots:
        for nd in iter_nodes(r):
            by_hash[crc_path(nd.path)] = nd
            if nd.parent is not None and nd.parent.parent is None:
                by_hash.setdefault(crc_path(nd.name), nd)
    per_node, unmatched = {}, 0
    for (h, kind), data in clip["tracks"].items():
        nd = by_hash.get(h)
        if nd is None:
            unmatched += 1
            continue
        per_node.setdefault(nd, {})[kind] = data
    log("clip '%s': %d tracks matched %d nodes, %d unmatched" % (clip["name"], len(clip["tracks"]) - unmatched, len(per_node), unmatched))
    fps = clip["fps"]
    nframes = int(round(clip["length"] * fps)) + 1
    out = {idx_of[nd]: np.zeros((nframes, 12)) for nd in per_node if nd in idx_of}
    for f in range(nframes):
        t = f / fps
        world = {}
        for nd in nodes:                            # parents precede children
            tr = per_node.get(nd)
            loc = _sample_local(nd, tr, t, scale) if tr else nd.local_max
            world[nd] = (world[nd.parent] @ loc) if nd.parent is not None else loc
            if tr and nd in idx_of:
                out[idx_of[nd]][f] = mat12(world[nd])
    return nframes, fps, out


def unit_normals(n):
    """Unity normals -> Max axes, normalised (zero-length normals become +Z)."""
    n = n @ P4[:3, :3].T
    ln = np.linalg.norm(n, axis=1, keepdims=True)
    return np.where(ln > 1e-8, n / np.maximum(ln, 1e-8), np.array([0.0, 0.0, 1.0]))


def effective_mesh_world(sc, nd, mobj, key_to_node, scale):
    """Unity ignores the renderer transform when a mesh is skinned: a vertex ends up at
    bone_world * bindpose * v.  So the mesh's real placement is bone_world * bindpose
    (== the renderer matrix at bake time).  Returned in Max space (scaled)."""
    fallback = nd.world_max
    try:
        bps = mobj.read_typetree().get("m_BindPose") or []
        cands = []
        for i, bptr in enumerate(nd.smr.get("m_Bones", [])):
            if i >= len(bps):
                break
            o = sc.resolve(nd.afile, bptr)
            bn = key_to_node.get((id(o.assets_file), o.path_id)) if o is not None else None
            if bn is None:
                continue
            bp = np.array([[bps[i]["e%d%d" % (r, c)] for c in range(4)] for r in range(4)])
            cands.append(bn.world @ bp)
        if not cands:
            return fallback
        spread = max(float(np.abs(c - cands[0]).max()) for c in cands)
        if spread > 1e-3:
            log("! '%s': rest pose differs from the mesh bind pose by %.3g - using the renderer transform" % (nd.name, spread))
            return fallback
        m = to_max_basis(cands[0])
        m[:3, 3] *= scale
        return m
    except Exception as e:
        log("! bind pose placement failed for '%s': %s" % (nd.name, e))
        return fallback


def convert(opts):
    del LOG[:]
    if UnityPy is None:
        log("UnityPy is not installed (pip install UnityPy numpy).")
        return False
    scale = float(opts.get("scale", 1.0))
    bone_w = max(0.01, float(opts.get("bone_width_pct", 25.0)) / 100.0)   # bone width as a fraction of its length
    fmt = opts.get("tex_fmt", "png")
    FIX_CFG["fix"] = bool(opts.get("fix_textures", False))
    FIX_CFG["fix_uv"] = bool(opts.get("fix_uv", True))
    # fixing the textures always bakes the iris layer too, so an eye material is one bitmap (offset 0, tiling 1)
    FIX_CFG["merge"] = bool(opts.get("merge_eye_layers", False)) or FIX_CFG["fix"]
    FIX_CFG["eye_uv_u"] = float(opts.get("fix_eye_uv_shift", 0.0))
    FIX_CFG["no_selfillum"] = bool(opts.get("no_self_illum", False))
    FIX_CFG["no_flip"] = [x.strip().lower() for x in str(opts.get("fix_no_flip", "")).split(",") if x.strip()]
    FIX_CFG["skip_sym"] = bool(opts.get("fix_skip_symmetric", True))
    try:
        FIX_CFG["pattern"] = re.compile(opts.get("fix_tex_pattern") or DEFAULT_FIX_PATTERN, re.I)
    except re.error:
        log("! bad fix_tex_pattern, using default")
        FIX_CFG["pattern"] = re.compile(DEFAULT_FIX_PATTERN, re.I)
    FIXED_WIDE.clear()
    FIXED_EYE.clear()
    _MERGE_CACHE.clear()
    out_dir = opts["out_dir"]
    os.makedirs(out_dir, exist_ok=True)
    paths, missing = resolve_files(opts["files"], opts.get("dep_dirs"))
    log("Bundles loaded: %d" % len(paths))
    for p in paths:
        log("  - " + os.path.basename(p))
    if missing:
        log("! Dependency bundles NOT found (put them next to the model or in the dependency folder): " + ", ".join(m + ".unity3d" for m in missing))
    sc = Scene(paths)

    if opts.get("mode") == "scan":
        clips = collect_clips(sc)
        with open(os.path.join(out_dir, "clips.txt"), "w") as fh:
            for n, c in clips.items():
                fh.write("%s|%.3f|%.1f\n" % (n.replace("|", "_"), c["length"], c["fps"]))
        log("%d clip(s) found." % len(clips))
        return True

    if opts.get("extract_textures"):
        tex_dir = opts.get("tex_dir") or os.path.join(os.path.dirname(paths[0]), "textures")
    else:
        tex_dir = os.path.join(tempfile.gettempdir(), "HOME_Importer_tex")
    if opts.get("extract_textures") and opts.get("all_textures", True):
        n_tex = 0
        for af in sc.cabs.values():
            for pid, o in af.objects.items():
                if o.type.name == "Texture2D" and export_texture(sc, o, tex_dir, fmt):
                    n_tex += 1
        log("Textures extracted: %d -> %s" % (n_tex, tex_dir))

    roots = read_hierarchies(sc)
    if not roots:
        log("No GameObject hierarchy found in the loaded bundles (texture / data only).")
        return True

    uv_mode = opts.get("uv_mode", "split")
    want_skel = opts.get("import_skeleton", True)
    used = set()
    node_recs, idx_of, key_to_idx, root_idx, key_to_node = [], {}, {}, {}, {}
    if want_skel and opts.get("nodes_as_bones", True):
        # the root node and the CusAnim* UV-animation nodes are created as bones too (not Dummy / Point helpers)
        conv = []
        for root in roots:
            for nd in iter_nodes(root):
                if nd.kind in ("root", "helper"):
                    nd.kind = "bone"
                    conv.append(nd.name)
        if conv:
            log("Nodes imported as bones: " + ", ".join(conv))
    for root in roots:
        apply_max_space(root, scale)
        for nd in iter_nodes(root):
            if nd.kind == "mesh" or (nd.kind == "bone" and not want_skel):
                continue
            par = nd.parent
            while par is not None and par not in idx_of:
                par = par.parent
            length = max(float(np.linalg.norm(nd.children[0].local_max[:3, 3])) if nd.children else 0.0, 0.04 * scale)
            width = min(max(length * bone_w, 0.01 * scale), 0.08 * scale)
            rec = {"name": uniq(nd.name, used), "parent": idx_of[par] if par is not None else -1,
                   "kind": {"root": 0, "bone": 1, "helper": 2}[nd.kind], "len": length, "wid": width, "m": mat12(nd.world_max)}
            idx_of[nd] = len(node_recs)
            key_to_idx[(id(nd.afile), nd.pid)] = len(node_recs)
            key_to_node[(id(nd.afile), nd.pid)] = nd
            node_recs.append(rec)
        root_idx[root] = idx_of[root]

    mat_recs, mat_index, meshes = [], {}, []
    if opts.get("import_meshes", True):
        for root in roots:
            for nd in iter_nodes(root):
                if nd.kind != "mesh":
                    continue
                smr = nd.smr
                mobj = sc.resolve(nd.afile, smr.get("m_Mesh"))
                if mobj is None:
                    log("! mesh for '%s' is in a bundle that is not loaded (%s)" % (nd.name, sc.last_missing))
                    continue
                md = decode_mesh(mobj)
                if md is None:
                    log("! mesh for '%s' is empty" % nd.name)
                    continue
                raws, gmats = [], []
                md["sub_uv"] = []
                for mp in smr.get("m_Materials", []):
                    raw = read_material(sc, nd.afile, mp, tex_dir, fmt, want_tex=opts.get("import_materials", True))
                    raws.append(raw)
                    md["sub_uv"].append(int(raw["floats"].get("_ColorMapUvIndex", 0)) if raw else 0)
                    if opts.get("import_materials", True):
                        if raw is None:
                            gmats.append(0)
                        else:
                            if raw["key"] not in mat_index:
                                mat_recs.append(material_record(raw, uv_mode, opts.get("apply_st", False)))
                                for slot, blk_ in zip(("diffuse", "layer1", "emission"), mat_recs[-1]["blocks"]):
                                    if blk_:
                                        log("  material %-24s %-8s %s  tiling U%.3g V%.3g  offset U%.3g V%.3g" % (
                                            raw["name"], slot, os.path.basename(blk_[0]), blk_[1], blk_[2], blk_[3], blk_[4]))
                                mat_index[raw["key"]] = len(mat_recs)        # 1-based
                            gmats.append(mat_index[raw["key"]])
                if md["sub_uv"]:
                    md["sub_uv"] += [md["sub_uv"][-1]] * max(0, len(md["subs"]) - len(md["sub_uv"]))
                bones = []
                for bp in smr.get("m_Bones", []):
                    o = sc.resolve(nd.afile, bp)
                    bones.append(key_to_idx.get((id(o.assets_file), o.path_id)) if o is not None else None)
                mesh_world = effective_mesh_world(sc, nd, mobj, key_to_node, scale)
                mode = opts.get("split_mode", "none")
                for label, sub_ids, pmats in plan_parts(len(md["subs"]), raws, gmats, mode):
                    part = md if mode == "none" else subset_mesh(md, sub_ids)
                    if part is None:
                        continue
                    nverts = len(part["pos"])
                    tris = [np.asarray(t, dtype=int).reshape(-1, 3) for t in part["subs"]]
                    faces = np.concatenate(tris) if tris else np.zeros((0, 3), int)
                    flipped = faces[:, [0, 2, 1]] + 1
                    nsub = max(1, len(pmats))
                    mids = np.concatenate([np.full(len(t), min(si, nsub - 1) + 1) for si, t in enumerate(tris)]) if tris else np.zeros(0, int)
                    # eye atlas fix: shift U of the vertices that belong to eye submeshes only
                    shift = FIX_CFG["eye_uv_u"] if (FIX_CFG["fix"] and FIX_CFG["fix_uv"]) else 0.0
                    if shift and part["uv"]:
                        eye_vs = []
                        for j, si in enumerate(sub_ids):
                            r_ = raws[min(si, len(raws) - 1)] if raws else None
                            if r_ and j < len(part["subs"]) and any(_norm(t_["file"]) in FIXED_EYE for t_ in r_["tex"].values()):
                                eye_vs.append(np.asarray(part["subs"][j], dtype=int).reshape(-1))
                        if eye_vs:
                            vmask = np.zeros(nverts, dtype=bool)
                            vmask[np.unique(np.concatenate(eye_vs))] = True
                            part = dict(part)
                            part["uv"] = {k_: v_.copy() for k_, v_ in part["uv"].items()}
                            for k_ in part["uv"]:
                                part["uv"][k_][vmask, 0] += shift
                            log("  eye UVs shifted U %+.3g on %d vertices: %s" % (shift, int(vmask.sum()), nd.name))
                    chans = make_uv_channels(part, flipped, nverts, uv_mode)
                    if opts.get("vcolors", True) and part.get("col") is not None:
                        chans.insert(0, (0, part["col"][:, :3], flipped))
                    rec = {"name": uniq(nd.name + ("_" + safe_name(label) if label else ""), used),
                           "parent": root_idx[root], "m": mat12(mesh_world),
                           "pos": (part["pos"] @ P4[:3, :3].T) * scale, "faces": flipped, "mids": mids,
                           "mats": list(pmats), "chans": chans,
                           "nrm": unit_normals(part["nrm"]) if (opts.get("use_normals") and part.get("nrm") is not None) else None,
                           "skin": None}
                    if opts.get("import_skin", True) and part["bi"] is not None and want_skel:
                        slot_of, bone_nodes, smr_slot = {}, [], {}
                        for bi, idx in enumerate(bones):
                            if idx is None:
                                continue
                            if idx not in slot_of:
                                bone_nodes.append(idx)
                                slot_of[idx] = len(bone_nodes)
                            smr_slot[bi] = slot_of[idx]
                        if bone_nodes:
                            per_v = []
                            for v in range(nverts):
                                pairs = []
                                for k in range(part["bi"].shape[1]):
                                    w_ = float(part["bw"][v, k])
                                    s_ = smr_slot.get(int(part["bi"][v, k]))
                                    if w_ > 1e-5 and s_:
                                        pairs.append((s_, w_))
                                if not pairs:
                                    pairs = [(1, 1.0)]
                                tot = sum(p[1] for p in pairs)
                                per_v.append([(s_, w_ / tot) for s_, w_ in pairs])
                            rec["skin"] = (bone_nodes, per_v)
                    meshes.append(rec)
                    log("mesh '%s': %d verts, %d faces, UV sets %s" % (rec["name"], nverts, len(faces), sorted(part["uv"].keys())))
        if opts.get("extract_textures"):
            for root in roots:
                _dump_materials(sc, root, tex_dir, fmt)

    clips_out = []
    if opts.get("import_anims") and opts.get("anim_choice"):
        clips = collect_clips(sc)
        ch = opts["anim_choice"]
        sel = list(clips.values()) if ch == "*ALL*" else ([clips[ch]] if ch in clips else [])
        for c in sel:
            clips_out.append((c["name"],) + bake_clip(roots, c, scale, idx_of))

    # ---- write ----
    w = W()
    w.i(1)
    w.i(len(node_recs))
    for r in node_recs:
        w.s(r["name"]); w.i(r["parent"]); w.i(r["kind"]); w.f(r["len"]); w.f(r["wid"]); w.fa(r["m"])
    w.i(len(mat_recs))
    for r in mat_recs:
        write_material(w, r)
    w.i(len(meshes))
    for r in meshes:
        w.s(r["name"]); w.i(r["parent"]); w.fa(r["m"])
        w.i(len(r["pos"])); w.fa(r["pos"])
        w.i(len(r["faces"])); w.ia(r["faces"]); w.ia(r["mids"])
        w.i(len(r["mats"]))
        for m in r["mats"]:
            w.i(m)
        w.i(len(r["chans"]))
        for ch, mv, mf in r["chans"]:
            w.i(ch); w.i(len(mv)); w.fa(mv); w.ia(mf)
        if r["nrm"] is not None:
            w.i(1); w.fa(r["nrm"])
        else:
            w.i(0)
        if r["skin"]:
            bn, per_v = r["skin"]
            w.i(len(bn))
            for b in bn:
                w.i(b)
            for pairs in per_v:
                w.u8(len(pairs))
                for s_, w_ in pairs:
                    w.i(s_); w.f(w_)
        else:
            w.i(0)
    w.i(len(clips_out))
    for name, nframes, fps, data in clips_out:
        w.s(name); w.f(fps); w.i(nframes); w.i(len(data))
        for idx, arr in sorted(data.items()):
            w.i(idx); w.fa(arr)
    with open(os.path.join(out_dir, "scene.hsc"), "wb") as fh:
        fh.write(bytes(w.b))
    log("Wrote scene.hsc: %d nodes, %d materials, %d mesh objects, %d clip(s)" % (len(node_recs), len(mat_recs), len(meshes), len(clips_out)))
    if sc.missing_cabs:
        log("! unresolved references to: " + ", ".join(sorted(sc.missing_cabs)))
    return True


def main(argv):
    if len(argv) >= 2 and argv[1] == "--check":
        print("python %s" % sys.version.split()[0])
        print("numpy %s" % np.__version__)
        print("UnityPy %s" % (getattr(UnityPy, "__version__", "?") if UnityPy else "NOT INSTALLED"))
        return 0 if UnityPy else 1
    opts = json.load(open(argv[1], "r"))
    ok = False
    try:
        ok = convert(opts)
    except Exception:
        log("ERROR:\n" + traceback.format_exc())
    os.makedirs(opts["out_dir"], exist_ok=True)
    with open(os.path.join(opts["out_dir"], "log.txt"), "w") as fh:
        fh.write("\n".join(LOG))
    with open(os.path.join(opts["out_dir"], "done.txt"), "w") as fh:
        fh.write("ok" if ok else "fail")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
