import os
import sys

import UnityPy


EXPECTED_UNITY_VERSION = "2018.1.9f2"


def _path_id(pointer):
    if not isinstance(pointer, dict):
        return 0
    return int(pointer.get("m_PathID", pointer.get("m_PathId", 0)) or 0)


def _shader_name(obj):
    data = obj.read()
    parsed = getattr(data, "m_ParsedForm", None)
    return (
        getattr(parsed, "m_Name", None)
        if parsed is not None
        else getattr(data, "m_Name", None)
    )


def _fail(message):
    raise RuntimeError(message)


def verify(path, expect_textures):
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        _fail("AssetBundle output is missing or empty.")
    with open(path, "rb") as stream:
        if not stream.read(16).startswith((b"UnityFS", b"UnityRaw", b"UnityWeb")):
            _fail("Output does not have a recognized Unity AssetBundle signature.")

    env = UnityPy.load(path)
    objects = list(env.objects)
    if not objects:
        _fail("UnityPy could not read any objects from the AssetBundle.")

    versions = {
        obj.assets_file.unity_version
        for obj in objects
        if getattr(obj, "assets_file", None)
        and getattr(obj.assets_file, "unity_version", None)
    }
    if versions != {EXPECTED_UNITY_VERSION}:
        _fail(
            "AssetBundle Unity version mismatch: %s (expected %s)."
            % (sorted(versions) or ["unknown"], EXPECTED_UNITY_VERSION)
        )

    by_type = {}
    by_path_id = {}
    for obj in objects:
        by_type.setdefault(obj.type.name, []).append(obj)
        by_path_id[obj.path_id] = obj

    for type_name in (
        "AssetBundle",
        "GameObject",
        "Transform",
        "Mesh",
        "MeshFilter",
        "MeshRenderer",
        "Material",
        "Shader",
    ):
        if not by_type.get(type_name):
            _fail("AssetBundle is missing required Unity object type: " + type_name)

    mesh_ids = {obj.path_id for obj in by_type["Mesh"]}
    material_ids = {obj.path_id for obj in by_type["Material"]}
    texture_ids = {obj.path_id for obj in by_type.get("Texture2D", [])}
    shader_names = {
        obj.path_id: _shader_name(obj)
        for obj in by_type["Shader"]
    }
    if "Standard" not in shader_names.values():
        _fail("AssetBundle Mold's Unity Standard shader is missing.")

    for obj in by_type["Mesh"]:
        mesh = obj.read_typetree()
        vertex_count = mesh.get("m_VertexData", {}).get("m_VertexCount", 0)
        if not vertex_count:
            _fail("AssetBundle contains an empty mesh: " + str(mesh.get("m_Name")))

    referenced_texture_ids = set()
    for obj in by_type["Material"]:
        material = obj.read_typetree()
        shader_id = _path_id(material.get("m_Shader"))
        if shader_names.get(shader_id) != "Standard":
            _fail(
                "Material %r does not reference the Unity Standard shader."
                % material.get("m_Name")
            )
        properties = material.get("m_SavedProperties", {})
        for _name, texture_env in properties.get("m_TexEnvs", []):
            texture_id = _path_id(texture_env.get("m_Texture"))
            if texture_id:
                if texture_id not in texture_ids:
                    _fail("Material references a missing Texture2D object.")
                referenced_texture_ids.add(texture_id)

    rendered_meshes = 0
    for obj in by_type["MeshFilter"]:
        mesh_id = _path_id(obj.read_typetree().get("m_Mesh"))
        if mesh_id not in mesh_ids:
            _fail("MeshFilter references a missing mesh.")
    for obj in by_type["MeshRenderer"]:
        renderer = obj.read_typetree()
        material_refs = renderer.get("m_Materials", [])
        if not material_refs:
            _fail("MeshRenderer has no material assignment.")
        if any(_path_id(ref) not in material_ids for ref in material_refs):
            _fail("MeshRenderer references a missing material.")
        rendered_meshes += 1
    if not rendered_meshes:
        _fail("AssetBundle has no rendered mesh.")

    if expect_textures and not referenced_texture_ids:
        _fail("Textured GLB produced no texture referenced by a material.")
    for obj in by_type.get("Texture2D", []):
        texture = obj.read_typetree()
        if texture.get("m_Width", 0) <= 0 or texture.get("m_Height", 0) <= 0:
            _fail("AssetBundle contains an invalid texture: " + str(texture.get("m_Name")))

    print(
        "OFFLINE_CUA_VALIDATION_PASSED Unity=%s meshes=%d materials=%d textures=%d"
        % (
            EXPECTED_UNITY_VERSION,
            rendered_meshes,
            len(by_type["Material"]),
            len(texture_ids),
        ),
        flush=True,
    )
    print("VaM runtime loading is not verified by this offline check.", flush=True)


def main():
    if len(sys.argv) != 3:
        raise SystemExit("Usage: verify_assetbundle.py <bundle.assetbundle> <expects-textures:0|1>")
    verify(sys.argv[1], sys.argv[2] == "1")


if __name__ == "__main__":
    main()
