Textured cube prototype
=======================

TexturedCube.blend is a one-metre cube with a packed 64x64 checker base-color
image, UV0, and a Principled BSDF material. TexturedCube.glb is the GLB emitted
by Blender. TexturedCube.assetbundle was generated with the bundled glb2cua
engine and Mold.

Offline verification confirmed:
- Unity AssetBundle signature is readable.
- Unity version is 2018.1.9f2.
- One mesh, MeshFilter, MeshRenderer, and Standard material are present.
- The material references the embedded base-color and metallic-gloss textures.

The bundle was loaded through a CustomUnityAsset atom in VaM 1.22.0.13. The
embedded textured-cube prefab rendered with its checker base-color texture.
This runtime smoke test does not validate every material channel, transparency
mode, collider, or other VaM version.
