Virt-A-Mate CUA Exporter
========================

Simple export: select one mesh object and click one button. The add-on writes
<object name>.assetbundle to your Windows Desktop. If that filename already
exists, it adds a number instead of overwriting it.

Install
-------

1. In Blender, open Edit > Preferences > Add-ons > Install from Disk.
2. Select vam_cua_exporter.zip, then enable the add-on. Install the ZIP rather
   than the standalone .py file; the ZIP contains the converter and Mold.

Export
------

1. Select the mesh object to export and switch to Object Mode.
2. In the 3D View, open the N-panel > VaM Tools.
3. Click "Export .assetbundle to Desktop".

The add-on exports the active mesh with its current transforms and evaluated
modifiers. It does not merge objects, normalize scale, or create colliders.
The first export installs the converter's Python dependencies into Blender's
user configuration folder; an internet connection is required for this step.
No separate Python or Unity installation is required. Later exports reuse the
installed dependencies. Conversion runs in the background so Blender remains
responsive. Press Esc to cancel. A detailed preflight report is saved in a
Blender Text datablock, and a conversion log is saved beside the output bundle.

The export is published to the Desktop only after the backend completes and
offline bundle validation passes. If conversion or validation fails, inspect
the .log file beside the expected output.

Bundled backend and compatibility
---------------------------------

The add-on vendors
[glb2cua](https://github.com/R18SV/glb2cua) at revision
c55f379a15f519ea80548194347942b0e4d59a2b, including its Mold.assetbundle and
MIT license. The Mold is checked before conversion with the upstream verifier.
It reports Unity 2018.1.9f2, contains embedded TypeTrees, and includes the
Unity Standard metallic and Standard Specular shaders. The exact Unity version
is also checked in each generated bundle.

The backend creates a genuine Unity AssetBundle without launching Unity. Its
offline validator opens the result with UnityPy and checks the AssetBundle
signature, Unity version, Standard shader, mesh components, material
assignments, and texture references. This is stronger than checking that GLB
export succeeded, but it does not prove that VaM can load or render the bundle.
The textured-cube prototype was loaded through a CustomUnityAsset atom in
VaM 1.22.0.13; its embedded textured-cube prefab rendered in the scene. This
smoke test does not verify every material channel, transparency mode, collider,
or other VaM version.

Materials and limits
--------------------

Principled BSDF materials with glTF-compatible connections are exported with
embedded textures. The converter maps base color, normal, metallic/roughness,
emission, and opaque/mask/blend alpha modes to Unity Standard. glTF's green
roughness and blue metallic channels are packed into Unity's metallic-gloss
map convention. Unsupported or incomplete material graphs block export;
partially supported connections are detailed in the preflight report.

Procedural materials are not automatically baked. AO is not baked or exported
as an independent map. Arbitrary shader graphs, extra UV channels, and
advanced glass are not guaranteed to match Blender.

Troubleshooting
---------------

- First export fails while installing dependencies — check internet access and
  inspect the .log file; Blender's bundled Python installs the packages.
- Export is disabled — select a mesh object in Object Mode.
- Preflight stops the export — open the "CUA Export Report" Text datablock and
  address the listed missing textures, UVs, or unsupported material graphs.
- Conversion failed — inspect the .log file beside the expected Desktop output.
- Offline validation passed but VaM rejects it — offline checks do not replace
  an actual load test; verify compatibility in the target VaM installation.
