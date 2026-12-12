"""glb -> VAM CUA generator, MOLD edition (offline, no Unity, no R18SV/REF dependency).

Single unified tool. Loads the master mold (MOLD_SPEC.md), clones donors out of it,
builds a fresh prefab from the glb's explicit material->texture->channel graph, GCs the
mold residue, writes a clean minimal bundle.

Type auto-detect:
  no skin + no animation  -> static path    (flatten world matrices, MeshFilter+MeshRenderer)
  otherwise               -> animated path  (unified: skinned + rigid + HYBRID; node tree preserved,
                                             per-mesh multi-skin, one DenseClip drives all TRS nodes)

Usage:
  python glb2cua_mold.py <glb> [name] [out.assetbundle]   # single
  python glb2cua_mold.py <folder> [outdir]                # batch all *.glb -> outdir + conversion_report.json
"""
import sys, os, io, copy, zlib, hashlib, json, numpy as np
import pygltflib
from PIL import Image
import UnityPy
from UnityPy.files import SerializedFile
from UnityPy.enums import TextureFormat

# console output must never crash a batch on a non-ASCII char (Windows charmap codec)
try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

GLB  = sys.argv[1] if len(sys.argv) > 1 else ""
NAME = sys.argv[2] if len(sys.argv) > 2 else "asset"
OUT  = sys.argv[3] if len(sys.argv) > 3 else rf"{NAME}.assetbundle"
# MOLD defaults to Mold.assetbundle next to this script; override with the MOLD env var.
MOLD = os.environ.get('MOLD') or os.path.join(os.path.dirname(os.path.abspath(__file__)), "Mold.assetbundle")
TARGET_HEIGHT  = float(os.environ.get('TARGET_HEIGHT', '1.8'))
SMOOTHNESS_MAX = float(os.environ.get('SMOOTHNESS_MAX', '0.7'))
METALLIC_BOOST = float(os.environ.get('METALLIC_BOOST', '1.0'))
DO_GC          = os.environ.get('GC', '1') != '0'
# Double-siding is case-by-case (a flat sign vs a leaf card differ), so it is OPT-IN, not auto.
# off (default) | alpha (doubleSided + transparent materials) | all (every doubleSided material).
# The report always lists the doubleSided+alpha candidates so the future 微调层 can offer per-material choice.
TWO_SIDED      = os.environ.get('TWO_SIDED', 'off').lower()
ANIM_INDEX     = int(os.environ.get('ANIM_INDEX', '0'))   # which glb animation to bake (clamped); report lists all
PINGPONG       = os.environ.get('PINGPONG', '0') != '0'   # seamless loop: bake forward+reverse so the end frame == the
#   start frame (no snap-back flash). Equivalent to the manual "play clip twice, 2nd reversed" controller trick.
NORMALIZE      = os.environ.get('NORMALIZE', '1') != '0'  # 0 = keep glb's real size (props/rooms/godzilla); static path only
ORIENT_YAW     = float(os.environ.get('ORIENT_YAW', '0')) # root yaw (deg) about Y, baked into verts; static path only
POS_X          = float(os.environ.get('POS_X', '0'))      # root position offset (m) relative to origin; static path only
POS_Y          = float(os.environ.get('POS_Y', '0'))      # (person ref sits at 0,0,0; CUA positioned around it)
POS_Z          = float(os.environ.get('POS_Z', '0'))      # z is negated into Unity space (verts are z-flipped)
FORCE_OPAQUE   = os.environ.get('FORCE_OPAQUE', '0') != '0'  # Advanced opt-in "try auto-fix": force ALL materials
#   opaque (many glbs spuriously mark solid surfaces BLEND). Default OFF = honor source alphaMode (WYSIWYG w/ preview).
# Per-material overrides (Advanced material editor): JSON file { "materials": { "<name|index>": {mode,metallic,
#   smoothness,color,emission,emissionIntensity,cutoff,normalScale,twoSided} } } layered on top of glb-read values.
COLLIDER       = os.environ.get('COLLIDER', 'none').lower()  # none | box (AABB) | convex (per-mesh hull) | mesh (exact, heavy)
BLENDSHAPE     = os.environ.get('BLENDSHAPE', '0') != '0'   # carry glTF morph targets across as Unity blendshapes
COLLIDER_MAP   = os.environ.get('COLLIDER_MAP', '')          # "nodeIdx:primIdx=mode,..." per-object collider picked in
_COLMAP = {}                                                 #   the app's 3D view; same key space as EXCLUDE_PRIMS.
#   Rationale: one global mode forces all-or-nothing. A warehouse spends 24% of its collision budget on hanging
#   ropes nobody can touch, while the walls/floor/ceiling that actually carry the player are 2%. Per-object turns
#   a blunt switch into a budget. Empty map => byte-identical to the pre-feature behaviour (root box stays root box).
for _tok in COLLIDER_MAP.split(','):
    _tok = _tok.strip()
    if _tok:
        try:
            _k, _v = _tok.split('='); _n, _p = _k.split(':'); _v = _v.strip().lower()
            if _v not in ('none', 'box', 'convex', 'mesh'): raise ValueError(f"bad mode {_v!r}")
            _COLMAP[(int(_n), int(_p))] = _v
        except Exception as _e:
            print(f"[collider-map] bad token {_tok!r} ignored ({_e})")
VERTEX_COLOR   = os.environ.get('VERTEX_COLOR', '0') != '0'  # use the mold's unlit vertex-colour shader + write COLOR_0
VC_SHADER      = 'R18SV/VertexColorUnlit'                    # shader name to look up in the mold (see MOLD_SPEC vertexcolor)
EXCLUDE_PRIMS  = os.environ.get('EXCLUDE_PRIMS', '')         # "nodeIdx:primIdx,..." meshes deleted in the app's 3D view;
_EXCL = set()                                                #   skipped everywhere (geometry, bounds, colliders)
for _tok in EXCLUDE_PRIMS.split(','):
    _tok = _tok.strip()
    if _tok:
        try:
            _n, _p = _tok.split(':'); _EXCL.add((int(_n), int(_p)))
        except Exception:
            print(f"[exclude] bad token {_tok!r} ignored")
TEX_AUX_MAX    = int(os.environ.get('TEX_AUX_MAX', '0'))     # max edge when slimming a slot; 0 = no slimming at all.
TEX_SLIM_SET   = set(s.strip() for s in os.environ.get('TEX_SLIM', 'normal,spec').split(',') if s.strip())
#   per-SLOT slimming: user ticks which map types to downscale. 'normal' = normal maps, 'spec' = metallic-gloss /
#   spec-gloss maps. Albedo/emission are never offered (kept full for fidelity). Default both when only TEX_AUX_MAX set.
OVERRIDES      = os.environ.get('OVERRIDES', '')
_OVR = {}
if OVERRIDES and os.path.exists(OVERRIDES):
    try: _OVR = (json.load(open(OVERRIDES, encoding='utf-8')) or {}).get('materials', {}) or {}
    except Exception as _e: print(f"[override] failed to read {OVERRIDES}: {_e}")
_OVR_SIG = hashlib.md5(json.dumps(_OVR, sort_keys=True).encode()).hexdigest()[:8] if _OVR else ''
def _ovr_color(c):
    """A material-override color may arrive as a [r,g,b,a] float list OR a '#rrggbb[aa]' hex string (the app
    sends hex, which the three.js preview parses natively); normalize both to a float list here."""
    if isinstance(c, str):
        h = c.lstrip('#')
        try: return [int(h[i:i+2], 16) / 255.0 for i in (0, 2, 4)] + ([int(h[6:8], 16) / 255.0] if len(h) >= 8 else [1.0])
        except Exception: return [1.0, 1.0, 1.0, 1.0]
    return c
# CAB-seed suffix: empty at defaults (preserves existing per-output CABs), unique when settings differ
_ORIENT_SUFFIX = '|ff2' + ('' if NORMALIZE else '|n0') + ('' if not ORIENT_YAW else f'|y{ORIENT_YAW}') \
               + ('' if not (POS_X or POS_Y or POS_Z) else f'|p{POS_X},{POS_Y},{POS_Z}') \
               + ('' if not ANIM_INDEX else f'|a{ANIM_INDEX}') \
               + ('|pp' if PINGPONG else '') \
               + ('|vc' if VERTEX_COLOR else '') \
               + ('|fo' if FORCE_OPAQUE else '') \
               + (f'|ov{_OVR_SIG}' if _OVR_SIG else '') \
               + ('' if COLLIDER == 'none' else f'|c{COLLIDER}') \
               + ('|bs' if BLENDSHAPE else '') \
               + ('' if not _COLMAP else '|cm' + ','.join(f'{a}:{b}={v}' for (a, b), v in sorted(_COLMAP.items()))) \
               + ('' if not TEX_AUX_MAX else f'|t{TEX_AUX_MAX}_{",".join(sorted(TEX_SLIM_SET))}') \
               + ('' if not _EXCL else '|x' + ','.join(f'{a}:{b}' for a, b in sorted(_EXCL)))
F = np.diag([1.0, 1.0, -1.0, 1.0])   # glTF(RH) <-> Unity(LH) z-flip


# ============================================================ MOLD ADAPTER
class Mold:
    """Wraps the master-mold bundle. Holds the SerializedFile we mutate + write out.
    Exposes every donor the generator needs, by type and by name, so the generator
    has zero dependency on R18SV content or the goalkeeper REF clip."""
    def __init__(self, path):
        self.env = UnityPy.load(path)
        self.sf  = [v for v in self.env.file.files.values() if isinstance(v, SerializedFile)][0]
        self.objs = self.sf.objects
        # first-of-type donor index
        self._bytype = {}
        for pid, o in self.objs.items():
            self._bytype.setdefault(o.type.name, o)
        # name indices for the disambiguated donors
        self._shaders = {}   # shader name -> pid
        self._tex = {}       # tex name -> ObjectReader
        self._mat = {}       # mat name -> ObjectReader
        self._mesh = None
        for o in self.objs.values():
            tn = o.type.name
            if tn == 'Shader':
                d = o.read(); pf = getattr(d, 'm_ParsedForm', None)
                nm = getattr(pf, 'm_Name', None) if pf else getattr(d, 'm_Name', None)
                if nm: self._shaders[nm] = o.path_id
            elif tn == 'Texture2D':
                self._tex[o.read_typetree().get('m_Name')] = o
            elif tn == 'Material':
                self._mat[o.read_typetree().get('m_Name')] = o
            elif tn == 'Mesh':
                self._mesh = o
        self._next = [max(k for k in self.objs if k > 0) + 1000]
        self.trees = {}   # pid -> saved typetree (clones can't be re-read: read_typetree returns donor data)

    # --- donor accessors ---
    def donor(self, typename):
        return self._bytype[typename]

    def shader_pid(self, name='Standard'):
        if name in self._shaders: return self._shaders[name]
        # tolerant match (e.g. 'Standard (Specular setup)')
        for k, v in self._shaders.items():
            if k == name: return v
        raise KeyError(f"shader {name!r} not in mold; have {list(self._shaders)}")

    def tex_donor(self, kind):
        """kind: 'color' (m_LightmapFormat=0) or 'normal' (m_LightmapFormat=3)."""
        want = 3 if kind == 'normal' else 0
        for o in self._tex.values():
            if o.read_typetree().get('m_LightmapFormat') == want:
                return o
        raise KeyError(f"no {kind} texture donor in mold")

    def mat_donor(self, workflow='metallic'):
        """workflow: 'metallic' -> Standard; 'specular' -> Standard (Specular setup)."""
        std = self.shader_pid('Standard')
        spec = self._shaders.get('Standard (Specular setup)')
        want = spec if workflow == 'specular' else std
        for o in self._mat.values():
            if o.read_typetree()['m_Shader']['m_PathID'] == want:
                return o
        return self._bytype['Material']

    def mesh_donor(self):
        return self._mesh

    def clip_wrapper(self):
        """Model-independent muscle-wrapper scalars from the mold's baked clip.
        Replaces the goalkeeper REF dependency (handoff #2)."""
        ct = self.donor('AnimationClip').read_typetree()
        mc = ct['m_MuscleClip']
        return {
            'm_IndexArray': mc['m_IndexArray'],
            'm_ValueArrayReferencePose': mc.get('m_ValueArrayReferencePose', []),
            'm_DeltaPose': mc['m_DeltaPose'],
            'm_StartX': mc['m_StartX'], 'm_StopX': mc['m_StopX'],
            'm_LeftFootStartX': mc.get('m_LeftFootStartX', mc['m_StartX']),
            'm_RightFootStartX': mc.get('m_RightFootStartX', mc['m_StartX']),
            'm_MuscleClipSize': ct.get('m_MuscleClipSize', 0) or 2848,
        }

    # --- plumbing ---
    def newpid(self):
        self._next[0] += 1; return self._next[0]
    def clone(self, d_obj, pid=None):
        if pid is None: pid = self.newpid()
        c = copy.copy(d_obj); c.path_id = pid; return c
    def install(self, c, tree):
        c.save_typetree(tree); self.objs[c.path_id] = c; self.trees[c.path_id] = tree; return c.path_id

    def rename_cab(self, seed):
        """Give this output a UNIQUE internal CAB archive name + drop the orphan .resS.
        Every output is cloned from one mold, so they all inherit the mold's CAB name;
        VAM keys loaded bundles by that internal name and rejects a second one with the
        same CAB as a duplicate ('Not valid'). A per-output CAB (hash of the asset name)
        lets generated CUAs coexist in one session. The .resS is unreferenced (all our
        meshes/textures are inline) so it's dropped as dead mold residue."""
        bf = self.env.file
        new = 'CAB-' + hashlib.md5(seed.encode('utf-8')).hexdigest()
        newfiles = {}
        for k, v in bf.files.items():
            if k.endswith('.resS'):
                continue   # orphan after GC; nothing references it
            if isinstance(v, SerializedFile): v.name = new
            newfiles[new] = v
        bf.files = newfiles
        return new

    def write(self, out):
        with open(out, 'wb') as f:
            f.write(self.env.file.save(packer="lz4"))


def P(pid): return {'m_FileID': 0, 'm_PathID': pid}


# ============================================================ GLB PARSE
# Per-glb state — set by parse_glb() per file (sequential). Not loaded at import (enables batch).
g = None; blob = None; parent = {}; world = {}
sys.setrecursionlimit(100000)   # deep node hierarchies (mechanical_city etc.)

_COMP = {5120: 'b', 5121: 'B', 5122: 'h', 5123: 'H', 5125: 'I', 5126: 'f'}
_NCOMP = {'SCALAR': 1, 'VEC2': 2, 'VEC3': 3, 'VEC4': 4, 'MAT4': 16}

def acc(idx):
    """Read a glTF accessor.

    Three cases the naive 'frombuffer the bufferView' version gets silently wrong — silently, because each
    produces plausible numbers rather than an error:
      * byteStride  — legal on vertex attributes. 59 of 60 library models set it, but always equal to the
                      packed element size, so packed reads happened to be right. Genuinely interleaved data
                      (stride > element) would read neighbouring attributes as if they were this one.
      * sparse      — base values overridden at listed indices. Zero library models use it today, but it is
                      the standard encoding for morph targets, which is exactly what we are about to read.
      * no bufferView — legal ONLY with sparse: the base is all zeros. The old code raised TypeError here.
    """
    a = g.accessors[idx]
    comp = _COMP[a.componentType]; nc = _NCOMP[a.type]
    dt = np.dtype('<' + comp); esz = dt.itemsize * nc

    if a.bufferView is None:
        arr = np.zeros((a.count, nc), dtype=dt)          # sparse-only accessor: implicit all-zero base
    else:
        bv = g.bufferViews[a.bufferView]
        off = (bv.byteOffset or 0) + (a.byteOffset or 0)
        stride = bv.byteStride or esz
        if stride == esz:
            arr = np.frombuffer(blob, dtype=dt, count=a.count * nc, offset=off).reshape(a.count, nc)
        elif a.count:
            # interleaved: rows sit `stride` bytes apart; only the leading esz bytes of each are ours
            raw = np.frombuffer(blob, dtype=np.uint8, count=(a.count - 1) * stride + esz, offset=off)
            arr = np.lib.stride_tricks.as_strided(raw, shape=(a.count, esz), strides=(stride, 1)).copy()
            arr = arr.view(dt).reshape(a.count, nc)
        else:
            arr = np.zeros((0, nc), dtype=dt)

    sp = a.sparse
    if sp is not None and getattr(sp, 'count', 0):
        ibv = g.bufferViews[sp.indices.bufferView]
        ioff = (ibv.byteOffset or 0) + (sp.indices.byteOffset or 0)
        sidx = np.frombuffer(blob, dtype=np.dtype('<' + _COMP[sp.indices.componentType]),
                             count=sp.count, offset=ioff).astype(np.int64)
        vbv = g.bufferViews[sp.values.bufferView]
        voff = (vbv.byteOffset or 0) + (sp.values.byteOffset or 0)
        svals = np.frombuffer(blob, dtype=dt, count=sp.count * nc, offset=voff).reshape(sp.count, nc)
        arr = arr.copy()                                  # frombuffer views are read-only
        arr[sidx] = svals

    if a.normalized and comp in ('b', 'B', 'h', 'H'):
        arr = arr.astype(np.float64) / np.iinfo(np.dtype(comp)).max
    return arr

def node_local_mat(n):
    if n.matrix: return np.array(n.matrix, dtype=np.float64).reshape(4, 4).T
    M = np.eye(4)
    if n.scale: M = M @ np.diag([*n.scale, 1.0])
    if n.rotation:
        x, y, z, w = n.rotation
        R = np.array([[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w), 0],
                      [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w), 0],
                      [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y), 0], [0, 0, 0, 1]])
        M = R @ M
    if n.translation:
        T = np.eye(4); T[:3, 3] = n.translation; M = T @ M
    return M

def mat_to_trs(M):
    t = M[:3, 3].copy(); sx, sy, sz = [np.linalg.norm(M[:3, i]) for i in range(3)]
    if np.linalg.det(M[:3, :3]) < 0: sx = -sx
    div = np.array([sx, sy, sz]); div[np.abs(div) < 1e-12] = 1e-12   # degenerate (zero-scale) node guard
    R = M[:3, :3] / div; tr = R[0, 0] + R[1, 1] + R[2, 2]
    if tr > 0:
        S = np.sqrt(tr + 1) * 2; w = .25 * S; x = (R[2, 1] - R[1, 2]) / S; y = (R[0, 2] - R[2, 0]) / S; z = (R[1, 0] - R[0, 1]) / S
    elif R[0, 0] > R[1, 1] and R[0, 0] > R[2, 2]:
        S = np.sqrt(1 + R[0, 0] - R[1, 1] - R[2, 2]) * 2; w = (R[2, 1] - R[1, 2]) / S; x = .25 * S; y = (R[0, 1] + R[1, 0]) / S; z = (R[0, 2] + R[2, 0]) / S
    elif R[1, 1] > R[2, 2]:
        S = np.sqrt(1 + R[1, 1] - R[0, 0] - R[2, 2]) * 2; w = (R[0, 2] - R[2, 0]) / S; x = (R[0, 1] + R[1, 0]) / S; y = .25 * S; z = (R[1, 2] + R[2, 1]) / S
    else:
        S = np.sqrt(1 + R[2, 2] - R[0, 0] - R[1, 1]) * 2; w = (R[1, 0] - R[0, 1]) / S; x = (R[0, 2] + R[2, 0]) / S; y = (R[1, 2] + R[2, 1]) / S; z = .25 * S
    return t, (x, y, z, w), (sx, sy, sz)

def npath(ni):
    ch = []; x = ni
    while x is not None: ch.append(g.nodes[x].name); x = parent.get(x)
    return "/".join(reversed(ch))
def crc(s): return zlib.crc32(s.encode('utf-8')) & 0xFFFFFFFF

def walk(ni, par):
    M = par @ node_local_mat(g.nodes[ni]); world[ni] = M
    for c in (g.nodes[ni].children or []): walk(c, M)

def parse_glb(glb_path):
    """Load a glb and (re)build per-glb global state (g/blob/parent/world). Sequential use only."""
    global g, blob, parent, world
    g = pygltflib.GLTF2().load(glb_path); blob = g.binary_blob()
    parent = {}
    for ni, n in enumerate(g.nodes):
        for c in (n.children or []): parent[c] = ni
    world = {}
    for r in g.scenes[g.scene or 0].nodes: walk(r, np.eye(4))


def detect_type():
    # Only pure-static (no skin, no animation) takes the flatten path; everything else — skinned,
    # rigid, or hybrid — goes through the unified hierarchy/animated path (preserves node tree).
    has_skin = bool(g.skins) and any(n.mesh is not None and n.skin is not None for n in g.nodes)
    if not has_skin and not g.animations: return 'static'
    return 'animated'

def detect_features():
    """Scan the parsed glb for features lossy/unsupported in the Unity-2018 Standard pipeline.
    Returns report notes — turns silent 'looks wrong' into explicit 'why' (type-1 / data / lossy)."""
    notes = []
    n_img = len(g.images or [])
    mat_exts = set()
    for mtl in (g.materials or []):
        for e in (mtl.extensions or {}): mat_exts.add(e)
    has_vcolor = any(pr.attributes.COLOR_0 is not None for msh in (g.meshes or []) for pr in msh.primitives)
    nontri = sum(1 for msh in (g.meshes or []) for pr in msh.primitives if pr.mode not in (None, 4))
    if nontri:
        notes.append(f'PARTIAL: {nontri} non-triangle (line/point) primitive(s) skipped')
    n_mask = sum(1 for mtl in (g.materials or []) if (mtl.alphaMode or 'OPAQUE') == 'MASK')
    n_blend = sum(1 for mtl in (g.materials or []) if (mtl.alphaMode or 'OPAQUE') == 'BLEND')
    if n_mask:
        notes.append(f'NOTE: {n_mask} alpha-cutout (MASK) material(s) - rendered as cutout; tune _Cutoff in 微调层 if edges look off')
    if n_blend:
        notes.append(f'NOTE: {n_blend} alpha-blend (BLEND) material(s) - rendered transparent; dense overlapping transparency may show sort artifacts (real-time limit)')
    n_ds_alpha = sum(1 for mtl in (g.materials or [])
                     if getattr(mtl, 'doubleSided', False) and (mtl.alphaMode or 'OPAQUE') != 'OPAQUE')
    if n_ds_alpha and TWO_SIDED == 'off':
        notes.append(f'CANDIDATE: {n_ds_alpha} double-sided transparent material(s) - currently single-sided (set TWO_SIDED=alpha, or pick per-material in 微调层)')
    anim_paths = set()
    for an in (g.animations or []):
        for ch in an.channels: anim_paths.add(ch.target.path)
    if 'KHR_materials_transmission' in mat_exts:
        notes.append('UNSUPPORTED: transmission/refraction - Unity Standard cannot refract (water/glass renders opaque-ish)')
    if 'KHR_materials_clearcoat' in mat_exts:
        notes.append('IGNORED: clearcoat layer - not represented (cosmetic)')
    if has_vcolor and n_img == 0:
        notes.append('LOSSY: texture-less + vertex-colored - Standard ignores vertex colors; color may be missing (stylized/terrain)')
    elif has_vcolor:
        notes.append('NOTE: vertex colors present but not displayed (Standard ignores them); textures still apply')
    if n_img == 0 and not has_vcolor:
        notes.append('NOTE: 0 textures - flat factor colors only (possibly an incomplete export)')
    if 'weights' in anim_paths:
        if not BLENDSHAPE:
            notes.append('UNSUPPORTED: morph-target (blendshape) animation - not converted')
    if len(g.animations or []) > 1:
        names = [a.name or f'anim{i}' for i, a in enumerate(g.animations)]
        sel = max(0, min(ANIM_INDEX, len(names) - 1))
        notes.append(f'NOTE: {len(names)} animations {names} - baking index {sel} ({names[sel]!r}); set ANIM_INDEX to pick another')
    return notes


# ============================================================ TEXTURE / MATERIAL (shared)
def img_pil(ti):
    # ti is a glTF TEXTURE index -> resolve to its IMAGE via texture.source (NOT 1:1 in every export!).
    # Open3DLab/Blender exports sometimes point a material at a texture/image index that doesn't exist;
    # return None so the material falls back to its factor colour instead of crashing the whole convert.
    texs = g.textures or []
    if ti is None or ti < 0 or ti >= len(texs): return None
    src = getattr(texs[ti], 'source', None)
    if src is None or src < 0 or src >= len(g.images or []): return None
    im = g.images[src]; bv = g.bufferViews[im.bufferView]; off = bv.byteOffset or 0
    return Image.open(io.BytesIO(blob[off:off + bv.byteLength]))
def tex_base(i):
    p = img_pil(i); return p.convert("RGBA") if p is not None else None
def tex_normal(i):
    p = img_pil(i)
    if p is None: return None
    a = np.asarray(p.convert("RGB")); o = np.zeros((*a.shape[:2], 4), np.uint8)
    o[..., 0] = 255; o[..., 1] = a[..., 1]; o[..., 2] = 255; o[..., 3] = a[..., 0]   # DXT5nm A=x G=y
    return Image.fromarray(o, "RGBA")
def tex_mr(i, mf, rf):
    p = None if i is None else img_pil(i)
    if p is None: a = np.full((4, 4, 3), 255, np.uint8)
    else:
        a = np.asarray(p.convert("RGB"))
        if a.shape[0] < 4 or a.shape[1] < 4:
            a = np.tile(a.reshape(-1, 1, 3)[:1, :1], (4, 4, 1)) if a.size else np.full((4, 4, 3), 255, np.uint8)
    o = np.zeros((*a.shape[:2], 4), np.uint8)
    o[..., 0] = np.clip(a[..., 2] * mf * METALLIC_BOOST, 0, 255).astype(np.uint8)      # R=metallic
    o[..., 3] = np.clip((1 - np.clip(a[..., 1] / 255 * rf, 0, 1)) * 255, 0, SMOOTHNESS_MAX * 255).astype(np.uint8)  # A=smoothness
    return Image.fromarray(o, "RGBA")
def tex_specgloss(i, glossF):
    # spec-gloss approx in metallic Standard: metallic=0, smoothness = specGloss.alpha * glossF
    p = None if i is None else img_pil(i)
    if p is None: g_a = np.full((4, 4), int(glossF * 255), np.uint8)
    else:
        a = np.asarray(p.convert("RGBA"))
        if a.shape[0] < 4 or a.shape[1] < 4:
            a = np.tile(a.reshape(-1, 1, 4)[:1, :1], (4, 4, 1)) if a.size else np.full((4, 4, 4), 255, np.uint8)
        g_a = (a[..., 3].astype(float) * glossF).astype(np.uint8)
    o = np.zeros((*g_a.shape, 4), np.uint8)
    o[..., 0] = 0; o[..., 3] = np.clip(g_a, 0, int(SMOOTHNESS_MAX * 255)).astype(np.uint8)
    return Image.fromarray(o, "RGBA")

def _slim(pil, kind):
    """Downscale an AUX map of the given slot kind ('normal' | 'spec') to TEX_AUX_MAX max edge, rounded to a
    multiple of 4 (DXT requirement) — only if the user ticked that slot (kind in TEX_SLIM_SET). Albedo/emission
    never pass through here. No-op when TEX_AUX_MAX==0 or the slot isn't selected."""
    if not TEX_AUX_MAX or kind not in TEX_SLIM_SET or max(pil.width, pil.height) <= TEX_AUX_MAX: return pil
    s = TEX_AUX_MAX / max(pil.width, pil.height)
    nw = max(4, (int(pil.width * s) // 4) * 4); nh = max(4, (int(pil.height * s) // 4) * 4)
    return pil.resize((nw, nh), Image.LANCZOS)


class Builder:
    """Holds the per-run caches and the texture/material builders bound to a mold."""
    def __init__(self, mold):
        self.m = mold
        self.std_pid = mold.shader_pid('Standard')
        self.vc_pid = None
        if VERTEX_COLOR:
            try: self.vc_pid = mold.shader_pid(VC_SHADER)
            except KeyError:
                print(f"   ! VERTEX_COLOR set but mold has no {VC_SHADER!r} shader -> Standard fallback (renders grey). Add it per MOLD_SPEC vertexcolor.")
        self.tex_color = mold.tex_donor('color')
        self.tex_norm = mold.tex_donor('normal')
        self.mat_tpl = mold.mat_donor('metallic').read_typetree()
        self.tcache = {}
        self.mat_pids = {}

    def mktex(self, pil, name, srgb, fmt, donor, lm):
        pid = self.m.newpid(); c = self.m.clone(donor, pid); self.m.objs[pid] = c
        t = c.read(); t.m_Name = name; t.set_image(pil, target_format=fmt, mipmap_count=1)
        t.m_ColorSpace = 1 if srgb else 0; t.m_LightmapFormat = lm; t.save()
        return pid

    def gtex(self, i, kind):
        if i is None: return 0
        k = (i, kind)
        if k in self.tcache: return self.tcache[k]
        pil = tex_base(i) if kind in ('base', 'base_alpha', 'emission') else tex_normal(i)
        if pil is None:   # broken / out-of-range texture reference -> no texture, material shows its factor colour
            self.tcache[k] = 0; return 0
        if kind == 'base':
            pid = self.mktex(_slim(pil, 'albedo'), f"base_{i}", True, TextureFormat.DXT1, self.tex_color, 0)
        elif kind == 'base_alpha':   # alpha-test/blend materials: DXT5 keeps the albedo alpha channel
            pid = self.mktex(_slim(pil, 'albedo'), f"basea_{i}", True, TextureFormat.DXT5, self.tex_color, 0)
        elif kind == 'emission':     # emission map kept full (own slot, never offered for slimming)
            pid = self.mktex(pil, f"emi_{i}", True, TextureFormat.DXT1, self.tex_color, 0)
        else:
            pid = self.mktex(_slim(pil, 'normal'), f"nrm_{i}", False, TextureFormat.DXT5, self.tex_norm, 3)
        self.tcache[k] = pid; return pid

    def gmr(self, i, mf, rf):
        k = ('mr', i, round(mf, 3), round(rf, 3))
        if k in self.tcache: return self.tcache[k]
        pid = self.mktex(_slim(tex_mr(i, mf, rf), 'spec'), f"mr_{i}", False, TextureFormat.DXT5, self.tex_color, 0)
        self.tcache[k] = pid; return pid

    def gsg(self, i, glossF):
        k = ('sg', i, round(glossF, 3))
        if k in self.tcache: return self.tcache[k]
        pid = self.mktex(_slim(tex_specgloss(i, glossF), 'spec'), f"sg_{i}", False, TextureFormat.DXT5, self.tex_color, 0)
        self.tcache[k] = pid; return pid

    def build_materials(self, opaque=True, force_opaque=False):
        for mi, mat in enumerate(g.materials):
            am = (getattr(mat, 'alphaMode', None) or 'OPAQUE')   # OPAQUE | MASK (cutout) | BLEND
            # force_opaque (animated/skinned path): many models spuriously mark SOLID surfaces BLEND (the albedo
            # alpha is just atlas-padding, never sampled) — honoring it turns the body/shoes/hair transparent.
            if force_opaque: am = 'OPAQUE'
            mov = _OVR.get(mat.name) or _OVR.get(str(mi)) or {}   # per-material override (Advanced editor); wins over force_opaque
            if mov.get('mode'): am = {'opaque': 'OPAQUE', 'cutout': 'MASK', 'fade': 'BLEND', 'blend': 'BLEND'}.get(str(mov['mode']).lower(), am)
            base_kind = 'base_alpha' if am != 'OPAQUE' else 'base'   # alpha modes need DXT5 to keep albedo alpha
            pbr = mat.pbrMetallicRoughness
            nm = getattr(mat.normalTexture, 'index', None) if mat.normalTexture else None
            em = getattr(mat.emissiveTexture, 'index', None) if getattr(mat, 'emissiveTexture', None) else None
            sg = (mat.extensions or {}).get('KHR_materials_pbrSpecularGlossiness')
            if sg:   # spec-gloss workflow (metallic Standard approximation; see note in handoff)
                bc = sg['diffuseTexture']['index'] if sg.get('diffuseTexture') else None
                sgi = sg['specularGlossinessTexture']['index'] if sg.get('specularGlossinessTexture') else None
                glossF = sg.get('glossinessFactor', 1.0); colf = sg.get('diffuseFactor', [1, 1, 1, 1]); mf = 0.0
                if 'smoothness' in mov: glossF = float(mov['smoothness'])
                if 'color' in mov: colf = _ovr_color(mov['color'])
                base_p = self.gtex(bc, base_kind); nrm_p = self.gtex(nm, 'nrm'); mr_p = self.gsg(sgi, glossF)
                smooth0 = float(glossF)
            else:    # metallic-roughness
                bc = getattr(pbr.baseColorTexture, 'index', None) if pbr and pbr.baseColorTexture else None
                mr = getattr(pbr.metallicRoughnessTexture, 'index', None) if pbr and pbr.metallicRoughnessTexture else None
                mf = pbr.metallicFactor if pbr and pbr.metallicFactor is not None else 1.0
                rf = pbr.roughnessFactor if pbr and pbr.roughnessFactor is not None else 1.0
                colf = pbr.baseColorFactor if pbr and pbr.baseColorFactor else [1, 1, 1, 1]
                if 'metallic' in mov: mf = float(mov['metallic'])
                if 'smoothness' in mov: rf = 1.0 - float(mov['smoothness'])
                if 'color' in mov: colf = _ovr_color(mov['color'])
                base_p = self.gtex(bc, base_kind); nrm_p = self.gtex(nm, 'nrm'); mr_p = self.gmr(mr, mf, rf)
                smooth0 = 1.0 - float(rf)
            emi_p = self.gtex(em, 'emission') if em is not None else 0
            ecolf = getattr(mat, 'emissiveFactor', None) or [0, 0, 0]
            if 'emission' in mov: ecolf = _ovr_color(mov['emission'])
            if 'emissionIntensity' in mov: ecolf = [float(c) * float(mov['emissionIntensity']) for c in ecolf]

            tt = copy.deepcopy(self.mat_tpl)
            tt['m_Name'] = mat.name or f"mat{mi}"
            tt['m_Shader'] = P(self.vc_pid if (VERTEX_COLOR and self.vc_pid) else self.std_pid)   # unlit vertex-colour shader
            kw = []
            if nrm_p: kw.append('_NORMALMAP')
            if mr_p:  kw.append('_METALLICGLOSSMAP')
            if emi_p or any(c > 0 for c in ecolf): kw.append('_EMISSION')
            if am == 'MASK':  kw.append('_ALPHATEST_ON')    # variant compiled via the mold's Cutout material
            if am == 'BLEND': kw.append('_ALPHABLEND_ON')   # variant compiled via the mold's Fade material
            tt['m_ShaderKeywords'] = ' '.join(kw)
            sp = tt['m_SavedProperties']; nt = []
            for te in sp['m_TexEnvs']:
                n = te[0]; v = dict(te[1])
                v['m_Scale'] = dict(v.get('m_Scale', {'x': 1.0, 'y': 1.0})); v['m_Offset'] = {'x': 0.0, 'y': 0.0}
                tp = (base_p if n == '_MainTex' else mr_p if n == '_MetallicGlossMap'
                      else nrm_p if n == '_BumpMap' else emi_p if n == '_EmissionMap' else 0)
                v['m_Texture'] = P(tp); nt.append((n, v))
            sp['m_TexEnvs'] = nt
            ov = {'_Metallic': float(mf), '_Glossiness': float(smooth0), '_GlossMapScale': 1.0,
                  '_SmoothnessTextureChannel': 0.0, '_BumpScale': float(mov.get('normalScale', 1.0)), '_UVSec': 0.0}
            if am == 'MASK':       # Cutout: alpha-test, opaque blending, ZWrite on, AlphaTest queue
                ov.update({'_Mode': 1.0, '_SrcBlend': 1.0, '_DstBlend': 0.0, '_ZWrite': 1.0,
                           '_Cutoff': float(mov.get('cutoff', getattr(mat, 'alphaCutoff', None) or 0.5))})
                rq = 2450
            elif am == 'BLEND':    # Fade: SrcAlpha/OneMinusSrcAlpha, ZWrite off, Transparent queue
                ov.update({'_Mode': 2.0, '_SrcBlend': 5.0, '_DstBlend': 10.0, '_ZWrite': 0.0})
                rq = 3000
            else:
                if opaque: ov.update({'_Mode': 0.0, '_SrcBlend': 1.0, '_DstBlend': 0.0, '_ZWrite': 1.0})
                rq = -1
            sp['m_Floats'] = [(n, ov.get(n, val)) for (n, val) in [(f[0], f[1]) for f in sp['m_Floats']]]
            nc = []
            for c in sp['m_Colors']:
                n = c[0]; v = dict(c[1])
                if n == '_Color': v.update(r=float(colf[0]), g=float(colf[1]), b=float(colf[2]), a=float(colf[3]) if len(colf) > 3 else 1.0)
                if n == '_EmissionColor': v.update(r=float(ecolf[0]), g=float(ecolf[1]), b=float(ecolf[2]), a=1.0)
                nc.append((n, v))
            sp['m_Colors'] = nc
            tt['m_CustomRenderQueue'] = rq
            tt['stringTagMap'] = ([('RenderType', 'TransparentCutout')] if am == 'MASK'   # list-of-pairs, not dict
                                  else [('RenderType', 'Transparent')] if am == 'BLEND' else {})
            if 'm_LightmapFlags' in tt: tt['m_LightmapFlags'] = 4
            pid = self.m.install(self.m.clone(self.m.donor('Material')), tt)
            self.mat_pids[mi] = pid
        print(f"materials {len(self.mat_pids)}, textures {len(self.tcache)}")


def read_col(pr):
    """COLOR_0 vertex colours as n x4 float (acc() already normalizes uint8/16); pad VEC3->VEC4. None unless
    VERTEX_COLOR mode and the primitive actually has colours."""
    if not VERTEX_COLOR or getattr(pr.attributes, 'COLOR_0', None) is None: return None
    c = acc(pr.attributes.COLOR_0).astype(np.float32)
    if c.shape[1] == 3: c = np.c_[c, np.ones(len(c), np.float32)]
    return np.ascontiguousarray(c[:, :4], np.float32)

def write_mesh(m, mesh_tpl, name, pos, nrm, tan, uv, idx, skin=None, col=None, shapes=None):
    """Build a Mesh typetree. Default stride48 pos/normal/tangent/uv0; with col (n x4 RGBA float) stride64 adds
    the COLOR_0 channel (m_Channels[3]). skin=(skinlist,bindpose,bonehash,roothash) or None."""
    n = len(pos)
    if col is None:
        vb = np.zeros((n, 12), np.float32); vb[:, 0:3] = pos; vb[:, 3:6] = nrm; vb[:, 6:10] = tan; vb[:, 10:12] = uv
    else:   # interleave colour at offset 40 (dim4), push uv0 to offset 56
        vb = np.zeros((n, 16), np.float32); vb[:, 0:3] = pos; vb[:, 3:6] = nrm; vb[:, 6:10] = tan; vb[:, 10:14] = col; vb[:, 14:16] = uv
    use32 = n > 65535
    ib = (idx.astype('<u4') if use32 else idx.astype('<u2')).tobytes()
    mn = pos.min(0); mx = pos.max(0); cen = (mx + mn) / 2; ext = (mx - mn) / 2
    aabb = {'m_Center': {'x': float(cen[0]), 'y': float(cen[1]), 'z': float(cen[2])},
            'm_Extent': {'x': float(ext[0]), 'y': float(ext[1]), 'z': float(ext[2])}}
    mt = copy.deepcopy(mesh_tpl); mt['m_Name'] = name
    ch = mt['m_VertexData']['m_Channels']
    for c in ch: c['stream'] = 0; c['offset'] = 0; c['format'] = 0; c['dimension'] = 0
    ch[0].update(offset=0, dimension=3); ch[1].update(offset=12, dimension=3); ch[2].update(offset=24, dimension=4)
    if col is None:
        ch[4].update(offset=40, dimension=2)
    else:
        ch[3].update(offset=40, dimension=4); ch[4].update(offset=56, dimension=2)   # color (float4) + uv0
    mt['m_VertexData']['m_VertexCount'] = n; mt['m_VertexData']['m_DataSize'] = vb.tobytes()
    mt['m_IndexFormat'] = 1 if use32 else 0; mt['m_IndexBuffer'] = list(ib)
    mt['m_SubMeshes'] = [{'firstByte': 0, 'indexCount': len(idx), 'topology': 0, 'baseVertex': 0,
                          'firstVertex': 0, 'vertexCount': n, 'localAABB': aabb}]
    mt['m_LocalAABB'] = aabb; mt['m_StreamData'] = {'offset': 0, 'size': 0, 'path': ''}
    if skin is None:
        for k in ('m_Skin', 'm_BindPose', 'm_BoneNameHashes'):
            if k in mt: mt[k] = []
    else:
        skinlist, bindpose, bonehash, roothash = skin
        mt['m_Skin'] = skinlist; mt['m_BindPose'] = bindpose
        mt['m_BoneNameHashes'] = bonehash; mt['m_RootBoneNameHash'] = roothash
    # BlendShapeData rides on the Mesh regardless of skinning; a boneless SkinnedMeshRenderer is enough to
    # drive it (verified in VAM: probe C). Always write the key so a donor's own value can never leak through.
    mt['m_Shapes'] = ({'vertices': shapes[0], 'shapes': shapes[1], 'channels': shapes[2], 'fullWeights': shapes[3]}
                      if shapes else {'vertices': [], 'shapes': [], 'channels': [], 'fullWeights': []})
    pid = m.install(m.clone(m.mesh_donor()), mt)
    return pid, aabb


def read_morph(pr, nverts):
    """glTF morph targets -> Unity BlendShapeData pieces, in Unity space.

    Deltas are displacements, so only the z-flip applies (no translation, and in the animated path verts stay
    in mesh space anyway). Only NON-ZERO deltas are stored — that is what BlendShapeVertex.index exists for,
    and a wind shape typically moves a fraction of the mesh.
    Returns (vertices, shapes, channels, fullWeights) or None when the primitive has no targets.
    """
    tgts = getattr(pr, 'targets', None) or []
    if not tgts: return None
    verts, shapes, channels = [], [], []
    for ti, tg in enumerate(tgts):
        tg = tg if isinstance(tg, dict) else {}
        dp = acc(tg['POSITION']).astype(np.float64) if tg.get('POSITION') is not None else np.zeros((nverts, 3))
        dn = acc(tg['NORMAL']).astype(np.float64) if tg.get('NORMAL') is not None else None
        dt = acc(tg['TANGENT']).astype(np.float64) if tg.get('TANGENT') is not None else None
        dp = dp.copy(); dp[:, 2] *= -1.0
        if dn is not None: dn = dn.copy(); dn[:, 2] *= -1.0
        if dt is not None: dt = dt[:, :3].copy(); dt[:, 2] *= -1.0
        mag = np.abs(dp).max(axis=1)
        if dn is not None: mag = np.maximum(mag, np.abs(dn).max(axis=1))
        if dt is not None: mag = np.maximum(mag, np.abs(dt).max(axis=1))
        moved = np.where(mag > 1e-7)[0]
        first = len(verts)
        for k in moved:
            verts.append({
                'vertex':  {'x': float(dp[k, 0]), 'y': float(dp[k, 1]), 'z': float(dp[k, 2])},
                'normal':  {'x': float(dn[k, 0]), 'y': float(dn[k, 1]), 'z': float(dn[k, 2])} if dn is not None
                           else {'x': 0.0, 'y': 0.0, 'z': 0.0},
                'tangent': {'x': float(dt[k, 0]), 'y': float(dt[k, 1]), 'z': float(dt[k, 2])} if dt is not None
                           else {'x': 0.0, 'y': 0.0, 'z': 0.0},
                'index': int(k)})
        shapes.append({'firstVertex': first, 'vertexCount': len(verts) - first,
                       'hasNormals': dn is not None, 'hasTangents': dt is not None})
        nm = f"morph{ti}"
        channels.append({'name': nm, 'nameHash': int(zlib.crc32(nm.encode())),
                         'frameIndex': ti, 'frameCount': 1})
    return verts, shapes, channels, [100.0] * len(tgts)


def needs_two_sided(matidx):
    """OPT-IN double-siding (TWO_SIDED env): 'alpha' = doubleSided + transparent materials only
    (foliage/leaves/cloth, where the back face is visible through transparency); 'all' = every
    doubleSided material; 'off' (default) = none. Case-by-case in practice, so never auto."""
    if matidx is None or matidx >= len(g.materials or []): return False
    mat = g.materials[matidx]
    movts = _OVR.get(mat.name) or _OVR.get(str(matidx)) or {}
    if 'twoSided' in movts: return bool(movts['twoSided'])   # per-material override (Advanced editor) wins
    if TWO_SIDED == 'off': return False
    if not getattr(mat, 'doubleSided', False): return False
    if TWO_SIDED == 'all': return True
    return (getattr(mat, 'alphaMode', None) or 'OPAQUE') != 'OPAQUE'   # 'alpha'

def two_side(pos, nrm, tan, uv, idx, col=None):
    """Append a back-facing copy: same positions, negated normals, flipped tangent handedness, reversed
    winding — so the surface renders correctly lit from both sides. Doubles verts + tris (and colours)."""
    n = len(pos)
    pos2 = np.concatenate([pos, pos])
    nrm2 = np.concatenate([nrm, -nrm])
    t2 = tan.copy(); t2[:, 3] = -t2[:, 3]
    tan2 = np.concatenate([tan, t2])
    uv2 = np.concatenate([uv, uv])
    col2 = np.concatenate([col, col]) if col is not None else None
    back = idx.reshape(-1, 3)[:, [0, 2, 1]].reshape(-1).astype(np.int64) + n
    idx2 = np.concatenate([idx.astype(np.int64), back]).astype(np.uint32)
    return pos2, nrm2, tan2, uv2, idx2, col2


def add_mesh_collider(m, go_pid, mesh_pid, mode=None):
    """Per-mesh MeshCollider. m_Convex=True (hull, Unity caps at 255 polys, physics-friendlier) for 'convex';
    False = exact mesh (every triangle is a collision face — heavy for VAM physics on dense models).
    `mode` defaults to the global COLLIDER; the per-object map passes its own mode."""
    mc = m.newpid()
    ct = m.donor('MeshCollider').read_typetree()
    ct.update({'m_GameObject': P(go_pid), 'm_Mesh': P(mesh_pid), 'm_Convex': ((mode or COLLIDER) == 'convex'),
               'm_IsTrigger': False, 'm_Enabled': True})
    m.install(m.clone(m.donor('MeshCollider'), mc), ct)
    return mc

def add_box_collider(m, go_pid, mn, mx):
    """Cheap AABB BoxCollider (recommended for most props)."""
    bc = m.newpid(); cen = (mn + mx) / 2.0; sz = (mx - mn)
    bt = m.donor('BoxCollider').read_typetree()
    bt.update({'m_GameObject': P(go_pid), 'm_IsTrigger': False, 'm_Enabled': True,
               'm_Center': {'x': float(cen[0]), 'y': float(cen[1]), 'z': float(cen[2])},
               'm_Size': {'x': float(sz[0]), 'y': float(sz[1]), 'z': float(sz[2])}})
    m.install(m.clone(m.donor('BoxCollider'), bc), bt)
    return bc


# ============================================================ STATIC PATH
def build_static(m):
    b = Builder(m)
    # collect baked instances per material
    insts = []
    for ni, n in enumerate(g.nodes):
        if n.mesh is None: continue
        W = world[ni]; Nmat = np.linalg.inv(W[:3, :3]).T
        for pj, pr in enumerate(g.meshes[n.mesh].primitives):
            if (ni, pj) in _EXCL:
                continue   # mesh deleted in the app's 3D view
            if pr.mode not in (None, 4) or pr.attributes.POSITION is None or pr.indices is None:
                continue   # skip non-triangle (line/point) and non-indexed primitives
            pos = acc(pr.attributes.POSITION).astype(np.float64)
            pos = (W @ np.c_[pos, np.ones(len(pos))].T).T[:, :3]
            nrm = acc(pr.attributes.NORMAL).astype(np.float64) if pr.attributes.NORMAL is not None else np.zeros((len(pos), 3))
            nrm = (Nmat @ nrm.T).T; nrm /= np.linalg.norm(nrm, axis=1, keepdims=True) + 1e-9
            if pr.attributes.TANGENT is not None:
                t = acc(pr.attributes.TANGENT).astype(np.float64)
                txyz = (W[:3, :3] @ t[:, :3].T).T; txyz /= np.linalg.norm(txyz, axis=1, keepdims=True) + 1e-9
                tan = np.c_[txyz, t[:, 3]]
            else:
                tan = np.tile([1, 0, 0, 1], (len(pos), 1)).astype(np.float64)
            uv = acc(pr.attributes.TEXCOORD_0).astype(np.float64) if pr.attributes.TEXCOORD_0 is not None else np.zeros((len(pos), 2))
            idx = acc(pr.indices).astype(np.uint32).reshape(-1)
            insts.append([pr.material, pos, nrm, tan, uv, idx, read_col(pr), (ni, pj)])
    print(f"static: {len(insts)} mesh-instances, {len(g.materials)} materials, {len(g.images)} images"
          + (f"  ({len(_EXCL)} excluded)" if _EXCL else ""))
    if not insts:
        raise RuntimeError("no triangle geometry (all primitives are lines/points/non-indexed or excluded)")

    # normalize: scale to height (opt-out via NORMALIZE=0 keeps real size), center XZ, floor y=0, glTF->Unity
    allp = np.concatenate([i[1] for i in insts]); mn = allp.min(0); mx = allp.max(0); size = mx - mn
    s = (TARGET_HEIGHT / size[1]) if NORMALIZE else 1.0
    cx = (mn[0] + mx[0]) / 2 * s; cz = (mn[2] + mx[2]) / 2 * s; fy = mn[1] * s
    for it in insts:
        p = it[1] * s; p[:, 0] -= cx; p[:, 1] -= fy; p[:, 2] -= cz; p[:, 2] *= -1.0; it[1] = p
        it[2][:, 2] *= -1.0
        it[3][:, 2] *= -1.0; it[3][:, 3] *= -1.0
        it[4] = it[4].copy(); it[4][:, 1] = 1.0 - it[4][:, 1]
        it[5] = it[5].reshape(-1, 3)[:, [0, 2, 1]].reshape(-1)
    if True:   # ALWAYS rotate (verts centered/floored): +180 front-facing base + optional user yaw, about origin
        th = np.deg2rad(180.0 - ORIENT_YAW); ct, st = np.cos(th), np.sin(th)   # +180 base = front-facing fix (z-negate faces model backward); -ORIENT_YAW = Unity(LH) yaw opposite three.js(RH)
        Ry = np.array([[ct, 0.0, st], [0.0, 1.0, 0.0], [-st, 0.0, ct]])
        for it in insts:
            it[1] = it[1] @ Ry.T          # positions
            it[2] = it[2] @ Ry.T          # normals
            it[3][:, :3] = it[3][:, :3] @ Ry.T   # tangent xyz (w preserved)

    b.build_materials(force_opaque=FORCE_OPAQUE)
    mesh_tpl = m.mesh_donor().read_typetree()
    root_go = m.newpid(); root_tr = m.newpid(); child_trs = []; col_report = []
    for k, (matidx, pos, nrm, tan, uv, idx, col, pkey) in enumerate(insts):
        if needs_two_sided(matidx): pos, nrm, tan, uv, idx, col = two_side(pos, nrm, tan, uv, idx, col)
        mpid, _ = write_mesh(m, mesh_tpl, f"mesh_{k}", pos, nrm, tan, uv, idx, skin=None, col=col)
        go = m.newpid(); tr = m.newpid(); mf = m.newpid(); mr = m.newpid()
        comps = [{'component': P(tr)}, {'component': P(mf)}, {'component': P(mr)}]
        # Per-object collider: the map wins, else the global mode. A root-level AABB box and per-object colliders
        # are two different mechanisms for one outcome, so 'box' becomes PER-MESH as soon as a map is in play
        # (see the root_comps block below, which then stands down) — never both.
        cmode = _COLMAP.get(pkey, COLLIDER)
        if cmode in ('convex', 'mesh'):
            comps.append({'component': P(add_mesh_collider(m, go, mpid, cmode))})
        elif cmode == 'box' and _COLMAP:
            comps.append({'component': P(add_box_collider(m, go, pos.min(0), pos.max(0)))})
        col_report.append((pkey, cmode, len(idx) // 3))
        m.install(m.clone(m.donor('GameObject'), go), {
            'm_Component': comps, 'm_Layer': 0, 'm_Name': f"obj_{k}", 'm_Tag': 0, 'm_IsActive': True})
        m.install(m.clone(m.donor('Transform'), tr), {
            'm_GameObject': P(go), 'm_LocalRotation': {'x': 0.0, 'y': 0.0, 'z': 0.0, 'w': 1.0},
            'm_LocalPosition': {'x': 0.0, 'y': 0.0, 'z': 0.0}, 'm_LocalScale': {'x': 1.0, 'y': 1.0, 'z': 1.0},
            'm_Children': [], 'm_Father': P(root_tr)})
        m.install(m.clone(m.donor('MeshFilter'), mf), {'m_GameObject': P(go), 'm_Mesh': P(mpid)})
        mrt = m.donor('MeshRenderer').read_typetree()
        mrt['m_GameObject'] = P(go); mrt['m_Materials'] = [P(b.mat_pids.get(matidx, 0))]
        m.install(m.clone(m.donor('MeshRenderer'), mr), mrt)
        child_trs.append(tr)
    root_comps = [{'component': P(root_tr)}]
    if COLLIDER == 'box' and not _COLMAP:   # whole-model AABB — only when no per-object map is in play
        allp2 = np.concatenate([it[1] for it in insts])
        root_comps.append({'component': P(add_box_collider(m, root_go, allp2.min(0), allp2.max(0)))})
    m.install(m.clone(m.donor('GameObject'), root_go), {
        'm_Component': root_comps, 'm_Layer': 0, 'm_Name': NAME, 'm_Tag': 0, 'm_IsActive': True})
    m.install(m.clone(m.donor('Transform'), root_tr), {
        'm_GameObject': P(root_go), 'm_LocalRotation': {'x': 0.0, 'y': 0.0, 'z': 0.0, 'w': 1.0},
        'm_LocalPosition': {'x': POS_X, 'y': POS_Y, 'z': POS_Z},  # POS_X直传: 工具X=VAM CUA X(VAM +X=屏幕左),preview侧已对应翻X
        'm_LocalScale': {'x': 1.0, 'y': 1.0, 'z': 1.0},
        'm_Children': [P(t) for t in child_trs], 'm_Father': {'m_FileID': 0, 'm_PathID': 0}})
    total = sum(t for _, _, t in col_report)
    if COLLIDER == 'box' and not _COLMAP:
        # One AABB on the root — do NOT print a per-object line per mesh here, that would read as six boxes.
        print(f"   collider: ONE whole-model AABB box on the root (0 of {total} triangles are collision faces)")
    elif COLLIDER != 'none' or _COLMAP:
        # Prove it ran, and price it: an "exact mesh" line is the only one that costs collision triangles.
        exact = sum(t for _, mo, t in col_report if mo == 'mesh')
        for (ni, pj), mo, t in col_report:
            nm = (g.nodes[ni].name or f"node{ni}")
            print(f"   collider {ni}:{pj} {nm[:28]:<28} {mo:<7} {t:>7} tris" + ("" if mo == 'mesh' else "  (free)"))
        pct = (exact * 100.0 / total) if total else 0.0
        print(f"   collision budget: {exact} of {total} triangles are exact collision faces ({pct:.1f}%)")
    print(f"static: built {len(insts)} meshes under root '{NAME}'")
    return root_go


# ============================================================ ANIMATION (shared)
def _samp(times, t, v):
    o = np.zeros((len(times), v.shape[1]))
    for j in range(v.shape[1]): o[:, j] = np.interp(times, t, v[:, j])
    return o

def build_dense_clip(m, name, channels, dur):
    """Bake ordered channels into one DenseClip; muscle wrapper from mold (no REF dependency).
    channels: ordered list of (path_str, attribute, t_array, v_array).
              attribute 1=position(3 floats -> x,y,-z), 2=rotation(4 floats quat -> -x,-y,z,w)."""
    fps = 30.0; nframe = int(round(dur * fps)) + 1; times = np.arange(nframe) / fps
    gbind = []; cols = []
    for ch in channels:
        path, attr, t, v = ch[0], ch[1], ch[2], ch[3]
        kind = ch[4] if len(ch) > 4 else 'trs'
        if kind == 'bs':
            # Blendshape weight — encoding read off a Unity-baked golden sample, not inferred:
            #   attribute = crc32(shape name)  (identical to the mesh channel's nameHash)
            #   typeID    = 137 (SkinnedMeshRenderer),  customType = 20
            # customType 20 in particular was unguessable: the transform rows use 0, the mold's own clip 4.
            gbind.append({'path': crc(path), 'attribute': attr, 'script': {'m_FileID': 0, 'm_PathID': 0},
                          'typeID': 137, 'customType': 20, 'isPPtrCurve': 0})
            vc = v.astype(np.float64).reshape(-1, 1) * 100.0   # glTF weights are 0..1, Unity's are 0..100
            cols.append(_samp(times, t, vc))
            continue
        gbind.append({'path': crc(path), 'attribute': attr, 'script': {'m_FileID': 0, 'm_PathID': 0},
                      'typeID': 4, 'customType': 0, 'isPPtrCurve': 0})
        if attr == 2:                                   # rotation: quaternion (-x,-y,z,w), normalize
            vc = v.astype(np.float64).copy(); vc[:, 0] *= -1; vc[:, 1] *= -1
            s = _samp(times, t, vc); s /= (np.linalg.norm(s, axis=1, keepdims=True) + 1e-12)
        elif attr == 1:                                 # position: (x,y,-z)
            vc = v.astype(np.float64).copy(); vc[:, 2] *= -1
            s = _samp(times, t, vc)
        else:                                           # attr==3 scale: (x,y,z), magnitudes handedness-invariant
            vc = v.astype(np.float64).copy()
            s = _samp(times, t, vc)
        cols.append(s)
    if PINGPONG and nframe > 1:   # seamless loop: append the reverse (forward then backward) -> end frame == start frame
        cols = [np.concatenate([c, c[::-1][1:]], axis=0) for c in cols]
        nframe = 2 * nframe - 1; dur = (nframe - 1) / fps
    dense = np.concatenate(cols, axis=1); cc = dense.shape[1]
    w = m.clip_wrapper()
    ct = m.donor('AnimationClip').read_typetree()
    ct['m_Name'] = name; ct['m_Legacy'] = False; ct['m_Compressed'] = False
    for k in ['m_RotationCurves', 'm_PositionCurves', 'm_ScaleCurves', 'm_EulerCurves',
              'm_CompressedRotationCurves', 'm_FloatCurves', 'm_PPtrCurves']: ct[k] = []
    ct['m_SampleRate'] = 30.0
    ct['m_ClipBindingConstant'] = {'genericBindings': gbind, 'pptrCurveMapping': []}
    mc = ct['m_MuscleClip']; d = mc['m_Clip']['data']
    d['m_StreamedClip'] = {'data': [], 'curveCount': 0}
    d['m_DenseClip'] = {'m_FrameCount': nframe, 'm_CurveCount': cc, 'm_SampleRate': 30.0,
                        'm_BeginTime': 0.0, 'm_SampleArray': [float(x) for x in dense.flatten()]}
    d['m_ConstantClip'] = {'data': []}; d['m_Binding'] = {'data': {'m_ValueArray': []}}
    mc['m_IndexArray'] = w['m_IndexArray']; mc['m_ValueArrayReferencePose'] = w['m_ValueArrayReferencePose']
    mc['m_ValueArrayDelta'] = [{'m_Start': float(dense[:, c].min()), 'm_Stop': float(dense[:, c].max())} for c in range(cc)]
    mc['m_DeltaPose'] = w['m_DeltaPose']; mc['m_StartX'] = w['m_StartX']; mc['m_StopX'] = w['m_StopX']
    mc['m_LeftFootStartX'] = w['m_LeftFootStartX']; mc['m_RightFootStartX'] = w['m_RightFootStartX']
    mc['m_StartTime'] = 0.0; mc['m_StopTime'] = dur; mc['m_LoopTime'] = True
    ct['m_MuscleClipSize'] = w['m_MuscleClipSize']
    ct['m_Bounds'] = {'m_Center': {'x': 0.0, 'y': 0.0, 'z': 0.0}, 'm_Extent': {'x': 0.0, 'y': 0.0, 'z': 0.0}}
    clip_pid = m.install(m.clone(m.donor('AnimationClip')), ct)
    print(f"DENSE clip '{name}': frames={nframe} curveCount={cc} bindings={len(gbind)} dur={dur:.2f} "
          f"muscleSize={w['m_MuscleClipSize']}")
    return clip_pid

def build_animator(m, root_go, clip_pid):
    ctt = m.donor('AnimatorController').read_typetree()
    ctt['m_Name'] = f"{NAME}_ctrl"
    ctt['m_AnimationClips'] = [P(clip_pid) for _ in ctt.get('m_AnimationClips', [P(clip_pid)])] or [P(clip_pid)]
    ctrl_pid = m.install(m.clone(m.donor('AnimatorController')), ctt)
    at = m.donor('Animator').read_typetree()
    at['m_GameObject'] = P(root_go); at['m_Avatar'] = {'m_FileID': 0, 'm_PathID': 0}; at['m_Controller'] = P(ctrl_pid)
    return m.install(m.clone(m.donor('Animator')), at)

def collect_anim(idx=None):
    ai = ANIM_INDEX if idx is None else idx
    ai = max(0, min(ai, len(g.animations) - 1))   # clamp to a valid animation
    an = g.animations[ai]; rot = {}; pos = {}; scl = {}; wts = {}
    for ch in an.channels:
        smp = an.samplers[ch.sampler]; t = acc(smp.input)[:, 0]; v = acc(smp.output)
        if ch.target.path == 'rotation': rot[ch.target.node] = (t, v)
        elif ch.target.path == 'translation': pos[ch.target.node] = (t, v)
        elif ch.target.path == 'scale': scl[ch.target.node] = (t, v)
        elif ch.target.path == 'weights':
            # glTF packs morph weights as one flat SCALAR run: nKeys * nTargets. Unity wants one curve per
            # target, so fold it back into (keys, targets) and hand out columns.
            flat = v.reshape(-1)
            ntg = len(flat) // max(1, len(t))
            wts[ch.target.node] = (t, flat.reshape(len(t), ntg) if ntg else flat.reshape(len(t), 1))
    dur = float(max(acc(s.input)[:, 0].max() for s in an.samplers))
    return rot, pos, scl, wts, dur


# ============================================================ ANIMATED / HIERARCHY PATH (skinned + rigid + hybrid)
def build_animated(m):
    """Unified hierarchy path covering skinned chars, rigid multi-object, and HYBRIDS of both.
    A glb node tree may mix skinned meshes (deform via bones) and non-skinned meshes (follow node
    transform) freely (e.g. mechanical_city = skinned water + rigid gears). Each proven structure is
    preserved exactly: skinned mesh -> SkinnedMeshRenderer on its node GO (per-MESH skin, multi-skin
    safe); non-skinned mesh -> MeshFilter/MeshRenderer child GO under its node. One DenseClip drives
    all node TRS (rotation + translation; scale pending verification). Root scale 1.0 (node matrices
    carry units). Static-flatten stays a separate path; this runs for anything with skin or animation."""
    b = Builder(m); b.build_materials(opaque=True, force_opaque=FORCE_OPAQUE)   # honor source unless Advanced opt-in
    nn = len(g.nodes)
    go_pid = {ni: m.newpid() for ni in range(nn)}
    tr_pid = {ni: m.newpid() for ni in range(nn)}
    root_go = m.newpid(); root_tr = m.newpid()
    mesh_tpl = m.mesh_donor().read_typetree()

    skin_cache = {}
    def get_skin(si):
        if si in skin_cache: return skin_cache[si]
        sk = g.skins[si]; joints = sk.joints
        ibm = acc(sk.inverseBindMatrices).astype(np.float64)
        rj = sk.skeleton if sk.skeleton is not None else joints[0]
        bonehash = [crc(g.nodes[j].name or f"node{j}") for j in joints]
        roothash = crc(g.nodes[rj].name or "root")
        skin_cache[si] = (joints, ibm, bonehash, rj, roothash)
        return skin_cache[si]

    node_smrs = {ni: [] for ni in range(nn)}       # skinned: SMR components on the node GO (proven structure)
    nbshape = 0
    bs_info = {}   # node index -> [(smr GameObject name, [channel names])]
    mesh_children = {ni: [] for ni in range(nn)}   # non-skinned: mesh-child transforms under the node (proven structure)
    nskin = nrigid = 0
    for ni, n in enumerate(g.nodes):
        if n.mesh is None: continue
        for pj, pr in enumerate(g.meshes[n.mesh].primitives):
            if (ni, pj) in _EXCL:
                continue   # mesh deleted in the app's 3D view
            if pr.mode not in (None, 4) or pr.attributes.POSITION is None or pr.indices is None:
                continue   # skip non-triangle (line/point) and non-indexed primitives
            pos = acc(pr.attributes.POSITION).astype(np.float64)
            nrm = acc(pr.attributes.NORMAL).astype(np.float64) if pr.attributes.NORMAL is not None else np.zeros_like(pos)
            tan = acc(pr.attributes.TANGENT).astype(np.float64) if pr.attributes.TANGENT is not None else np.tile([1, 0, 0, 1], (len(pos), 1)).astype(np.float64)
            uv = acc(pr.attributes.TEXCOORD_0).astype(np.float64) if pr.attributes.TEXCOORD_0 is not None else np.zeros((len(pos), 2))
            idx = acc(pr.indices).astype(np.uint32).reshape(-1)
            col = read_col(pr)
            pos[:, 2] *= -1; nrm[:, 2] *= -1; tan[:, 2] *= -1; tan[:, 3] *= -1
            uv = uv.copy(); uv[:, 1] = 1 - uv[:, 1]; idx = idx.reshape(-1, 3)[:, [0, 2, 1]].reshape(-1)
            if n.skin is not None:                                  # ---- skinned mesh (proven skinned structure) ----
                joints, ibm, bonehash, rj, roothash = get_skin(n.skin)
                J = acc(pr.attributes.JOINTS_0).astype(np.int64); Wt = acc(pr.attributes.WEIGHTS_0).astype(np.float64)
                nv = len(pos)
                bindpose = []
                for j in range(len(joints)):
                    Mu = F @ ibm[j].reshape(4, 4).T @ F
                    bindpose.append({f'e{r}{c}': float(Mu[r, c]) for r in range(4) for c in range(4)})
                skinlist = [{'weight[0]': float(Wt[k, 0]), 'weight[1]': float(Wt[k, 1]), 'weight[2]': float(Wt[k, 2]), 'weight[3]': float(Wt[k, 3]),
                             'boneIndex[0]': int(J[k, 0]), 'boneIndex[1]': int(J[k, 1]), 'boneIndex[2]': int(J[k, 2]), 'boneIndex[3]': int(J[k, 3])} for k in range(nv)]
                mpid, aabb = write_mesh(m, mesh_tpl, f"skmesh_{ni}_{pj}", pos, nrm, tan, uv, idx,
                                        skin=(skinlist, bindpose, bonehash, roothash), col=col)
                smr = m.newpid()
                st = copy.deepcopy(m.donor('SkinnedMeshRenderer').read_typetree())
                st['m_GameObject'] = P(go_pid[ni]); st['m_Mesh'] = P(mpid)
                st['m_Materials'] = [P(b.mat_pids.get(pr.material, 0))]
                st['m_Bones'] = [P(tr_pid[j]) for j in joints]; st['m_RootBone'] = P(tr_pid[rj])
                st['m_AABB'] = aabb; st['m_BlendShapeWeights'] = []; st['m_DirtyAABB'] = False
                # Recompute skinned bounds from live geometry each frame — the bindpose AABB can sit in an
                # offset mesh-space (photoscans), so a static AABB causes wrong frustum culling (parts vanish
                # when the camera moves). updateWhenOffscreen=True is the standard, bulletproof fix.
                st['m_UpdateWhenOffscreen'] = True
                m.install(m.clone(m.donor('SkinnedMeshRenderer'), smr), st)
                node_smrs[ni].append(smr); nskin += 1
            else:                                                   # ---- non-skinned mesh (proven rigid structure) ----
                if needs_two_sided(pr.material): pos, nrm, tan, uv, idx, col = two_side(pos, nrm, tan, uv, idx, col)
                bshapes = read_morph(pr, len(pos)) if BLENDSHAPE else None
                if bshapes and needs_two_sided(pr.material):
                    # two_side() duplicates every vertex; the delta indices would address the original half
                    # only. Rather than silently deform half the mesh, drop the shapes and say so.
                    print(f"   blendshape: node {ni} prim {pj} is double-sided -> morph targets skipped "
                          f"(vertex duplication invalidates the delta indices)")
                    bshapes = None
                # Blendshapes need a SkinnedMeshRenderer, but NOT a skeleton: a boneless SMR deforms fine
                # in VAM (measured against a Unity-authored reference bundle). A synthesised identity bone was
                # tried and made no difference, so it is not carried.
                mpid, _ = write_mesh(m, mesh_tpl, f"mesh_{ni}_{pj}", pos, nrm, tan, uv, idx, skin=None,
                                     col=col, shapes=bshapes)
                if bshapes:
                    nbs = len(bshapes[2])
                    # glb default weights, 0..1 -> Unity 0..100. NOTE: VAM ignores serialised blendshape
                    # weights (measured); only a clip driving them deforms anything. Written for correctness
                    # and for other consumers, not relied on.
                    src = list(g.meshes[n.mesh].weights or []) or list(n.weights or [])
                    wts = [float(w) * 100.0 for w in src]
                    wts = (wts + [0.0] * nbs)[:nbs]
                    smr = m.newpid()
                    st = copy.deepcopy(m.donor('SkinnedMeshRenderer').read_typetree())
                    cgo0 = m.newpid()
                    st['m_GameObject'] = P(cgo0); st['m_Mesh'] = P(mpid)
                    st['m_Materials'] = [P(b.mat_pids.get(pr.material, 0))]
                    st['m_Bones'] = []; st['m_RootBone'] = {'m_FileID': 0, 'm_PathID': 0}
                    st['m_BlendShapeWeights'] = wts; st['m_DirtyAABB'] = False
                    st['m_UpdateWhenOffscreen'] = True            # deformed bounds are not the bindpose bounds
                    mn3 = pos.min(0); mx3 = pos.max(0); cen3 = (mx3 + mn3) / 2; ext3 = (mx3 - mn3) / 2
                    st['m_AABB'] = {'m_Center': {'x': float(cen3[0]), 'y': float(cen3[1]), 'z': float(cen3[2])},
                                    'm_Extent': {'x': float(ext3[0]), 'y': float(ext3[1]), 'z': float(ext3[2])}}
                    m.install(m.clone(m.donor('SkinnedMeshRenderer'), smr), st)
                    ctr2 = m.newpid()
                    m.install(m.clone(m.donor('Transform'), ctr2), {
                        'm_GameObject': P(cgo0), 'm_LocalRotation': {'x': 0.0, 'y': 0.0, 'z': 0.0, 'w': 1.0},
                        'm_LocalPosition': {'x': 0.0, 'y': 0.0, 'z': 0.0}, 'm_LocalScale': {'x': 1.0, 'y': 1.0, 'z': 1.0},
                        'm_Children': [], 'm_Father': P(tr_pid[ni])})
                    m.install(m.clone(m.donor('GameObject'), cgo0), {
                        'm_Component': [{'component': P(ctr2)}, {'component': P(smr)}],
                        'm_Layer': 0, 'm_Name': f"{g.nodes[ni].name}_bs{pj}", 'm_Tag': 0, 'm_IsActive': True})
                    mesh_children[ni].append(ctr2); nbshape += 1
                    # binding path is the SMR's GameObject, not the node it hangs under
                    bs_info.setdefault(ni, []).append((f"{g.nodes[ni].name}_bs{pj}", [c['name'] for c in bshapes[2]]))
                    print(f"   blendshape: node {ni} prim {pj} -> {nbs} channel(s), "
                          f"{len(bshapes[0])} deltas, weights={wts}")
                    continue
                cgo = m.newpid(); ctr = m.newpid(); mf = m.newpid(); mr = m.newpid()
                m.install(m.clone(m.donor('Transform'), ctr), {
                    'm_GameObject': P(cgo), 'm_LocalRotation': {'x': 0.0, 'y': 0.0, 'z': 0.0, 'w': 1.0},
                    'm_LocalPosition': {'x': 0.0, 'y': 0.0, 'z': 0.0}, 'm_LocalScale': {'x': 1.0, 'y': 1.0, 'z': 1.0},
                    'm_Children': [], 'm_Father': P(tr_pid[ni])})
                m.install(m.clone(m.donor('MeshFilter'), mf), {'m_GameObject': P(cgo), 'm_Mesh': P(mpid)})
                rt = m.donor('MeshRenderer').read_typetree(); rt['m_GameObject'] = P(cgo); rt['m_Materials'] = [P(b.mat_pids.get(pr.material, 0))]
                m.install(m.clone(m.donor('MeshRenderer'), mr), rt)
                m.install(m.clone(m.donor('GameObject'), cgo), {
                    'm_Component': [{'component': P(ctr)}, {'component': P(mf)}, {'component': P(mr)}],
                    'm_Layer': 0, 'm_Name': f"{g.nodes[ni].name}_m{pj}", 'm_Tag': 0, 'm_IsActive': True})
                mesh_children[ni].append(ctr); nrigid += 1

    # node transforms + node GOs (after meshes, so non-skinned mesh-children are collected; node GO carries skinned SMRs)
    for ni, n in enumerate(g.nodes):
        Mu = F @ node_local_mat(n) @ F; t, (qx, qy, qz, qw), s = mat_to_trs(Mu)
        children = [P(tr_pid[c]) for c in (n.children or [])] + [P(c) for c in mesh_children[ni]]
        m.install(m.clone(m.donor('Transform'), tr_pid[ni]), {
            'm_GameObject': P(go_pid[ni]), 'm_LocalRotation': {'x': qx, 'y': qy, 'z': qz, 'w': qw},
            'm_LocalPosition': {'x': t[0], 'y': t[1], 'z': t[2]}, 'm_LocalScale': {'x': s[0], 'y': s[1], 'z': s[2]},
            'm_Children': children, 'm_Father': P(tr_pid[parent[ni]]) if ni in parent else P(root_tr)})
        comps = [{'component': P(tr_pid[ni])}] + [{'component': P(s)} for s in node_smrs[ni]]
        m.install(m.clone(m.donor('GameObject'), go_pid[ni]), {
            'm_Component': comps, 'm_Layer': 0, 'm_Name': g.nodes[ni].name or f"node{ni}", 'm_Tag': 0, 'm_IsActive': True})
    print(f"animated: {nskin} skinned + {nrigid} non-skinned + {nbshape} blendshape mesh prims, {nn} nodes, skins={len(g.skins or [])}")

    anim_comp = None
    if g.animations:
        rot, pos, scl, wts, dur = collect_anim()
        nodes = sorted(set(list(rot) + list(pos) + list(scl)))
        channels = []
        for nd in nodes:
            p = npath(nd)
            if nd in pos: channels.append((p, 1, pos[nd][0], pos[nd][1]))
            if nd in rot: channels.append((p, 2, rot[nd][0], rot[nd][1]))
            if nd in scl: channels.append((p, 3, scl[nd][0], scl[nd][1]))   # scale (attribute 3 — verify in VAM)
        # morph-weight curves: one Unity curve per target, bound to the SkinnedMeshRenderer that owns the shape
        nbs_curves = 0
        for nd, (t, wv) in sorted(wts.items()):
            for child_name, chan_names in bs_info.get(nd, []):
                p = f"{npath(nd)}/{child_name}" if npath(nd) else child_name
                for ci, cname in enumerate(chan_names):
                    if ci >= wv.shape[1]: break
                    channels.append((p, crc(cname), t, wv[:, ci], 'bs'))
                    nbs_curves += 1
            if nd not in bs_info and BLENDSHAPE:
                print(f"   blendshape: node {nd} has weight animation but no blendshape mesh was built "
                      f"(double-sided, excluded, or no targets) — those curves are dropped")
        if nbs_curves:
            print(f"   blendshape: {nbs_curves} weight curve(s) baked into the clip")
        if channels:
            clip_pid = build_dense_clip(m, f"{NAME}_clip", channels, dur)
            anim_comp = build_animator(m, root_go, clip_pid)
        else:
            print("   (no TRS animation channels — morph-only/unsupported anim; rendering static)")

    scene_roots = g.scenes[g.scene or 0].nodes
    # rest-pose Unity-space AABB — drives BOTH the root micro-tune transform and the optional box collider
    rmn = rmx = None
    for ni, n in enumerate(g.nodes):
        if n.mesh is None: continue
        W = world[ni]
        for pj, pr in enumerate(g.meshes[n.mesh].primitives):
            if (ni, pj) in _EXCL: continue   # excluded meshes must not drive the rest-pose bounds either
            if pr.mode not in (None, 4) or pr.attributes.POSITION is None: continue
            pw = (W @ np.c_[acc(pr.attributes.POSITION).astype(np.float64), np.ones(len(acc(pr.attributes.POSITION)))].T).T[:, :3]
            pw[:, 2] *= -1.0                                       # glTF -> Unity
            a = pw.min(0); b = pw.max(0)
            rmn = a if rmn is None else np.minimum(rmn, a); rmx = b if rmx is None else np.maximum(rmx, b)
    # animated path supports a BOX collider only (mesh colliders don't follow skinning/animation)
    root_comps = [{'component': P(root_tr)}] + ([{'component': P(anim_comp)}] if anim_comp else [])
    if _COLMAP:
        print(f"   collider: per-object map ({len(_COLMAP)} entries) is IGNORED on animated/skinned models"
              f" -> whole-model box only (colliders can't follow animation)")
    if COLLIDER != 'none' and rmn is not None:
        if COLLIDER != 'box': print(f"   collider: '{COLLIDER}' not supported on animated/skinned -> using box")
        root_comps.append({'component': P(add_box_collider(m, root_go, rmn, rmx))})
    m.install(m.clone(m.donor('GameObject'), root_go), {'m_Component': root_comps, 'm_Layer': 0, 'm_Name': NAME, 'm_Tag': 0, 'm_IsActive': True})

    # micro-tune via the ROOT transform: M(p) = POS + s*R*(p - pivot), pivot = (centerX, minY, centerZ) of the AABB
    if rmn is not None:
        size = rmx - rmn
        s_n = (TARGET_HEIGHT / size[1]) if (NORMALIZE and size[1] > 0) else 1.0
        pivot = np.array([(rmn[0] + rmx[0]) / 2.0, rmn[1], (rmn[2] + rmx[2]) / 2.0])
        th = np.deg2rad(180.0 - ORIENT_YAW); ct, st = np.cos(th), np.sin(th)   # +180 base = front-facing fix (z-negate faces model backward); -ORIENT_YAW = Unity(LH) yaw opposite three.js(RH)
        Ry = np.array([[ct, 0.0, st], [0.0, 1.0, 0.0], [-st, 0.0, ct]])   # same yaw convention as static
        Mr = np.eye(4); Mr[:3, :3] = Ry
        _, (qx, qy, qz, qw), _ = mat_to_trs(Mr)                   # quaternion consistent with stored node rotations
        Tv = np.array([POS_X, POS_Y, POS_Z]) - s_n * (Ry @ pivot)   # POS_X直传 (see static path)
        root_rot = {'x': float(qx), 'y': float(qy), 'z': float(qz), 'w': float(qw)}
        root_pos = {'x': float(Tv[0]), 'y': float(Tv[1]), 'z': float(Tv[2])}
        root_scl = {'x': float(s_n), 'y': float(s_n), 'z': float(s_n)}
    else:
        root_rot = {'x': 0.0, 'y': 0.0, 'z': 0.0, 'w': 1.0}
        root_pos = {'x': 0.0, 'y': 0.0, 'z': 0.0}; root_scl = {'x': 1.0, 'y': 1.0, 'z': 1.0}

    m.install(m.clone(m.donor('Transform'), root_tr), {
        'm_GameObject': P(root_go), 'm_LocalRotation': root_rot,
        'm_LocalPosition': root_pos, 'm_LocalScale': root_scl,
        'm_Children': [P(tr_pid[r]) for r in scene_roots], 'm_Father': {'m_FileID': 0, 'm_PathID': 0}})
    return root_go


# ============================================================ GC + CONTAINER
def collect_pptrs(node, out):
    if isinstance(node, dict):
        if 'm_FileID' in node and 'm_PathID' in node and len(node) == 2:
            if node['m_FileID'] == 0 and node['m_PathID'] != 0:
                out.add(node['m_PathID'])
            return
        for v in node.values(): collect_pptrs(v, out)
    elif isinstance(node, (list, tuple)):
        for v in node: collect_pptrs(v, out)

def reachable(m, root):
    """Ordered (BFS) list of objects reachable from a prefab root — root included.
    This IS a prefab's preload dependency set (= what Band's per-prefab preload ranges contain).
    Uses stashed trees for clones (re-reading a clone returns donor data); read_typetree for originals."""
    seen = {root}; order = [root]; frontier = [root]
    while frontier:
        pid = frontier.pop(0)
        o = m.objs.get(pid)
        if o is None: continue
        refs = set()
        tree = m.trees.get(pid)
        try: collect_pptrs(tree if tree is not None else o.read_typetree(), refs)
        except Exception: continue
        for r in sorted(refs):                 # deterministic order
            if r in m.objs and r not in seen:
                seen.add(r); order.append(r); frontier.append(r)
    return order

def gc(m, roots):
    """Keep only objects reachable from the prefab root(s) (+ AssetBundle). Removes mold residue.
    `roots` may be a single pid or a list (pack = union of all prefab roots' reachable sets)."""
    if isinstance(roots, int): roots = [roots]
    keep = {m._bytype['AssetBundle'].path_id}
    for r in roots: keep |= set(reachable(m, r))
    dead = [pid for pid in list(m.objs) if pid not in keep]
    for pid in dead: del m.objs[pid]
    print(f"GC: kept {len(keep)}, removed {len(dead)} mold-residue objects")

def finalize(m, root_go):
    if DO_GC: gc(m, root_go)
    ab = m._bytype['AssetBundle']; abt = ab.read_typetree()
    abt['m_PreloadTable'] = [P(root_go)]
    abt['m_Container'] = [[f"assets/{NAME.lower()}/{NAME.lower()}.prefab",
                           {'preloadIndex': 0, 'preloadSize': 0, 'asset': P(root_go)}]]
    abt['m_AssetBundleName'] = NAME.lower()
    ab.save_typetree(abt)
    # CAB seed = asset name + glb binary content: globally unique (different model -> different
    # bytes -> different CAB) yet reproducible (same asset -> same CAB -> clean replace), mirroring
    # Unity's own content-derived CAB scheme. NOT timestamp-based (that breaks reproducibility).
    # Seed = glb content + asset name + every build param that changes the output. So:
    #   different model / name / export setting -> different bytes -> different CAB (no collision),
    #   identical inputs -> identical CAB (reproducible, clean replace). Format = Unity's CAB-<32 hex>.
    params = f"{NAME.lower()}|h={TARGET_HEIGHT}|sm={SMOOTHNESS_MAX}|mb={METALLIC_BOOST}" + _ORIENT_SUFFIX
    content_sig = hashlib.md5((blob or b'') + params.encode('utf-8')).hexdigest()
    cab = m.rename_cab(content_sig)
    m.write(OUT)
    size = round(os.path.getsize(OUT) / 1e6, 2)
    print(f"WROTE {OUT}  {size} MB  CAB:{cab}")
    return {'cab': cab, 'size_mb': size}


def finalize_pack(m, prefabs, cab_seed, bundle_name, out_path):
    """N prefabs -> 1 bundle (e.g. R18SV_Band). Each prefab gets a contiguous preload range
    = its reachable set (Band gold-sample layout); m_Container lists all, asset switchable at
    runtime via the CUA atom's Asset-name param. GC keeps the union of all roots' reachable sets."""
    if DO_GC: gc(m, [r for r, _ in prefabs])
    ab = m._bytype['AssetBundle']; abt = ab.read_typetree()
    preload = []; container = []
    for root, pname in prefabs:
        reach = reachable(m, root)
        container.append([f"assets/prefabs/{pname.lower()}.prefab",
                          {'preloadIndex': len(preload), 'preloadSize': len(reach), 'asset': P(root)}])
        preload.extend(P(pid) for pid in reach)
    abt['m_PreloadTable'] = preload
    abt['m_Container'] = container
    abt['m_AssetBundleName'] = bundle_name.lower()
    ab.save_typetree(abt)
    cab = m.rename_cab(cab_seed)
    m.write(out_path)
    size = round(os.path.getsize(out_path) / 1e6, 2)
    print(f"WROTE PACK {out_path}  {size} MB  {len(prefabs)} prefabs  preload={len(preload)}  CAB:{cab}")
    return {'cab': cab, 'size_mb': size}


# ============================================================ CONVERT (one glb -> one bundle)
def convert(glb_path, name, out_path, *, mold_path=None, target_height=None, smoothness_max=None, metallic_boost=None):
    """Convert one glb to one CUA bundle. Sets per-glb globals, builds, finalizes. Returns a result dict.
    Raises on failure (the batch driver catches per-file so one bad glb never halts a run)."""
    global NAME, OUT, TARGET_HEIGHT, SMOOTHNESS_MAX, METALLIC_BOOST
    NAME = name; OUT = out_path
    if target_height is not None: TARGET_HEIGHT = target_height
    if smoothness_max is not None: SMOOTHNESS_MAX = smoothness_max
    if metallic_boost is not None: METALLIC_BOOST = metallic_boost
    parse_glb(glb_path)
    kind = detect_type()
    notes = detect_features()
    print(f"=== '{name}'  type={kind}  nodes={len(g.nodes)} mats={len(g.materials or [])} imgs={len(g.images or [])} ===")
    for nt in notes: print("   -", nt)
    m = Mold(mold_path or MOLD)
    root = {'static': build_static, 'animated': build_animated}[kind](m)
    info = finalize(m, root)
    return {'name': name, 'glb': os.path.basename(glb_path), 'out': os.path.basename(out_path),
            'type': kind, 'status': 'ok', 'notes': notes, **info}


def convert_pack(specs, bundle_name, out_path, *, mold_path=None, target_height=None, smoothness_max=None, metallic_boost=None):
    """Pack N glbs into ONE bundle as N switchable prefabs (R18SV_Band style).
    specs = [(glb_path, prefab_name), ...]. Each prefab built independently into one shared Mold
    (no cross-prefab asset sharing in v1). Returns a report dict; per-glb build errors are caught
    so one bad member doesn't kill the pack."""
    global NAME, TARGET_HEIGHT, SMOOTHNESS_MAX, METALLIC_BOOST
    if target_height is not None: TARGET_HEIGHT = target_height
    if smoothness_max is not None: SMOOTHNESS_MAX = smoothness_max
    if metallic_boost is not None: METALLIC_BOOST = metallic_boost
    m = Mold(mold_path or MOLD)
    prefabs = []; sigs = []; entries = []
    print(f"=== PACK '{bundle_name}': {len(specs)} prefabs ===")
    for gp, pname in specs:
        try:
            NAME = pname
            parse_glb(gp)
            kind = detect_type(); notes = detect_features()
            print(f"  + {pname}  [{kind}] nodes={len(g.nodes)} mats={len(g.materials or [])}")
            for nt in notes: print("      -", nt)
            root = {'static': build_static, 'animated': build_animated}[kind](m)
            prefabs.append((root, pname))
            sigs.append(hashlib.md5(blob or b'').hexdigest())
            entries.append({'name': pname, 'glb': os.path.basename(gp), 'type': kind, 'status': 'ok', 'notes': notes})
        except Exception as e:
            print(f"      !! SKIPPED {pname}: {type(e).__name__}: {e}")
            entries.append({'name': pname, 'glb': os.path.basename(gp), 'status': 'error', 'error': f"{type(e).__name__}: {e}", 'notes': []})
    if not prefabs:
        raise RuntimeError("pack produced no prefabs (all members failed)")
    params = f"{bundle_name.lower()}|h={TARGET_HEIGHT}|sm={SMOOTHNESS_MAX}|mb={METALLIC_BOOST}" + _ORIENT_SUFFIX
    cab_seed = params + '|' + '|'.join(sigs)
    info = finalize_pack(m, prefabs, cab_seed, bundle_name, out_path)
    return {'bundle': bundle_name, 'out': os.path.basename(out_path), 'status': 'ok',
            'prefab_count': len(prefabs), 'prefabs': entries, **info}


def convert_anim_pack(glb_path, bundle_name, out_path, *, mold_path=None, target_height=None, smoothness_max=None, metallic_boost=None):
    """One glb with N animations -> ONE bundle, N switchable prefabs (one clip each) — the Dancers
    use-case (switch dances via the CUA atom's Asset-name param/trigger). Same mesh+skeleton is rebuilt
    per clip (duplicated in v1; no cross-prefab mesh sharing yet)."""
    global NAME, ANIM_INDEX, TARGET_HEIGHT, SMOOTHNESS_MAX, METALLIC_BOOST
    if target_height is not None: TARGET_HEIGHT = target_height
    if smoothness_max is not None: SMOOTHNESS_MAX = smoothness_max
    if metallic_boost is not None: METALLIC_BOOST = metallic_boost
    parse_glb(glb_path)
    anims = g.animations or []
    if len(anims) < 2:
        raise RuntimeError(f"model has {len(anims)} animation(s); --anims needs >=2 (use single mode)")
    names = [a.name or f'anim{i}' for i, a in enumerate(anims)]
    m = Mold(mold_path or MOLD)
    prefabs = []; entries = []
    print(f"=== ANIM-PACK '{bundle_name}': {len(anims)} clips {names} ===")
    for i in range(len(anims)):
        ANIM_INDEX = i
        pname = f"{_safe_name(bundle_name)}_{i:02d}_{_safe_name(names[i])}"
        NAME = pname
        print(f"  + clip {i}: {names[i]!r} -> {pname}")
        prefabs.append((build_animated(m), pname))
        entries.append({'name': pname, 'clip': names[i], 'index': i, 'status': 'ok'})
    # _ORIENT_SUFFIX included (was missing): yaw/pingpong/exclusion edits must change the CAB, or a
    # re-convert with different settings would collide (same CAB, different content).
    params = f"{bundle_name.lower()}|h={TARGET_HEIGHT}|sm={SMOOTHNESS_MAX}|mb={METALLIC_BOOST}|anims" + _ORIENT_SUFFIX
    cab_seed = params + '|' + hashlib.md5(blob or b'').hexdigest()
    info = finalize_pack(m, prefabs, cab_seed, bundle_name, out_path)
    return {'bundle': bundle_name, 'out': os.path.basename(out_path), 'status': 'ok',
            'prefab_count': len(prefabs), 'clips': names, 'prefabs': entries, **info}


# ============================================================ MAIN (single file OR batch a folder)
def _safe_name(p):
    base = os.path.splitext(os.path.basename(p))[0]
    return ''.join(c if (c.isalnum() or c in ' _-') else '_' for c in base).strip() or 'asset'

def main():
    import json, traceback, glob as _glob
    args = sys.argv[1:]
    if not args:
        sys.stderr.write(
            "usage:\n"
            "  python glb2cua_mold.py <glb> [name] [out.assetbundle]   # single\n"
            "  python glb2cua_mold.py <folder> [outdir]                # batch all *.glb\n"
            "  python glb2cua_mold.py --pack  <out.assetbundle> <glb|folder> ...\n"
            "  python glb2cua_mold.py --anims <out.assetbundle> <glb>\n")
        sys.exit(2)

    if args[0] == '--pack':
        # PACK: many glbs / folders -> ONE bundle with N switchable prefabs
        #   python glb2cua_mold.py --pack <out.assetbundle> <glb|folder> [<glb|folder> ...]
        out = args[1]; rest = args[2:]
        glbs = []
        for r in rest:
            glbs += sorted(_glob.glob(os.path.join(r, "*.glb"))) if os.path.isdir(r) else [r]
        specs = [(gp, _safe_name(gp)) for gp in glbs]
        bundle = _safe_name(out)
        res = convert_pack(specs, bundle, out)
        ok = [p for p in res['prefabs'] if p['status'] == 'ok']
        print(f"\nPACK DONE: {len(ok)}/{len(res['prefabs'])} prefabs in {res['out']} ({res['size_mb']} MB)")
        print("asset names (for the CUA atom / trigger switching):")
        for p in ok: print(f"   {p['name']}  [{p['type']}]")
        return

    if args[0] == '--anims':
        # ANIM-PACK: one multi-animation glb -> ONE bundle, one switchable prefab per clip
        #   python glb2cua_mold.py --anims <out.assetbundle> <glb>
        out = args[1]; glb = args[2]
        res = convert_anim_pack(glb, _safe_name(out), out)
        print(f"\nANIM-PACK DONE: {res['prefab_count']} clips in {res['out']} ({res['size_mb']} MB)")
        print("asset names (switch clip via the CUA atom Asset-name / trigger):")
        for p in res['prefabs']: print(f"   {p['name']}  (clip {p['index']}: {p['clip']})")
        return

    path = args[0]
    if os.path.isdir(path):
        # BATCH: every *.glb in the folder -> <outdir>/<name>.assetbundle + conversion_report.json
        outdir = args[1] if len(args) > 1 else "."
        glbs = sorted(_glob.glob(os.path.join(path, "*.glb")))
        os.makedirs(outdir, exist_ok=True)
        rep = os.path.join(outdir, "conversion_report.json")
        print(f"=== BATCH: {len(glbs)} glb in {path} -> {outdir} ===\n")
        results = []
        for i, gp in enumerate(glbs, 1):
            nm = _safe_name(gp)
            out = os.path.join(outdir, f"{nm}.assetbundle")
            print(f"[{i}/{len(glbs)}] {os.path.basename(gp)}")
            try:
                results.append(convert(gp, nm, out))
            except Exception as e:
                tb = traceback.format_exc().strip().splitlines()[-1]
                print(f"   !! ERROR: {tb}")
                results.append({'name': nm, 'glb': os.path.basename(gp), 'status': 'error',
                                'error': f"{type(e).__name__}: {e}", 'notes': []})
            with open(rep, 'w', encoding='utf-8') as f:   # incremental: survive a mid-run process death
                json.dump(results, f, ensure_ascii=False, indent=2)
            print()
        ok = [r for r in results if r['status'] == 'ok']
        err = [r for r in results if r['status'] == 'error']
        flagged = [r for r in ok if r.get('notes')]
        print("=" * 60)
        print(f"BATCH DONE: {len(ok)} ok, {len(err)} error, {len(flagged)} ok-with-notes")
        if err:
            print("\nERRORS:")
            for r in err: print(f"   {r['glb']}: {r['error']}")
        if flagged:
            print("\nOK BUT FLAGGED (fidelity/data notes):")
            for r in flagged:
                print(f"   {r['glb']} [{r['type']}]")
                for nt in r['notes']: print(f"      - {nt}")
        print(f"\nreport: {rep}")
    else:
        # SINGLE: <glb> [name] [out.assetbundle]
        nm = args[1] if len(args) > 1 else _safe_name(path)
        out = args[2] if len(args) > 2 else rf"{nm}.assetbundle"
        convert(path, nm, out)

if __name__ == '__main__':
    main()
