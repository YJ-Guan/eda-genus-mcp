"""Capture project inputs before LSF dispatch and stage a private copy per job."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat


PATH_LISTS = ("rtl", "filelists", "sdc", "include_dirs")
SCRIPT_SUFFIXES = {".f", ".flist", ".lst", ".sdc", ".tcl"}
HDL_SUFFIXES = {".v", ".sv", ".vh", ".svh"}
ENV_REFERENCE = re.compile(rb"\$(?:\{?(?:\:\:)?env\(([A-Za-z_][A-Za-z0-9_]*)\)|\{?([A-Za-z_][A-Za-z0-9_]*))")


def sha256_file(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def relative_input(path, root):
    try:
        return Path(path).relative_to(root)
    except ValueError:
        raise ValueError("Input {} is outside snapshot root {}. Set snapshot_root to the shared project root.".format(
            path, root)) from None


def snapshot_paths(plan):
    root = Path(plan["snapshot_root"])
    return dict(project_dir=relative_input(plan["project_dir"], root).as_posix(), **{
        key: [relative_input(path, root).as_posix() for path in plan[key]] for key in PATH_LISTS
    })


def tree_manifest(root):
    manifest = {}
    for path in sorted(root.rglob("*")):
        key = path.relative_to(root).as_posix()
        if path.is_symlink():
            manifest[key] = {"link": os.readlink(str(path))}
        elif path.is_file():
            manifest[key] = {"sha256": sha256_file(path)}
        elif path.is_dir():
            manifest[key] = {"directory": True}
        else:
            raise ValueError("Unsupported input in project snapshot: " + str(path))
    return manifest


def capture_project(root, workspace, excluded_roots):
    ignored = set(excluded_roots)
    skipped = []

    def exclude(directory, names):
        directory = Path(directory)
        excluded = []
        for name in names:
            path = directory / name
            if name in {".git", "__pycache__"} or path in ignored:
                excluded.append(name)
            elif path.is_symlink():
                try:
                    path.resolve(strict=True).relative_to(root)
                except (ValueError, OSError, RuntimeError):
                    excluded.append(name)
                    skipped.append(path.relative_to(root).as_posix())
        return excluded

    def copy_stable(source, destination):
        before = os.stat(source)
        shutil.copy2(source, destination)
        after = os.stat(source)
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError("Input changed while taking snapshot: " + source)

    shutil.copytree(str(root), str(workspace), symlinks=True, ignore=exclude, copy_function=copy_stable)
    for path in workspace.rglob("*"):
        if path.is_symlink():
            original = root / path.relative_to(workspace)
            target = workspace / original.resolve(strict=True).relative_to(root)
            path.unlink()
            path.symlink_to(os.path.relpath(str(target), str(path.parent)), target_is_directory=target.is_dir())
    return sorted(skipped)


def manifest_digest(root):
    data = json.dumps(tree_manifest(root), sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(data).hexdigest()


def project_environment(workspace, original, paths):
    declared_scripts = set(paths["filelists"] + paths["sdc"])
    names = set()
    for path in workspace.rglob("*"):
        if not path.is_symlink() and path.is_file() and (
                path.suffix.lower() in SCRIPT_SUFFIXES or path.relative_to(workspace).as_posix() in declared_scripts):
            names.update((env or variable).decode("ascii") for env, variable in ENV_REFERENCE.findall(path.read_bytes()))
    values = {}
    system_paths = {"HOME", "CODEX_HOME", "PWD", "OLDPWD", "TMPDIR", "TMP", "TEMP", "PATH", "LD_LIBRARY_PATH", "PYTHONPATH"}
    for name in sorted(names - system_paths):
        value = Path(os.environ.get(name, ""))
        if value.is_absolute():
            try:
                values[name] = value.resolve().relative_to(original).as_posix()
            except ValueError:
                pass
    return values


def rebase_workspace(workspace, original, paths):
    old = os.fsencode(str(original))
    new = os.fsencode(str(workspace))
    scripts = set(paths["filelists"] + paths["sdc"])
    absolute_path = re.compile(re.escape(old) + rb"(?=[/\\\s\"'};\]]|$)")
    include_path = re.compile(rb"(`include\s+\")" + re.escape(old) + rb"(?=[/\\])")
    for path in workspace.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        if path.suffix.lower() in SCRIPT_SUFFIXES or path.relative_to(workspace).as_posix() in scripts:
            pattern = absolute_path
            replace = lambda match: new
        elif path.suffix.lower() in HDL_SUFFIXES:
            pattern = include_path
            replace = lambda match: match[1] + new
        else:
            continue
        data = path.read_bytes()
        updated = pattern.sub(replace, data)
        if updated != data:
            mode = path.stat().st_mode
            if not mode & stat.S_IWUSR:
                path.chmod(mode | stat.S_IWUSR)
            try:
                path.write_bytes(updated)
            finally:
                if not mode & stat.S_IWUSR:
                    path.chmod(mode)


def library_fingerprints(files):
    return {filename: sha256_file(Path(filename)) for filename in files}
