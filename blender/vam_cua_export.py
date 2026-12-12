bl_info = {
    "name": "Virt-A-Mate CUA Exporter",
    "author": "Shadow Venom",
    "version": (1, 0, 0),
    "blender": (3, 6, 0),
    "location": "View3D > Sidebar > VaM Tools",
    "description": "Export static Blender geometry directly to a VaM CUA using glb2cua",
    "category": "Import-Export",
}

import json
import os
import shutil
import subprocess
import tempfile

import bpy
from bpy.props import StringProperty
from bpy.types import AddonPreferences, Operator, Panel


_MESH_TYPES = {"MESH"}
_SUPPORTED_UPSTREAM_NODES = {
    "BSDF_PRINCIPLED",
    "COMBINE_COLOR",
    "COMBINE_RGB",
    "MAPPING",
    "NORMAL_MAP",
    "OUTPUT_MATERIAL",
    "RGB",
    "REROUTE",
    "SEPARATE_COLOR",
    "SEPARATE_RGB",
    "TEX_COORD",
    "TEX_IMAGE",
    "UVMAP",
    "VALUE",
}
_BUNDLE_SIGNATURES = (b"UnityFS", b"UnityRaw", b"UnityWeb")


def _prefs(context):
    addon = context.preferences.addons.get(__name__)
    return addon.preferences if addon else None


def _get_export_objects(context):
    obj = context.active_object
    warnings = []
    if obj is None:
        warnings.append("Select a mesh object.")
        return [], warnings
    if obj.type not in _MESH_TYPES:
        warnings.append("The active object is not a mesh: %s (%s)" % (obj.name, obj.type))
        return [], warnings
    if context.view_layer.objects.get(obj.name) is None:
        warnings.append("The active object is outside the current view layer.")
        return [], warnings
    return [obj], warnings


def _linked_nodes(node, seen=None):
    if seen is None:
        seen = {}
    pointer = node.as_pointer()
    if pointer in seen:
        return seen
    seen[pointer] = node
    for socket in node.inputs:
        for link in socket.links:
            _linked_nodes(link.from_node, seen)
    return seen


def _image_available(image):
    if image.packed_file or len(image.packed_files) > 0:
        return True
    if image.source in {"GENERATED", "VIEWER"}:
        return True
    if not image.filepath:
        return False
    return os.path.isfile(bpy.path.abspath(image.filepath, library=image.library))


def _linked_image_ids(socket):
    images = set()
    if socket is None:
        return images
    for link in socket.links:
        for node in _linked_nodes(link.from_node).values():
            image = getattr(node, "image", None) if node.type == "TEX_IMAGE" else None
            if image:
                images.add(image.as_pointer())
    return images


def _material_detail(material, has_uv0):
    if material is None:
        return "RED", ["Empty material slot"]
    if not material.use_nodes or material.node_tree is None:
        return "RED", ["Material has no node-based Principled BSDF"]

    tree = material.node_tree
    outputs = [
        node for node in tree.nodes
        if node.type == "OUTPUT_MATERIAL" and getattr(node, "is_active_output", True)
    ]
    surface = next(
        (socket for node in outputs for socket in node.inputs if socket.name == "Surface"),
        None,
    )
    if surface is None or not surface.is_linked:
        return "RED", ["Material output Surface is not connected"]

    roots = [link.from_node for link in surface.links]
    reachable = {}
    for root in roots:
        reachable.update(_linked_nodes(root))
    notes = []
    reachable_nodes = list(reachable.values())
    principled = [node for node in reachable_nodes if node.type == "BSDF_PRINCIPLED"]
    if not principled:
        return "RED", ["Output is not driven by a Principled BSDF"]
    image_nodes = [node for node in reachable_nodes if node.type == "TEX_IMAGE"]
    images = [getattr(node, "image", None) for node in image_nodes]
    if any(image is None or not _image_available(image) for image in images):
        notes.append("A connected image texture is missing or unavailable")
        level = "RED"
    else:
        level = "GREEN"
    if images and not has_uv0:
        notes.append("Image textures are connected but the mesh has no UV0")
        level = "RED"
    distinct_images = {image.as_pointer() for image in images if image is not None}
    if len(distinct_images) > 1 and level != "RED":
        notes.append(
            "Multiple image nodes can trigger Blender glTF sampler warnings; verify their UV mapping in the GLB"
        )
        level = "YELLOW"
    unsupported_sources = sorted({
        image.source for image in images
        if image is not None and image.source not in {"FILE", "GENERATED", "VIEWER"}
    })
    if unsupported_sources and level != "RED":
        notes.append("Image source types may not be supported by glTF: %s" %
                     ", ".join(unsupported_sources))
        level = "YELLOW"

    unsupported_nodes = sorted(
        {node.type for node in reachable_nodes if node.type not in _SUPPORTED_UPSTREAM_NODES}
    )
    if unsupported_nodes and level != "RED":
        notes.append("Non-standard shader nodes require baking or simplification: %s" %
                     ", ".join(unsupported_nodes))
        level = "YELLOW"
    if any(node.type == "MAPPING" for node in reachable_nodes) and level != "RED":
        notes.append("Texture mapping scale or offset may not be retained by the conversion backend")
        level = "YELLOW"

    for node in principled:
        transmission = node.inputs.get("Transmission")
        if transmission is not None and (
            transmission.is_linked or transmission.default_value > 0.0
        ):
            notes.append("Principled transmission is not represented by the Unity Standard shader")
            level = "YELLOW" if level != "RED" else level
        for socket_name in ("Coat Weight", "Clearcoat", "Sheen Weight", "Sheen"):
            socket = node.inputs.get(socket_name)
            if socket is not None and (socket.is_linked or socket.default_value > 0.0):
                notes.append("%s is not represented by the Unity Standard shader" % socket_name)
                level = "YELLOW" if level != "RED" else level
        specular = node.inputs.get("Specular IOR Level")
        if specular is None:
            specular = node.inputs.get("Specular")
        if specular is not None and (
            specular.is_linked or abs(specular.default_value - 0.5) > 1e-6
        ):
            notes.append("Principled specular is approximated by Unity Standard")
            level = "YELLOW" if level != "RED" else level
        metallic = node.inputs.get("Metallic")
        roughness = node.inputs.get("Roughness")
        if metallic is not None and roughness is not None:
            metallic_images = _linked_image_ids(metallic)
            roughness_images = _linked_image_ids(roughness)
            if metallic_images and roughness_images and metallic_images != roughness_images:
                notes.append("Separate metallic and roughness images may require glTF channel packing")
                level = "YELLOW" if level != "RED" else level
        emission_strength = node.inputs.get("Emission Strength")
        if emission_strength is not None and emission_strength.is_linked:
            notes.append("Animated or node-driven emission strength is not passed through")
            level = "YELLOW" if level != "RED" else level
        normal = node.inputs.get("Normal")
        if normal is not None and normal.is_linked:
            normal_map_nodes = [link.from_node for link in normal.links
                                if link.from_node.type == "NORMAL_MAP"]
            if not normal_map_nodes:
                notes.append("Normal input is not driven by a glTF-compatible Normal Map node")
                level = "YELLOW" if level != "RED" else level
            for normal_map in normal_map_nodes:
                strength = normal_map.inputs.get("Strength")
                if strength is not None and strength.is_linked:
                    notes.append("Node-driven normal strength is not passed through")
                    level = "YELLOW" if level != "RED" else level
                elif strength is not None and abs(strength.default_value - 1.0) > 1e-6:
                    notes.append("Non-default normal strength is passed to the conversion backend")

    ao_links = [
        link for node in tree.nodes
        for socket in node.inputs
        if socket.name.lower() in {"occlusion", "ambient occlusion"}
        for link in socket.links
    ]
    if ao_links:
        notes.append(
            "The conversion backend has no independent AO channel; AO is not baked by this add-on"
        )
        level = "YELLOW" if level != "RED" else level
    if not notes:
        notes.append("Principled BSDF with supported connections")
    return level, notes


def _material_overrides(objects):
    overrides = {}
    for obj in objects:
        for slot in obj.material_slots:
            material = slot.material
            if not material or not material.node_tree:
                continue
            outputs = [node for node in material.node_tree.nodes
                       if node.type == "OUTPUT_MATERIAL" and getattr(node, "is_active_output", True)]
            surface = next((socket for node in outputs for socket in node.inputs
                            if socket.name == "Surface"), None)
            if surface is None or not surface.is_linked:
                continue
            reachable = {}
            for link in surface.links:
                reachable.update(_linked_nodes(link.from_node))
            values = []
            emission_strengths = []
            for node in reachable.values():
                if node.type != "BSDF_PRINCIPLED":
                    continue
                emission_socket = node.inputs.get("Emission Strength")
                if emission_socket is not None and not emission_socket.is_linked:
                    emission_strengths.append(float(emission_socket.default_value))
                normal = node.inputs.get("Normal")
                if normal is None or not normal.is_linked:
                    continue
                for link in normal.links:
                    normal_map = link.from_node
                    if normal_map.type != "NORMAL_MAP":
                        continue
                    strength = normal_map.inputs.get("Strength")
                    if strength is not None and not strength.is_linked:
                        values.append(float(strength.default_value))
            properties = {}
            if values and all(abs(value - values[0]) < 1e-6 for value in values) and abs(values[0] - 1.0) > 1e-6:
                properties["normalScale"] = values[0]
            if emission_strengths and all(
                abs(value - emission_strengths[0]) < 1e-6 for value in emission_strengths
            ) and abs(emission_strengths[0] - 1.0) > 1e-6:
                properties["emissionIntensity"] = emission_strengths[0]
            if properties:
                overrides.setdefault(material.name, {}).update(properties)
    return overrides


def _scan_scene(context):
    objects, object_warnings = _get_export_objects(context)
    lines = [
        "Virt-A-Mate CUA Exporter preflight",
        "Scope: active mesh object",
        "Static geometry only: animations, armatures, skinning, and shape keys are excluded.",
        "",
    ]
    lines.extend("WARNING: " + warning for warning in object_warnings)
    if not objects:
        lines.append("ERROR: No mesh objects are available in this export scope.")

    material_records = {}
    images = set()
    vertices = 0
    triangles = 0
    invalid_meshes = []
    high_poly = []
    missing_assignments = []
    uv_summary = []
    context.view_layer.update()
    depsgraph = context.evaluated_depsgraph_get()
    for obj in objects:
        evaluated = obj.evaluated_get(depsgraph)
        mesh = None
        try:
            if any(modifier.type == "ARMATURE" for modifier in obj.modifiers):
                invalid_meshes.append(obj.name + " has an Armature modifier; rigged geometry is not supported")
            if obj.data.shape_keys and len(obj.data.shape_keys.key_blocks) > 1:
                invalid_meshes.append(obj.name + " has shape keys; shape-key export is not supported")
            if obj.animation_data:
                object_warnings.append(obj.name + " has animation data; only its current static mesh is exported")
            mesh = evaluated.to_mesh(preserve_all_data_layers=True, depsgraph=depsgraph)
            if mesh is None or len(mesh.polygons) == 0:
                invalid_meshes.append(obj.name + " has no polygon geometry")
                continue
            mesh.calc_loop_triangles()
            vertices += len(mesh.vertices)
            triangles += len(mesh.loop_triangles)
            if len(mesh.loop_triangles) > 100000:
                high_poly.append("%s (%d triangles)" % (obj.name, len(mesh.loop_triangles)))
            uv_count = len(mesh.uv_layers)
            if uv_count == 0:
                uv_summary.append("%s: no UV maps" % obj.name)
            elif uv_count > 1:
                uv_summary.append("%s: %d UV maps; UV0 is required, additional channels are backend-dependent"
                                  % (obj.name, uv_count))

            for polygon in mesh.polygons:
                if polygon.material_index >= len(evaluated.material_slots) or (
                    evaluated.material_slots and
                    evaluated.material_slots[polygon.material_index].material is None
                ):
                    missing_assignments.append(obj.name)
                    break

            has_uv0 = uv_count > 0
            for slot in evaluated.material_slots:
                material = slot.material
                if material is None:
                    material_records.setdefault(None, ("RED", ["Empty material slot"]))
                    continue
                level, details = _material_detail(material, has_uv0)
                previous = material_records.get(material)
                if previous:
                    old_level, old_details = previous
                    severity = {"GREEN": 0, "YELLOW": 1, "RED": 2}
                    level = max((old_level, level), key=lambda item: severity[item])
                    details = list(dict.fromkeys(old_details + details))
                material_records[material] = (level, details)
                if material.node_tree:
                    for node in material.node_tree.nodes:
                        if node.type == "TEX_IMAGE" and getattr(node, "image", None):
                            images.add(node.image)
        except Exception as exc:
            invalid_meshes.append("%s could not be evaluated: %s" % (obj.name, exc))
        finally:
            if mesh is not None:
                evaluated.to_mesh_clear()

    lines.extend([
        "",
        "Geometry: %d mesh objects, %d vertices, %d triangles" %
        (len(objects), vertices, triangles),
        "Materials: %d unique material slots" % len(material_records),
        "Textures: %d images; estimated uncompressed RGBA size %s" %
        (len(images), _format_bytes(sum(max(0, image.size[0]) * max(0, image.size[1]) * 4
                                       for image in images))),
    ])
    if not material_records:
        lines.append("WARNING: No materials were found.")
    for material, (level, details) in material_records.items():
        name = material.name if material else "(empty slot)"
        lines.append("%s %s: %s" % (level, name, "; ".join(details)))

    if uv_summary:
        lines.append("")
        lines.extend("UV: " + item for item in sorted(set(uv_summary)))
    if invalid_meshes:
        lines.append("")
        lines.extend("ERROR: " + item for item in invalid_meshes)
    if missing_assignments:
        lines.append("")
        lines.extend("WARNING: Faces with missing material assignment: %s" %
                     ", ".join(sorted(set(missing_assignments))))
    if high_poly:
        lines.append("")
        lines.extend("WARNING: High triangle count may affect runtime performance: " + item
                     for item in high_poly)

    oversized = [
        "%s (%dx%d)" % (image.name, image.size[0], image.size[1])
        for image in images if max(image.size[0], image.size[1]) > 4096
    ]
    if oversized:
        lines.append("WARNING: Texture resolution exceeds 4096: " + ", ".join(oversized))

    red = sum(1 for level, _details in material_records.values() if level == "RED")
    yellow = sum(1 for level, _details in material_records.values() if level == "YELLOW")
    if red:
        lines.append("")
        lines.append("EXPORT BLOCKED: %d unsupported or incomplete material(s) need attention." % red)
    elif yellow:
        lines.append("")
        lines.append("REVIEW: %d partially supported material(s); review their notes before exporting." % yellow)
    lines.extend([
        "",
        "Material mapping uses Blender's glTF exporter and the configured glb2cua Unity Standard mold.",
        "GLB embeds exported images. Blender procedural nodes are not translated to Unity shaders.",
        "The backend converts glTF metallic-roughness channels to Unity Standard material inputs.",
        "The backend does not provide an independent ambient-occlusion channel or bake.",
        "Bundle signature validation is not a substitute for loading the result in the target VaM version.",
    ])
    stats = {
        "objects": len(objects),
        "materials": len(material_records),
        "textures": len(images),
        "vertices": vertices,
        "triangles": triangles,
        "red": red,
        "yellow": yellow,
        "errors": len(invalid_meshes),
        "warnings": len(object_warnings) + len(high_poly) + len(missing_assignments),
    }
    return "\n".join(lines), stats, objects


def _format_bytes(value):
    units = ("B", "KB", "MB", "GB")
    amount = float(value)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return "%.1f %s" % (amount, unit)
        amount /= 1024
    return "%.1f GB" % amount


def _store_report(contents):
    name = "CUA Export Report"
    if bpy.data.texts.get(name):
        text = bpy.data.texts.new(name + " " + bpy.context.scene.name)
    else:
        text = bpy.data.texts.new(name)
    text.write(contents + "\n")
    return text.name


def _export_glb(context, objects, glb_path):
    if context.mode != "OBJECT":
        raise RuntimeError("Switch Blender to Object Mode before exporting.")
    if not hasattr(bpy.ops.export_scene, "gltf"):
        raise RuntimeError("Install or enable Blender's glTF 2.0 exporter.")
    old_selection = set(context.selected_objects)
    old_active = context.view_layer.objects.active
    try:
        bpy.ops.object.select_all(action="DESELECT")
        for obj in objects:
            obj.select_set(True)
        context.view_layer.objects.active = objects[0]
        result = bpy.ops.export_scene.gltf(
            filepath=glb_path,
            export_format="GLB",
            use_selection=True,
            export_apply=True,
            export_animations=False,
            export_yup=True,
        )
        if "FINISHED" not in result:
            raise RuntimeError("Blender's glTF exporter did not finish.")
        if not os.path.isfile(glb_path) or os.path.getsize(glb_path) == 0:
            raise RuntimeError("The glTF exporter did not create a non-empty GLB.")
    finally:
        for obj in context.view_layer.objects:
            obj.select_set(obj in old_selection)
        context.view_layer.objects.active = (
            old_active if old_active and context.view_layer.objects.get(old_active.name) else None
        )


def _output_paths(context):
    obj = context.active_object
    if obj is None or obj.type != "MESH":
        raise RuntimeError("Select one mesh object before exporting.")
    asset = bpy.path.clean_name(obj.name) or "CUA"
    directory = os.path.join(os.path.expanduser("~"), "Desktop")
    if not os.path.isdir(directory):
        raise RuntimeError("Could not find your Desktop folder: " + directory)
    bundle = os.path.join(directory, asset + ".assetbundle")
    index = 1
    while os.path.exists(bundle):
        bundle = os.path.join(directory, "%s_%03d.assetbundle" % (asset, index))
        index += 1
    name = os.path.splitext(os.path.basename(bundle))[0]
    return name, bundle, os.path.splitext(bundle)[0] + ".log"


def _engine_command(preferences):
    if preferences is None:
        raise RuntimeError("Enable the add-on and configure glb2cua in Add-on Preferences.")
    executable = bpy.path.abspath(preferences.engine_exe.strip()) if preferences.engine_exe.strip() else ""
    script = bpy.path.abspath(preferences.engine_script.strip()) if preferences.engine_script.strip() else ""
    mold = bpy.path.abspath(preferences.mold_path.strip()) if preferences.mold_path.strip() else ""
    if executable:
        if not os.path.isfile(executable):
            raise RuntimeError("Configured conversion engine executable does not exist: " + executable)
        command = [executable]
        cwd = os.path.dirname(executable)
    elif script:
        if not os.path.isfile(script):
            raise RuntimeError("Configured glb2cua script does not exist: " + script)
        python = preferences.python_path.strip() or "python"
        command = [bpy.path.abspath(python) if os.path.dirname(python) else python, script]
        cwd = os.path.dirname(script)
    else:
        raise RuntimeError("Set either the glb2cua script or a frozen engine executable in Add-on Preferences.")
    if mold and not os.path.isfile(mold):
        raise RuntimeError("Configured Unity Mold bundle does not exist: " + mold)
    return command, cwd, mold


def _valid_assetbundle(path):
    if not os.path.isfile(path) or os.path.getsize(path) < 7:
        return False
    with open(path, "rb") as stream:
        header = stream.read(16)
    return any(header.startswith(signature) for signature in _BUNDLE_SIGNATURES)


class ACUA_Preferences(AddonPreferences):
    bl_idname = __name__

    engine_script: StringProperty(
        name="glb2cua script",
        subtype="FILE_PATH",
        description="Path to glb2cua_mold.py; leave empty when using the frozen executable",
    )
    engine_exe: StringProperty(
        name="Frozen engine executable",
        subtype="FILE_PATH",
        description="Optional standalone glb2cua executable; takes precedence over the script",
    )
    python_path: StringProperty(
        name="Python executable",
        default="python",
        description="Python launcher used to run glb2cua_mold.py",
    )
    mold_path: StringProperty(
        name="Unity Mold bundle",
        subtype="FILE_PATH",
        description="Optional explicit Mold.assetbundle; blank uses the engine's adjacent default",
    )
    def draw(self, context):
        layout = self.layout
        layout.label(text="The bundle format and shaders come from glb2cua's Unity Mold.")
        layout.prop(self, "engine_script")
        layout.prop(self, "engine_exe")
        layout.prop(self, "python_path")
        layout.prop(self, "mold_path")


class ACUA_OT_export(Operator):
    bl_idname = "vam_cua.export"
    bl_label = "Export CUA"
    bl_description = "Export static geometry to GLB and run the configured glb2cua conversion engine"
    bl_options = {"REGISTER"}

    def _cleanup(self, context):
        if self._timer:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None
        if self._log_handle:
            self._log_handle.close()
            self._log_handle = None
        cleanup_error = None
        if self._temp_dir and os.path.isdir(self._temp_dir):
            try:
                shutil.rmtree(self._temp_dir)
            except OSError as exc:
                cleanup_error = exc
            self._temp_dir = None
        context.workspace.status_text_set(None)
        return cleanup_error

    def _cleanup_and_report(self, context):
        error = self._cleanup(context)
        if error:
            self.report({"WARNING"}, "Temporary-file cleanup failed: %s" % error)

    def _finish_report(self, text):
        report = bpy.data.texts.get(self._report_name) if self._report_name else None
        if report:
            report.write("\n" + text + "\n")

    def execute(self, context):
        self._process = None
        self._timer = None
        self._log_handle = None
        self._temp_dir = None
        self._glb_path = None
        self._bundle_path = None
        self._report_name = None

        report, stats, objects = _scan_scene(context)
        self._report_name = _store_report(report)
        if not objects or stats["errors"] or stats["red"]:
            self.report({"ERROR"}, "Export stopped by preflight. See Text datablock '%s'." % self._report_name)
            return {"CANCELLED"}

        preferences = _prefs(context)
        try:
            command, cwd, mold = _engine_command(preferences)
            name, self._bundle_path, log_path = _output_paths(context)
        except (OSError, RuntimeError) as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}

        if stats["yellow"]:
            self.report({"WARNING"}, "Some materials are partially supported; details are in the preflight report.")
        try:
            self._temp_dir = tempfile.mkdtemp(prefix="vam_cua_")
            self._glb_path = os.path.join(self._temp_dir, name + ".glb")
            _export_glb(context, objects, self._glb_path)
            env = os.environ.copy()
            env.update({
                "NORMALIZE": "0",
                "COLLIDER": "none",
                "TWO_SIDED": "off",
                "PYTHONIOENCODING": "utf-8",
            })
            if mold:
                env["MOLD"] = mold
            elif "MOLD" in env:
                env.pop("MOLD")
            env.pop("COLLIDER_MAP", None)
            overrides = _material_overrides(objects)
            if overrides:
                overrides_path = os.path.join(self._temp_dir, "material_overrides.json")
                with open(overrides_path, "w", encoding="utf-8") as overrides_file:
                    json.dump({"materials": overrides}, overrides_file)
                env["OVERRIDES"] = overrides_path
            else:
                env.pop("OVERRIDES", None)
            self._log_handle = open(log_path, "w", encoding="utf-8")
            self._process = subprocess.Popen(
                command + [self._glb_path, name, self._bundle_path],
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=self._log_handle,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, RuntimeError, ValueError) as exc:
            self._finish_report("Export failed: %s" % exc)
            self._cleanup_and_report(context)
            self.report({"ERROR"}, "Export failed: %s" % exc)
            return {"CANCELLED"}

        self._timer = context.window_manager.event_timer_add(0.5, window=context.window)
        context.window_manager.modal_handler_add(self)
        context.workspace.status_text_set("Converting CUA: %s (Esc cancels)" % name)
        self.report({"INFO"}, "Converting in the background. Output: " + self._bundle_path)
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if event.type == "ESC" and event.value == "PRESS":
            if self._process and self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait()
            self._finish_report("Conversion cancelled by user.")
            self._cleanup_and_report(context)
            self.report({"WARNING"}, "Conversion cancelled.")
            return {"CANCELLED"}
        if event.type != "TIMER":
            return {"PASS_THROUGH"}
        if self._process.poll() is None:
            return {"PASS_THROUGH"}

        return_code = self._process.returncode
        if self._log_handle:
            self._log_handle.flush()
            self._log_handle.close()
            self._log_handle = None
        try:
            with open(os.path.splitext(self._bundle_path)[0] + ".log", "r", encoding="utf-8", errors="replace") as log:
                log_tail = log.read()[-6000:].strip()
        except OSError as exc:
            log_tail = "Could not read conversion log: %s" % exc

        if return_code == 0 and _valid_assetbundle(self._bundle_path):
            self._finish_report("Conversion succeeded. AssetBundle header and output file were verified.\nOutput: %s\nLog: %s"
                                % (self._bundle_path, os.path.splitext(self._bundle_path)[0] + ".log"))
            self._cleanup_and_report(context)
            self.report({"INFO"}, "CUA created and bundle signature verified: " + self._bundle_path)
            if log_tail:
                warnings = [line.strip() for line in log_tail.splitlines()
                            if "UNSUPPORTED:" in line or "LOSSY:" in line]
                if warnings:
                    self.report({"WARNING"}, "Converter reported data loss. See the conversion log.")
            return {"FINISHED"}

        reason = "Conversion engine exited with code %s." % return_code
        if return_code == 0:
            reason += " Output is missing, empty, or does not have a recognized Unity AssetBundle signature."
        self._finish_report(reason + "\n" + log_tail)
        self._cleanup_and_report(context)
        self.report({"ERROR"}, reason + " See the conversion log for details.")
        return {"CANCELLED"}


class ACUA_PT_exporter(Panel):
    bl_label = "CUA Exporter"
    bl_idname = "ACUA_PT_exporter"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "VaM Tools"

    def draw(self, context):
        layout = self.layout
        preferences = _prefs(context)
        active_mesh = context.active_object and context.active_object.type == "MESH"
        layout.label(text="Select a mesh object, then export it to your Desktop.")
        row = layout.row()
        row.enabled = bool(active_mesh)
        row.operator(
            ACUA_OT_export.bl_idname,
            text="Export .assetbundle to Desktop",
            icon="EXPORT",
        )
        if active_mesh:
            layout.label(text="Output: Desktop (existing files are preserved)")
        if not preferences or (not preferences.engine_script and not preferences.engine_exe):
            layout.label(text="Set glb2cua once in add-on preferences.", icon="ERROR")


_CLASSES = (
    ACUA_Preferences,
    ACUA_OT_export,
    ACUA_PT_exporter,
)


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)


def unregister():
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
