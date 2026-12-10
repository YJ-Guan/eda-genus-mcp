"""Validate and atomically update the project config selected at MCP startup."""

from contextlib import contextmanager
import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

from genus_config import normalize_config, resolve_technology


def read_project(path):
    contents = path.read_bytes()
    return json.loads(contents.decode("utf-8-sig")), hashlib.sha256(contents).hexdigest()


def merge_patch(current, patch):
    result = dict(current) if isinstance(current, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, dict):
            result[key] = merge_patch(result.get(key), value)
        else:
            result[key] = value
    return result


def validate_project(path, document):
    try:
        config = normalize_config(path, document)
    except (ValueError, OSError) as exc:
        return None, [dict(code="invalid_config", detail=str(exc))]
    issues = []
    for profile, settings in config["profiles"].items():
        for corner, specs in settings["corners"].items():
            for vt in list(specs["std_cell"].get("vt_patterns", {})) or [None]:
                try:
                    resolve_technology(config, profile, corner, vt)
                except (ValueError, OSError) as exc:
                    issues.append(dict(code="invalid_libraries", profile=profile, corner=corner, vt=vt, detail=str(exc)))
    return config, issues


def project_lock_path(path):
    return path.with_name("." + path.name + ".lock")


@contextmanager
def lock_project(path):
    with project_lock_path(path).open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def replace_project(path, document):
    contents = (json.dumps(document, indent=2, ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
    mode = stat.S_IMODE(path.stat().st_mode)
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        temporary = Path(stream.name)
    try:
        temporary.write_bytes(contents)
        temporary.chmod(mode)
        temporary.replace(path)
    finally:
        if temporary.exists():
            temporary.unlink()
    return hashlib.sha256(contents).hexdigest()


def update_project(path, revision, document, previous):
    with lock_project(path):
        latest_revision = hashlib.sha256(path.read_bytes()).hexdigest()
        if latest_revision != revision:
            return latest_revision, [dict(code="revision_conflict", detail="Read the current config and reapply your patch.")]
        if document != previous:
            latest_revision = replace_project(path, document)
    return latest_revision, []
