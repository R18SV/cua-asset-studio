# -*- coding: utf-8 -*-
"""
verify_mold.py -- MOLD_SPEC.md Sec 5 acceptance harness for the glb->CUA master mold.

Usage:  python verify_mold.py [path-to-mold.assetbundle]
        (default: f:/tmp/mold.assetbundle)

Closes the double-verification loop: loads the bundle with UnityPy (the same
reader VAM-side issues surface through) and checks every Sec 5 item that can be
checked offline. The one item it CANNOT check is auto-play of a simple
AnimatorController in VAM -- that needs a live VAM load; this script flags it.
"""
import sys, zlib
import UnityPy

PATH = sys.argv[1] if len(sys.argv) > 1 else r"f:/tmp/mold.assetbundle"

# Sec 1 required donor object types (13 listed + MeshCollider from Sec 2 = 14 to confirm)
REQUIRED_TYPES = [
    "AssetBundle", "Shader", "Texture2D", "Material",
    "Mesh", "GameObject", "Transform", "MeshFilter", "MeshRenderer",
    "MeshCollider",            # Sec 2 collider donor
    "SkinnedMeshRenderer", "Animator", "AnimatorController", "AnimationClip",
]

PASS, FAIL, WARN = "[PASS]", "[FAIL]", "[WARN]"
results = []
def record(ok, msg):
    tag = PASS if ok is True else (WARN if ok is None else FAIL)
    results.append((ok, msg))
    print(f"  {tag} {msg}")

print(f"\n=== Loading {PATH} ===")
try:
    env = UnityPy.load(PATH)
except Exception as e:
    print(f"{FAIL} could not load bundle: {e}")
    sys.exit(2)

# ---- gather objects ----
objs = list(env.objects)
print(f"  loaded {len(objs)} objects")

by_type = {}
for o in objs:
    by_type.setdefault(o.type.name, []).append(o)

print("\n--- object type census ---")
for t in sorted(by_type):
    print(f"    {t:24s} x{len(by_type[t])}")

# ---- Sec 5: all required types present ----
print("\n--- Sec 5.1  required donor types present ---")
for t in REQUIRED_TYPES:
    record(t in by_type, f"{t} present" + ("" if t in by_type else "  <-- MISSING"))

# ---- Sec 5: engine version + typetree embedded ----
print("\n--- Sec 5.2  engine version + embedded TypeTree ---")
versions = set()
for o in objs:
    af = getattr(o, "assets_file", None)
    if af is not None and getattr(af, "unity_version", None):
        versions.add(af.unity_version)
record("2018.1.9f2" in versions, f"engine version(s) = {sorted(versions) or 'UNKNOWN'} (want 2018.1.9f2)")

# typetree embedded: serialized_type.nodes non-empty
tt_embedded = 0
tt_total = 0
for o in objs:
    st = getattr(o, "serialized_type", None)
    if st is not None:
        tt_total += 1
        nodes = getattr(st, "nodes", None) or getattr(st, "node", None)
        if nodes:
            tt_embedded += 1
record(tt_total > 0 and tt_embedded == tt_total,
       f"TypeTree embedded on {tt_embedded}/{tt_total} typed objects "
       f"(DisableWriteTypeTree must be OFF)")

# ---- Sec 5: Standard shader exists ----
print("\n--- Sec 5.3  shaders ---")
shader_names = []
for o in by_type.get("Shader", []):
    try:
        d = o.read()
        nm = getattr(d, "m_ParsedForm", None)
        name = getattr(nm, "m_Name", None) if nm else getattr(d, "m_Name", None)
        shader_names.append(name or "<unnamed>")
    except Exception as e:
        shader_names.append(f"<unreadable: {e}>")
print(f"    shader names: {shader_names}")
has_standard = any(s == "Standard" for s in shader_names)
has_spec = any("Specular" in (s or "") for s in shader_names)
record(has_standard, "Standard (metallic) shader present")
record(has_spec if has_spec else None,
       "Standard (Specular setup) shader present"
       + ("" if has_spec else "  (needed for specGloss donor; confirm GC didn't strip it)"))
# Roughness setup should NOT be needed; just note if present
has_rough = any("Roughness" in (s or "") for s in shader_names)
if has_rough:
    record(None, "Roughness setup shader present (spec says not needed -- harmless, GC can strip)")

# ---- Sec 5: texture lightmap formats ----
print("\n--- Sec 5.4  Texture2D m_LightmapFormat (0=color/sRGB, 3=normal/DXT5nm) ---")
fmt_seen = {}
for o in by_type.get("Texture2D", []):
    try:
        d = o.read()
        nm = getattr(d, "m_Name", "<unnamed>")
        lf = getattr(d, "m_LightmapFormat", None)
        tf = getattr(d, "m_TextureFormat", None)
        fmt_seen.setdefault(lf, []).append((nm, tf))
        print(f"    {nm:28s} m_LightmapFormat={lf}  m_TextureFormat={tf}")
    except Exception as e:
        print(f"    <unreadable texture: {e}>")
record(0 in fmt_seen, "at least one color texture with m_LightmapFormat=0")
record(3 in fmt_seen, "at least one normal texture with m_LightmapFormat=3 (Import Type = Normal map)")

# ---- Sec 5: AnimationClip fields ----
print("\n--- Sec 5.5  AnimationClip (generic, runtime-playable shape) ---")
for o in by_type.get("AnimationClip", []):
    try:
        tt = o.read_typetree()
        nm = tt.get("m_Name", "<unnamed>")
        legacy = tt.get("m_Legacy", None)
        mc = tt.get("m_MuscleClip", None)
        mcs = tt.get("m_MuscleClipSize", None)
        print(f"    clip '{nm}': m_Legacy={legacy}  has m_MuscleClip={mc is not None}  m_MuscleClipSize={mcs}")
        record(legacy is False or legacy == 0, f"  '{nm}' m_Legacy is false (VAM uses Mecanim, not legacy)")
        record(mc is not None, f"  '{nm}' has m_MuscleClip wrapper")
        record(bool(mcs), f"  '{nm}' m_MuscleClipSize != 0  (zero => VAM silently skips playback)")
    except Exception as e:
        record(False, f"  AnimationClip unreadable: {e}")

# ---- Sec 5: AnimatorController shape ----
print("\n--- Sec 5.6  AnimatorController ---")
for o in by_type.get("AnimatorController", []):
    try:
        tt = o.read_typetree()
        nm = tt.get("m_Name", "<unnamed>")
        layers = tt.get("m_AnimatorLayers", []) or []
        clips = tt.get("m_AnimationClips", []) or []
        print(f"    controller '{nm}': layers={len(layers)} clip-refs={len(clips)}")
    except Exception as e:
        print(f"    AnimatorController unreadable: {e}")
record(None, "AnimatorController auto-play in VAM -- CANNOT verify offline; "
             "load a CUA using this controller in VAM and confirm it auto-plays (Sec 5 open item)")

# ---- Material -> shader wiring sanity ----
print("\n--- materials -> shader ---")
for o in by_type.get("Material", []):
    try:
        d = o.read()
        nm = getattr(d, "m_Name", "<unnamed>")
        sh = getattr(d, "m_Shader", None)
        print(f"    material '{nm}' -> shader PPtr {getattr(sh, 'path_id', sh)}")
    except Exception as e:
        print(f"    material unreadable: {e}")

# ---- summary ----
fails = [m for ok, m in results if ok is False]
warns = [m for ok, m in results if ok is None]
print("\n=== SUMMARY ===")
print(f"  {len(results)} checks: "
      f"{sum(1 for ok,_ in results if ok is True)} pass, "
      f"{len(fails)} fail, {len(warns)} warn/manual")
if fails:
    print("\n  FAILURES:")
    for m in fails:
        print(f"    {FAIL} {m}")
if warns:
    print("\n  MANUAL / WARN:")
    for m in warns:
        print(f"    {WARN} {m}")
sys.exit(1 if fails else 0)
