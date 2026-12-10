"""Load technology profiles and resolve per-job synthesis inputs."""

from fnmatch import fnmatchcase
import json
import os
from pathlib import Path
import re
import shlex


EFFORTS = ("low", "medium", "high")
NAME = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}"
DEFAULT_N = 1
DEFAULT_MEM = 20000
MAX_N = 128
MAX_MEM = 2147483647
OPTIONAL_LIBRARY_GROUPS = ("memory", "lp_cell", "other_cell")


def mapping(value, label, allowed=None):
    if not isinstance(value, dict) or (allowed is None and not value):
        raise ValueError(label + " must be a JSON object" + (" with entries" if allowed is None else ""))
    if allowed is not None and value.keys() - allowed:
        raise ValueError("Unknown {} settings: {}".format(label, ", ".join(sorted(value.keys() - allowed))))
    return value


def string(value, label, pattern=None):
    if not isinstance(value, str) or not value or any(c in value for c in "\x00\r\n"):
        raise ValueError(label + " must be a nonempty single-line string")
    if pattern and not re.fullmatch(pattern, value):
        raise ValueError("Invalid {}: {}".format(label, value))
    return value


def strings(value, label):
    if not isinstance(value, list):
        raise ValueError(label + " must be an array of strings")
    return [string(item, label + " entry") for item in value]


def integer(value, label, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise ValueError("{} must be an integer from 1 to {}".format(label, maximum))
    return value


def path_from(base, value, label):
    return (base / Path(string(value, label)).expanduser()).resolve()


def checked_path(base, value, label, directory=False):
    path = path_from(base, value, label)
    exists = path.is_dir() if directory else path.is_file()
    if not exists:
        raise ValueError("{} {} does not exist: {}".format(label, "directory" if directory else "file", path))
    return str(path)


def library_spec(value, label, std_cell=False):
    allowed = {"dirs", "patterns", "files", "filelists"}
    if std_cell:
        allowed.update(("vt_patterns", "default_vt", "common_patterns"))
    spec = mapping(value, label, allowed)
    result = {key: strings(spec.get(key, []), label + "." + key) for key in ("dirs", "patterns", "files", "filelists")}
    if not (result["dirs"] or result["files"] or result["filelists"]) or (result["patterns"] and not result["dirs"]):
        raise ValueError(label + " needs dirs, files or filelists. Patterns require dirs.")
    for pattern in result["patterns"]:
        path = Path(pattern)
        if path.anchor or ".." in path.parts:
            raise ValueError(label + ".patterns must stay relative to the configured library directories")
    if "vt_patterns" in spec:
        result["vt_patterns"] = variants = {}
        for name, value in mapping(spec["vt_patterns"], label + ".vt_patterns").items():
            vt = string(name, label + " VT name", NAME).upper()
            patterns = strings(value, label + ".vt_patterns." + name)
            if vt in variants or not patterns:
                raise ValueError(label + ".vt_patterns needs unique VT names and nonempty pattern lists")
            variants[vt] = patterns
        default = spec.get("default_vt")
        if "default_vt" in spec:
            default = string(default, label + ".default_vt", NAME).upper()
            if default not in variants:
                raise ValueError(label + ".default_vt must be listed in vt_patterns")
        elif len(variants) == 1:
            default = next(iter(variants))
        result["default_vt"] = default
        result["common_patterns"] = strings(spec.get("common_patterns", []), label + ".common_patterns")
    elif "default_vt" in spec or "common_patterns" in spec:
        raise ValueError(label + ".default_vt and common_patterns require vt_patterns")
    return result


def is_lib(path):
    return path.name.lower().endswith((".lib", ".lib.gz")) and path.is_file()


def read_lib_filelist(filelist):
    entries = {}
    with filelist.open(encoding="utf-8-sig") as stream:
        for line_no, line in enumerate(stream, 1):
            if line.lstrip().startswith("//"):
                continue
            location = "{}:{}".format(filelist, line_no)
            try:
                paths = shlex.split(line, comments=True)
            except ValueError as exc:
                raise ValueError("{}: {}".format(location, exc)) from exc
            for name in paths:
                path = filelist.parent / Path(os.path.expandvars(string(name, location))).expanduser()
                if not is_lib(path):
                    raise ValueError("{} needs an existing .lib or .lib.gz file: {}".format(location, path))
                entries.setdefault(path.resolve(), str(path))
    if not entries:
        raise ValueError("Liberty filelist is empty: {}".format(filelist))
    return entries


def resolve_libraries(base, spec, label):
    selected = {}
    for name in spec["files"]:
        path = base / Path(os.path.expandvars(name)).expanduser()
        if not is_lib(path):
            raise ValueError("{} needs an existing .lib or .lib.gz file: {}".format(label, path))
        selected.setdefault(path.resolve(), str(path))
    for name in spec["filelists"]:
        filelist = Path(checked_path(base, os.path.expandvars(name), label + ".filelists"))
        for path, spelling in read_lib_filelist(filelist).items():
            selected.setdefault(path, spelling)
    roots = [Path(checked_path(base, os.path.expandvars(name), label + ".dirs", directory=True)) for name in spec["dirs"]]
    discovered = {}
    for pattern in spec["patterns"] or ["**/*"]:
        matches = {}
        for root in roots:
            for path in sorted(root.glob(pattern)):
                if is_lib(path):
                    matches.setdefault(path.resolve(), str(path))
        if roots and not matches:
            raise ValueError("{} found no Liberty files for {!r} under {}".format(label, pattern, roots))
        discovered.update(matches)
    if roots and not spec["patterns"] and not spec.get("vt_patterns") and len(discovered) > 1:
        candidates = list(discovered.values())
        preview = ", ".join(candidates[:12])
        raise ValueError("{} matched {} libraries. Set patterns or list the required files. Candidates: {}".format(
            label, len(candidates), preview))
    for path, spelling in discovered.items():
        selected.setdefault(path, spelling)
    return list(selected.values())


def matches_library(path, patterns):
    name = Path(path)
    targets = (name.name.casefold(), name.as_posix().casefold())
    return any(fnmatchcase(target, pattern.casefold()) for pattern in patterns for target in targets)


def resolve_std_cells(base, spec, label, vt):
    variants = spec.get("vt_patterns", {})
    vt = string(vt, "vt", NAME).upper() if vt is not None else spec.get("default_vt")
    if vt is None and variants:
        raise ValueError("{} requires vt. Available choices: {}".format(label, ", ".join(variants)))
    if vt is not None and vt not in variants:
        raise ValueError("{} does not configure VT {}. Available choices: {}".format(
            label, vt, ", ".join(variants) or "none"))
    libraries = resolve_libraries(base, spec, label)
    if vt is None:
        return vt, libraries
    matches = {path for path in libraries if matches_library(path, variants[vt])}
    if not matches:
        raise ValueError("{} has no standard-cell libraries matching VT {}".format(label, vt))
    return vt, [path for path in libraries if path in matches or matches_library(path, spec["common_patterns"])]


def resolve_technology(config, profile, corner, vt=None):
    if profile not in config["profiles"]:
        raise ValueError("Unknown technology profile: " + profile)
    settings = config["profiles"][profile]
    corner = settings["default_corner"] if corner is None else corner
    if corner not in settings["corners"]:
        raise ValueError("Unknown corner for {}: {}".format(profile, corner))
    base = config["base_dir"]
    specs = settings["corners"][corner]
    label = "{}.{}.".format(profile, corner)
    vt, std_cell = resolve_std_cells(base, specs["std_cell"], label + "std_cell", vt)
    libraries = {"std_cell": std_cell}
    for group in OPTIONAL_LIBRARY_GROUPS:
        if group in specs:
            libraries[group] = resolve_libraries(base, specs[group], label + group)
    unique = {}
    for files in libraries.values():
        for path in files:
            unique.setdefault(Path(path).resolve(), path)
    return dict(profile=profile, corner=corner, vt=vt, module=settings["module"], libraries=libraries,
                lib_files=list(unique.values()))


def load_profile(name, value, default_module):
    string(name, "profile name", NAME)
    profile = mapping(value, "technology profile " + name, {"module", "corners", "default_corner"})
    module = string(profile.get("module", default_module), name + ".module", r"[A-Za-z0-9][A-Za-z0-9_./+-]*")
    corners = mapping(profile.get("corners"), name + ".corners")
    library_sets = {}
    for corner, value in corners.items():
        string(corner, "corner name", NAME)
        label = name + ".corners." + corner
        libs = mapping(value, label, {"std_cell", *OPTIONAL_LIBRARY_GROUPS})
        library_sets[corner] = {key: library_spec(spec, label + "." + key, std_cell=key == "std_cell")
                                for key, spec in libs.items()}
        if "std_cell" not in libs:
            raise ValueError(label + ".std_cell is required")
    default = profile.get("default_corner", next(iter(corners)))
    if not isinstance(default, str) or default not in corners:
        raise ValueError(name + ".default_corner must be a configured corner")
    return {"module": module, "default_corner": default, "corners": library_sets}


def design_inputs(project_dir, top, rtl, filelists, sdc, include_dirs, defines):
    project = Path(checked_path(Path.cwd(), project_dir, "project_dir", directory=True))
    params = {"project_dir": str(project), "top": string(top, "top", r"[A-Za-z_][A-Za-z0-9_$]*"),
              "defines": strings([] if defines is None else defines, "defines")}
    for key, value in (("rtl", rtl), ("filelists", filelists), ("sdc", sdc), ("include_dirs", include_dirs)):
        params[key] = [checked_path(project, entry, key, directory=key == "include_dirs")
                       for entry in strings([] if value is None else value, key)]
    if bool(params["rtl"]) == bool(params["filelists"]):
        raise ValueError("Provide exactly one nonempty rtl or filelists array")
    if not params["sdc"]:
        raise ValueError("Provide at least one SDC file in sdc")
    return params


def load_config(path):
    path = path.resolve()
    return normalize_config(path, json.loads(path.read_text(encoding="utf-8-sig")))


def normalize_config(path, config):
    config = mapping(config, "config", {
        "state_dir", "genus_module", "module_init", "module_paths", "max_parallel", "queue_timeout_s", "profiles",
    })
    module = string(config.get("genus_module", "genus/21.18"), "genus_module", r"[A-Za-z0-9][A-Za-z0-9_./+-]*")
    use_default_state_dir = "state_dir" not in config
    return {
        "base_dir": path.parent,
        "state_dir": path_from(path.parent, config.get("state_dir", "~/ai_syn"), "state_dir"),
        "legacy_state_dir": path_from(path.parent, "~/mcp_eda_genus_syn", "state_dir") if use_default_state_dir else None,
        "module_init": checked_path(path.parent, config["module_init"], "module_init") if "module_init" in config else "",
        "module_paths": [checked_path(path.parent, entry, "module_paths", directory=True)
                         for entry in strings(config.get("module_paths", []), "module_paths")],
        "max_parallel": integer(config.get("max_parallel", 1), "max_parallel", 64),
        "queue_timeout_s": integer(config.get("queue_timeout_s", 3600), "queue_timeout_s", 604800),
        "profiles": {name: load_profile(name, profile, module)
                     for name, profile in mapping(config.get("profiles"), "profiles").items()},
    }
