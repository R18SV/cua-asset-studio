import importlib
import os
import runpy
import subprocess
import sys


def _python_env(dependencies_dir):
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = dependencies_dir + (os.pathsep + existing if existing else "")
    return env


def _run(command, env):
    print("RUN:", " ".join(command), flush=True)
    return subprocess.call(command, env=env)


def _ensure_dependencies(requirements_path, dependencies_dir, env):
    probe = "import UnityPy, pygltflib, PIL, numpy"
    if _run([sys.executable, "-c", probe], env) == 0:
        print("glb2cua Python dependencies are ready.", flush=True)
        return

    if _run([sys.executable, "-m", "pip", "--version"], env) != 0:
        if _run([sys.executable, "-m", "ensurepip", "--upgrade"], env) != 0:
            raise RuntimeError("Blender's bundled Python could not bootstrap pip.")

    command = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--upgrade",
        "--target",
        dependencies_dir,
        "-r",
        requirements_path,
    ]
    if _run(command, env) != 0:
        raise RuntimeError("Could not install glb2cua dependencies. See the conversion log.")
    if _run([sys.executable, "-c", probe], env) != 0:
        raise RuntimeError("Installed glb2cua dependencies could not be imported.")


def _verify_mold(verifier_path, mold_path, dependencies_dir):
    original_argv = sys.argv[:]
    dependencies_dir = os.path.abspath(dependencies_dir)
    sys.path_importer_cache.pop(dependencies_dir, None)
    importlib.invalidate_caches()
    if dependencies_dir not in sys.path:
        sys.path.insert(0, dependencies_dir)
    sys.argv = [verifier_path, mold_path]
    try:
        runpy.run_path(verifier_path, run_name="__main__")
    except SystemExit as exc:
        if exc.code not in (None, 0):
            raise RuntimeError("The bundled Unity Mold failed its compatibility checks.")
    finally:
        sys.argv = original_argv


def main():
    if len(sys.argv) != 5:
        raise SystemExit(
            "Usage: prepare.py <mold> <requirements> <dependencies-dir> <mold-verifier>"
        )

    mold_path, requirements_path, dependencies_dir, verifier_path = sys.argv[1:]
    for path in (mold_path, requirements_path, verifier_path):
        if not os.path.isfile(path):
            raise RuntimeError("Required bundled backend file is missing: " + path)
    os.makedirs(dependencies_dir, exist_ok=True)
    env = _python_env(dependencies_dir)
    _ensure_dependencies(requirements_path, dependencies_dir, env)
    _verify_mold(verifier_path, mold_path, dependencies_dir)
    print("BACKEND_READY Unity=2018.1.9f2", flush=True)


if __name__ == "__main__":
    main()
