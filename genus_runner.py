"""Plan Genus jobs, submit them to LSF and expose their reports to MCP."""

from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid

from genus_config import (DEFAULT_MEM, DEFAULT_N, EFFORTS, MAX_MEM, MAX_N, OPTIONAL_LIBRARY_GROUPS,
                          design_inputs, integer, load_config, resolve_technology, string)
from genus_lsf import bsub_args, find_job_by_name, job_status, missing_commands, request_cancel, submit_lsf
from genus_project import merge_patch, project_lock_path, read_project, update_project, validate_project
from genus_quality import POWER_FIELDS, experiment_markdown, experiment_row, number, quality_summary
from genus_snapshot import (PATH_LISTS, capture_project, library_fingerprints, manifest_digest, project_environment,
                            rebase_workspace, sha256_file, snapshot_paths, tree_manifest)


PACKAGE = Path(__file__).resolve().parent
JOB_ID_PATTERN = r"^(?:[0-9]{8}_[0-9]{6}_)?[0-9a-f]{32}$"
PLAN_ID_PATTERN = r"^[0-9a-f]{32}$"
TIMING = ("setup", "hold", "i2r", "r2r", "r2o", "i2o")
REPORTS = TIMING + ("timing_summary", "area", "gates", "qor", "power", "timing_intent", "unresolved")
REQUIRED = {name: "reports/{}.rpt".format(name) for name in REPORTS}
REQUIRED.update(netlist="outputs/mapped.v", sdc="outputs/mapped.sdc")
ARTIFACTS = dict(REQUIRED, summary="summary.json", inputs="inputs.json", script="run.tcl",
                 log="genus.stdout.log", genus_log="genus.log", worker_log="worker.log", lsf_log="lsf.log",
                 manifest="manifest.json")
ACTIVE = {"queued", "running"}
TERMINAL = {"succeeded", "failed", "timed_out", "cancelled"}
DIAGNOSTICS = {
    "library_changed": "Check the PDK update and prepare a new plan after verifying the intended Liberty files.",
    "workspace_changed": "Resubmit the saved plan to stage a fresh private workspace. Check for edits to the old job workspace.",
    "flow_changed": "Resubmit the saved plan to stage the original Genus scripts.",
    "snapshot_staging_failed": "Check the snapshot manifest, file permissions and free space, then prepare a new plan.",
    "module_load_failed": "Read the Genus log and verify module initialization on an LSF execution host.",
    "genus_failed": "Read log and inspect the recorded Genus stage before changing the inputs.",
    "missing_artifacts": "Read log and check why Genus did not generate the listed artifacts.",
    "lsf_submission_rejected": "Read worker_log and check the queue and resource request before retrying.",
    "lsf_submission_unconfirmed": "Use genus_recover to find the existing job by LSF name before retrying.",
    "worker_did_not_report_before_deadline": "Use genus_recover to reconcile the scheduler state before retrying.",
    "worker_failed": "Read worker_log and use genus_recover if an LSF job name or ID was recorded.",
    "lsf_queue_timeout": "Check the cancellation result and queue capacity before retrying.",
    "genus_timeout": "Check the cancellation result and the last Genus stage before changing the time limit.",
}


class JobCancelled(Exception):
    pass


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as stream:
        tmp = Path(stream.name)
    try:
        tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink()


def update(job, status, state, **fields):
    status.pop("deadline", None)
    status.update(fields, state=state, updated_at=time.time())
    write_json(job / "status.json", status)


def job_file(job, relative):
    path = job / relative
    if path.resolve() == path and path.is_file():
        return path
    return None


def tcl_word(value):
    if not value:
        return '""'
    return re.sub(r'([\s\\"\[\]{}$;#])', r'\\\1', str(value))


def tcl_script(job, plan, template=None):
    values = {key: plan[key] for key in (
        "project_dir", "top", "language", "rtl", "filelists", "sdc", "include_dirs", "defines",
        "effort", "max_paths", "require_clocks",
    )}
    values.update(job_dir=str(job), report_dir=str(job / "reports"), lib_files=plan["lib_files"], cpus=plan["n"],
                  prefer_library_cells=any(plan["libraries"].get(group) for group in OPTIONAL_LIBRARY_GROUPS))
    header = []
    for key, value in values.items():
        if isinstance(value, list):
            word = "[list{}]".format("".join(" " + tcl_word(item) for item in value))
        else:
            word = tcl_word(str(int(value)) if isinstance(value, bool) else str(value))
        header.append("set ::{} {}\n".format(key, word))
    return "".join(header) + (template or PACKAGE / "synth.tcl").read_text(encoding="utf-8")


def launch_command(module, module_init, module_paths, *args, launcher=None):
    command = ["/bin/bash", str(launcher or PACKAGE / "launch_genus.sh"), module, module_init]
    for path in reversed(module_paths):
        command.extend(("--module-path", path))
    return command + list(args)


def worker_env():
    env = os.environ.copy()
    env.pop("GENUS_MCP_TOKEN", None)
    env.pop("BASH_ENV", None)
    return env


def phase(job):
    try:
        return (job / "progress.txt").read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "module_load"


def execution_status(job):
    try:
        return read_json(job / "execution.json")
    except FileNotFoundError:
        return None


def recorded_job_state(job):
    state = read_json(job / "status.json")
    reason = state.get("reason")
    if state["state"] in ACTIVE or reason in {"lsf_submission_unconfirmed", "worker_failed"}:
        execution = execution_status(job)
        if execution and (reason != "worker_failed" or execution["state"] in TERMINAL):
            state.pop("reason", None)
            state.pop("detail", None)
            if "lsf_job_id" in state:
                execution.pop("lsf_job_id", None)
            state.update(execution)
    deadline = state.pop("deadline", None)
    if state["state"] in ACTIVE and deadline is not None and time.time() > deadline + 30:
        state.update(state="interrupted", reason="worker_did_not_report_before_deadline")
    return state


def cancel_record(job):
    try:
        return read_json(job / "cancel.json")
    except FileNotFoundError:
        return {}


def cancel_job(job, lsf_id=None, retry=False):
    try:
        import fcntl
    except ImportError:
        raise ValueError("LSF cancellation requires the Linux MCP environment") from None

    with (job / "cancel.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        request = cancel_record(job)
        request.setdefault("requested_at", time.time())
        if lsf_id and not request.get("accepted") and (retry or request.get("lsf_job_id") != lsf_id):
            accepted, detail = request_cancel(job, lsf_id)
            request.update(lsf_job_id=lsf_id, accepted=accepted, detail=detail)
        write_json(job / "cancel.json", request)
    return request


def job_diagnostic(state):
    code = state.get("reason")
    if not code:
        return None
    lsf_confirmed_finished = state.get("lsf_state") in {"DONE", "EXIT"}
    submit_may_have_succeeded = bool(state.get("lsf_job_id") or state.get("lsf_state")
                                     or code == "worker_failed" and state.get("lsf_job_name"))
    retry_safe = (state["state"] in TERMINAL and state["state"] != "timed_out"
                  and (not submit_may_have_succeeded or lsf_confirmed_finished))
    return dict(code=code, stage=state.get("stage"), retry_safe=retry_safe,
                next_step=DIAGNOSTICS.get(code, "Inspect worker_log, lsf_log and the last Genus stage."))


class GenusRunner:
    def __init__(self, config_path):
        self.config_path = config_path.resolve()
        self.config = load_config(self.config_path)
        self.state_dir = self.config["state_dir"]
        self.legacy_state_dir = self.config["legacy_state_dir"]
        self.plans_dir = self.state_dir / ".plans"
        self.profiles = self.config["profiles"]

    def project_config(self, action, patch=None, revision=None):
        if action == "get" and (patch is not None or revision is not None):
            raise ValueError("get accepts only action")
        if action == "validate" and revision is not None:
            raise ValueError("validate accepts action and an optional patch")
        if action == "update" and (not isinstance(patch, dict) or revision is None):
            raise ValueError("update requires an object patch and the revision returned by get or validate")
        if action not in {"get", "validate", "update"}:
            raise ValueError("action must be get, validate or update")

        current, current_revision = read_project(self.config_path)
        result = dict(ok=True, updated=False, config_path=str(self.config_path), revision=current_revision)
        if action == "get":
            return dict(result, config=current, active_state_dir=str(self.state_dir))
        if action == "update" and revision != current_revision:
            return dict(result, ok=False, issues=[dict(code="revision_conflict",
                        detail="Read the current config and reapply your patch.")])

        document = current if patch is None else merge_patch(current, patch)
        previous = current if isinstance(current, dict) else {}
        absent = object()
        changed = sorted(key for key in previous.keys() | document.keys()
                         if previous.get(key, absent) != document.get(key, absent)) if isinstance(document, dict) else []
        config, issues = validate_project(self.config_path, document)
        result.update(config=document, changed_keys=changed, issues=issues, ok=not issues)
        if issues:
            return result
        result.update(active_state_dir=str(self.state_dir), configured_state_dir=str(config["state_dir"]),
                      restart_required=(config["state_dir"], config["legacy_state_dir"]) !=
                      (self.state_dir, self.legacy_state_dir))
        if action == "validate":
            return result

        revision, issues = update_project(self.config_path, current_revision, document, current)
        if issues:
            return dict(result, ok=False, issues=issues, revision=revision)
        self.config = config
        self.profiles = config["profiles"]
        return dict(result, revision=revision, updated=document != current)

    def list_profiles(self):
        profiles = []
        for name, settings in self.profiles.items():
            vt_by_corner = {}
            for corner, libraries in settings["corners"].items():
                std_cell = libraries["std_cell"]
                vt_by_corner[corner] = dict(choices=list(std_cell.get("vt_patterns", {})), default=std_cell.get("default_vt"))
            profiles.append(dict(name=name, corners=list(settings["corners"]), module=settings["module"],
                                 default_corner=settings["default_corner"], vt_by_corner=vt_by_corner))
        return dict(profiles=profiles, max_parallel=self.config["max_parallel"],
                    default_bsub_args=bsub_args(DEFAULT_N, DEFAULT_MEM))

    def technology(self, profile, corner, vt=None):
        return resolve_technology(self.config, profile, corner, vt)

    def plan(self, profile, top, sdc, project_dir=".", rtl=None, filelists=None, include_dirs=None, defines=None,
             language="sv", require_clocks=False, corner=None, vt=None, effort="medium", max_paths=20,
             n=DEFAULT_N, mem=DEFAULT_MEM, timeout_s=7200, snapshot_root=None, label=None,
             initiation_interval_cycles=None, throughput_clock=None):
        inputs = design_inputs(project_dir, top, rtl, filelists, sdc, include_dirs, defines)
        root = Path(inputs["project_dir"]) if snapshot_root is None else (Path.cwd() / Path(
            string(snapshot_root, "snapshot_root")).expanduser()).resolve()
        if not root.is_dir() or root == root.parent:
            raise ValueError("snapshot_root must be an existing project directory below the filesystem root")
        if label is not None:
            label = string(label, "label", r".{1,100}")
        if initiation_interval_cycles is not None:
            initiation_interval_cycles = integer(initiation_interval_cycles, "initiation_interval_cycles", 2147483647)
        if throughput_clock is not None:
            throughput_clock = string(throughput_clock, "throughput_clock")
        effort = string(effort, "effort", "|".join(EFFORTS))
        language = string(language, "language", r"sv|v2001")
        max_paths = integer(max_paths, "max_paths", 500)
        n = integer(n, "n", MAX_N)
        mem = integer(mem, "mem", MAX_MEM)
        timeout_s = integer(timeout_s, "timeout_s", 604800)
        if type(require_clocks) is not bool:
            raise ValueError("require_clocks must be a boolean")
        return dict(inputs, **self.technology(profile, corner, vt), effort=effort, language=language,
                    require_clocks=require_clocks, max_paths=max_paths, n=n, mem=mem, timeout_s=timeout_s,
                    bsub_args=bsub_args(n, mem), snapshot_root=str(root), label=label,
                    initiation_interval_cycles=initiation_interval_cycles, throughput_clock=throughput_clock)

    def prepare(self, **args):
        return self.freeze(self.plan(**args))

    def freeze(self, plan):
        paths = snapshot_paths(plan)
        source = Path(plan["snapshot_root"])
        excluded = [self.state_dir, self.plans_dir, self.legacy_state_dir, project_lock_path(self.config_path)]
        if source == self.state_dir:
            excluded.extend(path for path in source.iterdir() if re.fullmatch(JOB_ID_PATTERN, path.name))
        self.plans_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        plan_id = uuid.uuid4().hex
        target = self.plans_dir / plan_id
        with tempfile.TemporaryDirectory(dir=str(self.plans_dir)) as temp:
            stage = Path(temp) / "snapshot"
            stage.mkdir(mode=0o700)
            workspace = stage / "workspace"
            skipped = capture_project(source, workspace, excluded)
            for key in PATH_LISTS:
                for path in paths[key]:
                    if not (workspace / path).exists():
                        raise ValueError("Input omitted from project snapshot: " + path)
            manifest = dict(files=tree_manifest(workspace), skipped_external_links=skipped)
            write_json(stage / "manifest.json", manifest)
            for filename in ("synth.tcl", "launch_genus.sh"):
                shutil.copyfile(str(PACKAGE / filename), str(stage / filename))
            record = dict(plan, plan_id=plan_id, snapshot_paths=paths,
                          input_sha256=sha256_file(stage / "manifest.json"),
                          input_file_count=sum("directory" not in entry for entry in manifest["files"].values()),
                          project_environment=project_environment(workspace, source, paths),
                          library_sha256=library_fingerprints(plan["lib_files"]),
                          source_sdc_sha256=[sha256_file(workspace / path) for path in paths["sdc"]],
                          flow_sha256=sha256_file(stage / "synth.tcl"),
                          launcher_sha256=sha256_file(stage / "launch_genus.sh"),
                          module_init=self.config["module_init"], module_paths=self.config["module_paths"])
            write_json(stage / "plan.json", record)
            stage.rename(target)
        return dict(record, snapshot_dir=str(target / "workspace"), skipped_external_links=skipped)

    def load_plan(self, plan_id):
        if not re.fullmatch(PLAN_ID_PATTERN, plan_id):
            raise ValueError("Invalid plan_id")
        folder = self.plans_dir / plan_id
        if not job_file(folder, "plan.json"):
            raise ValueError("Unknown Genus plan: " + plan_id)
        return read_json(folder / "plan.json")

    def stage_plan(self, job, record):
        frozen = self.plans_dir / record["plan_id"]
        manifest_path = frozen / "manifest.json"
        if sha256_file(manifest_path) != record["input_sha256"]:
            raise ValueError("Snapshot manifest changed for plan " + record["plan_id"])
        if (sha256_file(frozen / "synth.tcl") != record["flow_sha256"] or
                sha256_file(frozen / "launch_genus.sh") != record["launcher_sha256"]):
            raise ValueError("Frozen Genus scripts changed for plan " + record["plan_id"])
        workspace = job / "workspace"
        shutil.copytree(str(frozen / "workspace"), str(workspace), symlinks=True)
        if tree_manifest(workspace) != read_json(manifest_path)["files"]:
            raise ValueError("Frozen inputs changed for plan " + record["plan_id"])
        paths = record["snapshot_paths"]
        rebase_workspace(workspace, record["snapshot_root"], paths)
        plan = dict(record, source_project_dir=record["project_dir"], project_dir=str(workspace / paths["project_dir"]),
                    workspace_sha256=manifest_digest(workspace))
        for key in PATH_LISTS:
            plan[key] = [str(workspace / path) for path in paths[key]]
        shutil.copyfile(str(manifest_path), str(job / "manifest.json"))
        shutil.copyfile(str(frozen / "launch_genus.sh"), str(job / "launch_genus.sh"))
        (job / "run.tcl").write_text(tcl_script(job, plan, frozen / "synth.tcl"), encoding="utf-8")
        plan["run_tcl_sha256"] = sha256_file(job / "run.tcl")
        write_json(job / "inputs.json", plan)
        return plan

    def check(self):
        missing = missing_commands()
        details = dict(self.list_profiles(), plans=[], tool_versions={}, missing_lsf_commands=missing, ok=not missing)
        for name, settings in self.profiles.items():
            for corner, libraries in settings["corners"].items():
                for vt in list(libraries["std_cell"].get("vt_patterns", {})) or [None]:
                    try:
                        details["plans"].append(self.technology(name, corner, vt))
                    except (ValueError, OSError) as exc:
                        details["plans"].append(dict(profile=name, corner=corner, vt=vt, error=str(exc)))
                        details["ok"] = False
            module = settings["module"]
            if module in details["tool_versions"]:
                continue
            try:
                with tempfile.TemporaryDirectory() as work:
                    command = launch_command(module, self.config["module_init"], self.config["module_paths"], "-version")
                    completed = subprocess.run(command,
                                               cwd=work, env=worker_env(), timeout=60, stdin=subprocess.DEVNULL,
                                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                result = dict(exit_code=completed.returncode, output=completed.stdout.decode("utf-8", "replace").strip())
                details["ok"] = details["ok"] and completed.returncode == 0
            except (OSError, subprocess.TimeoutExpired) as exc:
                result = {"error": str(exc)}
                details["ok"] = False
            details["tool_versions"][module] = result
        return details

    def preflight(self, **args):
        missing = missing_commands()
        issues = []
        if not sys.platform.startswith("linux"):
            issues.append(dict(code="linux_required", detail="Launch the MCP in the Linux LSF client environment."))
        for command in missing:
            issues.append(dict(code="lsf_command_missing", command=command,
                               detail="Load the LSF client environment before starting the MCP."))
        target = self.state_dir
        while not target.exists() and target != target.parent:
            target = target.parent
        if not target.is_dir() or not os.access(str(target), os.W_OK | os.X_OK):
            issues.append(dict(code="state_dir_unwritable", path=str(self.state_dir)))
        plan = None
        if args:
            missing_inputs = {"profile", "top", "sdc"} - args.keys()
            if missing_inputs:
                issues.append(dict(code="design_inputs_missing", fields=sorted(missing_inputs)))
            else:
                try:
                    plan = self.plan(**args)
                    snapshot_paths(plan)
                except (ValueError, OSError) as exc:
                    issues.append(dict(code="invalid_design_inputs", detail=str(exc)))
        return dict(ok=not issues, issues=issues, state_dir=str(self.state_dir), plan=plan,
                    scope="local LSF client and resolved inputs; Genus license checked by running a job")

    def submit(self, plan_id=None, **args):
        if plan_id is not None and args:
            raise ValueError("Use plan_id by itself, or pass the synthesis inputs to create a fresh snapshot")
        missing_inputs = {"profile", "top", "sdc"} - args.keys()
        if plan_id is None and missing_inputs:
            raise ValueError("Provide plan_id or all required design inputs. Missing: " + ", ".join(sorted(missing_inputs)))
        plan = self.load_plan(plan_id) if plan_id is not None else self.plan(**args)
        if not sys.platform.startswith("linux"):
            raise ValueError("Genus jobs require Linux. Launch this MCP with Linux Python in the local Genus environment.")
        missing = missing_commands()
        if missing:
            raise ValueError("Load the LSF client environment before starting the MCP. Missing: " + ", ".join(missing))
        if plan_id is None:
            plan = self.freeze(plan)
        queue_timeout_s = self.config["queue_timeout_s"]
        submitted_at = time.time()
        timestamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(submitted_at))
        job_id = "{}_{}".format(timestamp, uuid.uuid4().hex)
        job = self.state_dir / job_id
        job.mkdir(mode=0o700, parents=True)
        for folder in ("reports", "outputs"):
            (job / folder).mkdir()
        state = dict(job_id=job_id, submitted_at=submitted_at, **{
            key: plan[key] for key in ("plan_id", "label", "profile", "corner", "vt", "top", "module", "effort",
                                      "max_paths", "n", "mem")
        })
        try:
            plan = self.stage_plan(job, plan)
        except (OSError, ValueError) as exc:
            update(job, state, "failed", reason="snapshot_staging_failed", detail=str(exc))
            return self.status(job_id)
        update(job, state, "queued", deadline=state["submitted_at"] + queue_timeout_s)
        command = [sys.executable, str(Path(__file__).resolve()), "submit", str(job), plan["module_init"],
                   str(self.config["max_parallel"]), str(queue_timeout_s), *plan["module_paths"]]
        try:
            with (job / "worker.log").open("ab") as output:
                worker = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                          env=worker_env(), start_new_session=True)
            threading.Thread(target=worker.wait, daemon=True).start()
        except OSError as exc:
            update(job, state, "failed", reason="worker_launch_failed", detail=str(exc))
        return self.status(job_id)

    def job_dir(self, job_id):
        if not re.fullmatch(JOB_ID_PATTERN, job_id):
            raise ValueError("Invalid job_id")
        job = self.state_dir / job_id
        if job_file(job, "status.json"):
            return job
        legacy = self.legacy_state_dir
        if legacy is not None and len(job_id) == 32 and job_file(legacy / job_id, "status.json"):
            return legacy / job_id
        raise ValueError("Unknown Genus job: " + job_id)

    def status(self, job_id):
        job = self.job_dir(job_id)
        state = recorded_job_state(job)
        if state["state"] != "queued":
            state["stage"] = phase(job)
        state["job_dir"] = str(job)
        state["artifacts"] = {}
        for name, relative in ARTIFACTS.items():
            path = job_file(job, relative)
            if path:
                state["artifacts"][name] = str(path)
        if "summary" in state["artifacts"]:
            state["summary"] = read_json(job / ARTIFACTS["summary"])
        state["design_status"] = state.get("summary", {}).get("quality", {}).get("design_status", "not_evaluated")
        request = cancel_record(job)
        if request:
            state["cancellation"] = request
        diagnostic = job_diagnostic(state)
        if diagnostic:
            state["diagnostic"] = diagnostic
        return state

    def list_jobs(self, limit=20, state=None):
        limit = integer(limit, "limit", 100)
        jobs = {}
        unreadable = []
        for directory in (self.legacy_state_dir, self.state_dir):
            if directory is None or not directory.is_dir():
                continue
            for job in directory.iterdir():
                if re.fullmatch(JOB_ID_PATTERN, job.name) and job_file(job, "status.json"):
                    try:
                        result = recorded_job_state(job)
                    except (OSError, ValueError):
                        unreadable.append(job.name)
                        continue
                    jobs[job.name] = dict(result, job_dir=str(job))
        fields = ("job_id", "plan_id", "label", "state", "reason", "profile", "top", "corner", "vt", "lsf_job_id",
                  "lsf_job_name", "submitted_at", "job_dir")
        filtered = (job for job in jobs.values() if state is None or job["state"] == state)
        sorted_jobs = sorted(filtered, key=lambda job: job.get("submitted_at", 0), reverse=True)
        return {"jobs": [{key: job[key] for key in fields if key in job} for job in sorted_jobs[:limit]],
                "unreadable_job_ids": unreadable[:limit]}

    def recover(self, job_id):
        state = self.status(job_id)
        if state["state"] in {"succeeded", "cancelled"} or (
                state["state"] == "failed" and state.get("reason") != "worker_failed"
                and not state.get("cancellation", {}).get("accepted")):
            return state
        job = Path(state["job_dir"])
        lsf_id = state.get("lsf_job_id")
        if lsf_id:
            lsf_state, exit_code = job_status(job, lsf_id)
            detail = None
        elif state.get("lsf_job_name"):
            lsf_id, lsf_state, exit_code, detail = find_job_by_name(job, state["lsf_job_name"])
        else:
            return dict(state, recovery=dict(scheduler_confirmed=False, detail="No LSF submission recorded yet"))
        state["recovery"] = dict(scheduler_confirmed=lsf_state is not None, detail=detail)
        if lsf_state is None:
            return state
        state = self.status(job_id)
        state.update(lsf_job_id=lsf_id, lsf_state=lsf_state,
                     recovery=dict(scheduler_confirmed=True, detail=None))
        if lsf_state == "EXIT" and state["state"] != "succeeded" and state.get("cancellation", {}).get("accepted"):
            state.update(state="cancelled", reason="user_cancelled", exit_code=exit_code)
            state["diagnostic"] = job_diagnostic(state)
        elif state["state"] not in {"succeeded", "failed", "cancelled"} or state.get("reason") == "worker_failed":
            if lsf_state in {"RUN", "USUSP", "SSUSP"}:
                state.update(state="running", stage=phase(job))
                state.pop("reason", None)
                state.pop("diagnostic", None)
            elif lsf_state in {"PEND", "PSUSP", "WAIT", "PROV"}:
                state["state"] = "queued"
                state.pop("reason", None)
                state.pop("diagnostic", None)
            elif lsf_state in {"DONE", "EXIT"}:
                reason = "lsf_job_failed" if lsf_state == "EXIT" else "lsf_finished_without_result"
                state.update(state="failed", reason=reason, exit_code=exit_code)
                state["diagnostic"] = job_diagnostic(state)
        return state

    def cancel(self, job_id):
        job = self.job_dir(job_id)
        state = self.recover(job_id)
        if state["state"] in {"succeeded", "failed", "cancelled"}:
            return state
        request = cancel_job(job, state.get("lsf_job_id"), retry=True)
        return dict(state, cancellation=request)

    def read_artifact(self, job_id, artifact, offset=None, max_bytes=16384):
        job = self.job_dir(job_id)
        if artifact not in ARTIFACTS:
            raise ValueError("Unknown artifact: " + artifact)
        path = job_file(job, ARTIFACTS[artifact])
        if path is None:
            return {"job_id": job_id, "artifact": artifact, "available": False}
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(str(path), flags), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Artifact must be a regular file")
            size = stream.seek(0, os.SEEK_END)
            if offset is None:
                offset = max(0, size - max_bytes) if artifact.endswith("log") else 0
            start = min(size, offset)
            stream.seek(start)
            raw = stream.read(min(max_bytes, size - start))
        return dict(job_id=job_id, artifact=artifact, available=True, offset=start, next_offset=start + len(raw),
                    size_bytes=size, text=raw.decode("utf-8", errors="replace"))

    def compare(self, baseline_job_id, candidate_job_id):
        baseline, candidate = (self.status(job_id) for job_id in (baseline_job_id, candidate_job_id))
        if any(job["state"] != "succeeded" for job in (baseline, candidate)):
            raise ValueError("Comparison requires two successful jobs")
        before, after = baseline["summary"], candidate["summary"]
        basis_keys = before["basis"].keys() | after["basis"].keys()
        differences = sorted(key for key in basis_keys if before["basis"].get(key) != after["basis"].get(key))
        if not before["basis"]["genus_version"] or not after["basis"]["genus_version"]:
            differences.append("unverified_genus_version")
        deltas = {}
        if not differences:
            for key, value in before["metrics"].items():
                other = after["metrics"].get(key)
                if value is not None and other is not None:
                    deltas[key] = round(other - value, 9)
        return dict(baseline_job_id=baseline_job_id, candidate_job_id=candidate_job_id, comparable=not differences,
                    basis_differences=differences, baseline=before, candidate=after, delta=deltas)

    def compare_experiments(self, job_ids, baseline_job_id=None):
        if not 2 <= len(job_ids) <= 30 or len(set(job_ids)) != len(job_ids):
            raise ValueError("Compare between 2 and 30 distinct job IDs")
        jobs = {job_id: self.status(job_id) for job_id in job_ids}
        baseline_job_id = baseline_job_id or job_ids[0]
        if baseline_job_id not in jobs:
            raise ValueError("baseline_job_id must be included in job_ids")
        baseline_basis = jobs[baseline_job_id].get("summary", {}).get("basis", {})
        rows = [experiment_row(job, baseline_basis) for job in jobs.values()]
        return dict(baseline_job_id=baseline_job_id, rows=rows, markdown=experiment_markdown(rows, baseline_job_id),
                    throughput_basis="target clock frequency / supplied initiation interval")


def summarize(job, plan, basis):
    metrics = dict(line.split("\t", 1) for line in (job / "metrics.tsv").read_text(encoding="utf-8").splitlines()
                   if "\t" in line)
    qor = (job / REQUIRED["qor"]).read_text(encoding="utf-8", errors="replace")
    version = re.search(r"^[ \t]*Generated by:[ \t]*([^\r\n]+)", qor, re.MULTILINE)
    basis["genus_version"] = version.group(1).strip() if version else None
    parsed = {"clock_count": int(metrics["clock_count"])}
    no_paths = []
    unavailable = []
    warnings = []
    for name in TIMING:
        value = metrics.get(name)
        parsed[name + "_worst_slack_ps"] = number(value)
        if value == "no_paths":
            no_paths.append(name)
        elif value == "unavailable":
            unavailable.append(name)
            warnings.append("{} timing unavailable in this Genus synthesis flow".format(name))
        elif parsed[name + "_worst_slack_ps"] is None:
            warnings.append("No numeric slack returned for " + name)
    if not parsed["clock_count"]:
        warnings.append("No clocks after SDC load. See timing_intent.rpt for constraint coverage.")
    setup_slack = parsed["setup_worst_slack_ps"]
    parsed["setup_wns_ps"] = min(0.0, setup_slack) if setup_slack is not None else None
    parsed["setup_tns_ps"] = number(metrics.get("setup_tns")) if setup_slack is not None else None
    if setup_slack is not None and parsed["setup_tns_ps"] is None:
        warnings.append("No numeric design TNS returned. See timing_summary.rpt and qor.rpt.")
    for field, label in (("cell_area", "Cell Area"), ("leaf_instance_count", "Leaf Instance Count")):
        match = re.search(r"^[ \t]*{}(?:[ \t]*:)?[ \t]+(\S+)[ \t]*$".format(label), qor, re.MULTILINE)
        value = number(match.group(1)) if match else None
        parsed[field] = int(value) if field.endswith("count") and value is not None else value
        if value is None:
            warnings.append("QoR metric unavailable: " + field)
    reports = [(job / REQUIRED[name]).read_text(encoding="utf-8", errors="replace")
               for name in ("timing_summary", "timing_intent", "power")]
    quality = quality_summary(metrics, parsed, *reports, TIMING)
    for field in POWER_FIELDS:
        parsed["power_" + field + "_w"] = quality["power"][field + "_w"]
    if not quality["power"]["available"]:
        warnings.append("Structured power unavailable. See power.rpt for the Genus output.")
    provenance = {key: plan.get(key) for key in ("plan_id", "input_sha256", "input_file_count", "source_project_dir")}
    experiment = {key: plan.get(key) for key in ("label", "initiation_interval_cycles", "throughput_clock")}
    return dict(basis=basis, effort=plan["effort"], metrics=parsed, quality=quality, provenance=provenance,
                experiment=experiment, no_constrained_paths=no_paths, unavailable_timing=unavailable, warnings=warnings)


def run_basis(plan):
    conditions = {key: plan[key] for key in ("top", "module", "corner", "language", "defines")}
    conditions["vt"] = plan.get("vt")
    conditions["sdc_sha256"] = plan.get("source_sdc_sha256") or [sha256_file(Path(path)) for path in plan["sdc"]]
    conditions["flow_sha256"] = plan.get("flow_sha256")
    conditions["libraries"] = []
    for filename in plan["lib_files"]:
        path = Path(filename)
        info = path.stat()
        library = dict(path=str(path.resolve()), bytes=info.st_size, modified_ns=info.st_mtime_ns)
        if "library_sha256" in plan:
            library["sha256"] = plan["library_sha256"][filename]
        conditions["libraries"].append(library)
    return conditions


@contextmanager
def acquire_slot(root, limit, deadline, job=None):
    import fcntl

    with ExitStack() as stack:
        slots = [stack.enter_context((root / ".slot-{}".format(i)).open("ab")) for i in range(limit)]
        while time.time() < deadline:
            if job is not None and (job / "cancel.json").is_file():
                raise JobCancelled()
            for slot in slots:
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield
                return
            time.sleep(0.5)
        raise TimeoutError("Genus concurrency slot wait expired")


def run_payload(job, module_init, module_paths):
    """Run on the LSF execution host and persist the result before exiting."""
    started_at = time.time()
    execution = {"started_at": started_at}
    lsf_id = os.environ.get("LSB_JOBID", "")
    if lsf_id.isascii() and lsf_id.isdecimal() and int(lsf_id) > 0:
        execution["lsf_job_id"] = int(lsf_id)
    try:
        plan = read_json(job / "inputs.json")
        write_json(job / "execution.json", dict(execution, state="running", deadline=started_at + plan["timeout_s"]))
        if "workspace_sha256" in plan and manifest_digest(job / "workspace") != plan["workspace_sha256"]:
            write_json(job / "execution.json", dict(execution, state="failed", reason="workspace_changed",
                                                    updated_at=time.time()))
            return 1
        launcher = job_file(job, "launch_genus.sh")
        if "run_tcl_sha256" in plan and (launcher is None or sha256_file(launcher) != plan["launcher_sha256"] or
                                         sha256_file(job / "run.tcl") != plan["run_tcl_sha256"]):
            write_json(job / "execution.json", dict(execution, state="failed", reason="flow_changed",
                                                    updated_at=time.time()))
            return 1
        if "library_sha256" in plan:
            changed = []
            for path, digest in plan["library_sha256"].items():
                try:
                    matches = sha256_file(Path(path)) == digest
                except OSError:
                    matches = False
                if not matches:
                    changed.append(path)
            if changed:
                write_json(job / "execution.json", dict(execution, state="failed", reason="library_changed",
                                                        changed_libraries=changed, updated_at=time.time()))
                return 1
        basis = run_basis(plan)
        command = launch_command(plan["module"], module_init, module_paths, "-files", str(job / "run.tcl"),
                                 "-no_gui", "-batch", "-log", str(job / "genus"), launcher=launcher)
        env = worker_env()
        env.update({key: str(job / "workspace" / relative) for key, relative in plan.get("project_environment", {}).items()})
        with (job / "genus.stdout.log").open("wb") as log:
            process = subprocess.run(command, cwd=str(job), env=env, stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT)
        execution["exit_code"] = process.returncode
        stage = phase(job)
        if process.returncode or stage != "done":
            reason = "module_load_failed" if process.returncode == 20 and stage == "module_load" else "genus_failed"
            execution.update(state="failed", reason=reason)
        else:
            missing = []
            for name, relative in REQUIRED.items():
                path = job_file(job, relative)
                if path is None or path.stat().st_size == 0:
                    missing.append(name)
            if missing:
                execution.update(state="failed", reason="missing_artifacts", missing_artifacts=missing)
            else:
                write_json(job / "summary.json", summarize(job, plan, basis))
                execution["state"] = "succeeded"
    except Exception as exc:
        traceback.print_exc()
        execution.update(state="failed", reason="execution_failed", detail=str(exc))
    write_json(job / "execution.json", dict(execution, updated_at=time.time()))
    return 0 if execution["state"] == "succeeded" else 1


def watch_lsf(job, status, lsf_id, queue_deadline, run_timeout):
    while True:
        execution = execution_status(job) or {}
        if execution.get("state") in {"succeeded", "failed"}:
            lsf_state, _ = job_status(job, lsf_id)
            if lsf_state:
                status["lsf_state"] = lsf_state
            if lsf_state == "EXIT" and execution["state"] == "failed" and cancel_record(job).get("accepted"):
                execution.update(state="cancelled", reason="user_cancelled")
            update(job, status, **dict(execution, lsf_job_id=lsf_id))
            return

        lsf_state, exit_code = job_status(job, lsf_id)
        if lsf_state in {"DONE", "EXIT"}:
            # Allow the execution host's final file to become visible on shared storage.
            time.sleep(2)
            execution = execution_status(job) or {}
            status["lsf_state"] = lsf_state
            if lsf_state == "EXIT" and execution.get("state") != "succeeded" and cancel_record(job).get("accepted"):
                update(job, status, "cancelled", reason="user_cancelled", exit_code=exit_code)
            elif execution.get("state") in {"succeeded", "failed"}:
                update(job, status, **dict(execution, lsf_job_id=lsf_id))
            else:
                reason = "lsf_job_failed" if lsf_state == "EXIT" else "lsf_finished_without_result"
                update(job, status, "failed", reason=reason, exit_code=exit_code)
            return

        if (job / "cancel.json").is_file():
            cancel_job(job, lsf_id)

        started_at = status.get("started_at") or execution.get("started_at")
        if started_at is None and lsf_state in {"RUN", "USUSP", "SSUSP"}:
            started_at = time.time()
        state = "running" if started_at is not None else "queued"
        deadline = queue_deadline if started_at is None else started_at + run_timeout
        if time.time() >= deadline:
            execution = execution_status(job) or {}
            if execution.get("state") in {"succeeded", "failed"}:
                update(job, status, **dict(execution, lsf_job_id=lsf_id))
                return
            accepted, detail = request_cancel(job, lsf_id)
            reason = "lsf_queue_timeout" if state == "queued" else "genus_timeout"
            update(job, status, "timed_out", reason=reason, lsf_cancel_requested=accepted, detail=detail)
            return
        if (lsf_state and lsf_state != status.get("lsf_state")) or state != status["state"]:
            update(job, status, state, deadline=deadline, started_at=started_at,
                   lsf_state=lsf_state or status.get("lsf_state"))
        time.sleep(3)


def run_worker(job, module_init, limit, queue_timeout, module_paths=()):
    status = read_json(job / "status.json")
    queue_deadline = status["submitted_at"] + queue_timeout
    try:
        plan = read_json(job / "inputs.json")
        with acquire_slot(job.parent, limit, queue_deadline, job):
            if (job / "cancel.json").is_file():
                raise JobCancelled()
            name = "genus_mcp_" + job.name
            update(job, status, "queued", deadline=queue_deadline, lsf_job_name=name)
            payload = [sys.executable, str(Path(__file__).resolve()), "execute", str(job), module_init, *module_paths]
            lsf_id, reason, detail = submit_lsf(job, plan, name, payload)
            print("bsub: {}".format(detail), flush=True)
            lsf_state = "SUBMITTED"
            if lsf_id is None and reason == "lsf_submission_unconfirmed":
                lsf_id, recovered_state, _, lookup = find_job_by_name(job, name)
                if lsf_id is not None:
                    lsf_state = recovered_state
                    print("Confirmed LSF job {} by name {}".format(lsf_id, name), flush=True)
                elif lookup:
                    print("bjobs by name: {}".format(lookup), flush=True)
            if lsf_id is None:
                state = "interrupted" if reason == "lsf_submission_unconfirmed" else "failed"
                update(job, status, state, reason=reason, detail=detail)
                return
            update(job, status, "queued", deadline=queue_deadline, lsf_job_id=lsf_id, lsf_state=lsf_state)
            watch_lsf(job, status, lsf_id, queue_deadline, plan["timeout_s"])
    except JobCancelled:
        update(job, status, "cancelled", reason="user_cancelled")
    except TimeoutError as exc:
        update(job, status, "timed_out", reason="queue_timeout", detail=str(exc))
    except Exception as exc:
        traceback.print_exc()
        update(job, status, "failed", reason="worker_failed", detail=str(exc))


if __name__ == "__main__":
    action, location, module_init = sys.argv[1:4]
    if action == "execute":
        sys.exit(run_payload(Path(location), module_init, sys.argv[4:]))
    run_worker(Path(location), module_init, int(sys.argv[4]), int(sys.argv[5]), sys.argv[6:])
