Virt-A-Mate CUA Exporter
========================

Simple export: select one mesh object and click one button. The add-on writes
<object name>.assetbundle to your Windows Desktop. If that filename already
exists, it adds a number instead of overwriting it.

Install
-------

1. In Blender, open Edit > Preferences > Add-ons > Install from Disk.
2. Select vam_cua_exporter.zip (or the Python file), then enable the add-on.
3. In the add-on preferences, set either the glb2cua_mold.py script and Python
   executable, or a frozen glb2cua executable. Set the compatible Unity Mold
   path if the engine does not find it automatically. This setup is needed once.

Export
------

1. Select the mesh object to export and switch to Object Mode.
2. In the 3D View, open the N-panel > VaM Tools.
3. Click "Export .assetbundle to Desktop".

The add-on exports the active mesh with its current transforms and evaluated
modifiers. It does not merge objects, normalize scale, or create colliders.
Conversion runs in the background so Blender remains responsive. Press Esc to
cancel. A detailed preflight report is saved in a Blender Text datablock, and a
conversion log is saved beside the output bundle.

Materials and limits
--------------------

The add-on exports a GLB with embedded images and delegates Unity material and
AssetBundle creation to glb2cua. The converter's Unity Mold determines the
Unity and shader compatibility. Principled BSDF materials with supported glTF
connections are preferred. Unsupported or incomplete materials block export;
partially supported connections are identified in the report. Procedural
materials are not automatically baked. Blender's glTF metallic-roughness
export uses the glTF channel convention; the backend maps it to Unity Standard.
AO is not baked or exported as an independent map. The add-on does not promise
support for arbitrary shader graphs, separate UV channels, or advanced glass.

The add-on verifies that the generated file is non-empty and has a recognized
Unity AssetBundle signature. This is not proof that the bundle loads or renders
correctly in VaM. Use a glb2cua Mold verified for the target VaM 1.x Unity
version (Unity 2018.1.9f2), then test the resulting bundle in the target VaM
installation. No actual VaM runtime test is performed by the add-on.

Troubleshooting
---------------

- "Set either the glb2cua script..." — configure the engine in Add-on
  Preferences, then retry.
- Export is disabled — select a mesh object in Object Mode.
- Preflight stops the export — open the "CUA Export Report" Text datablock and
  address the listed missing textures, UVs, or unsupported material graphs.
- Conversion failed — inspect the .log file beside the expected Desktop output.
- The bundle signature passed but VaM rejects it — verify the Unity Mold and
  test compatibility with the actual VaM version. A signature check is not a
  runtime validation.
