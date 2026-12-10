"""Submit Genus jobs to LSF and query them by scheduler job ID."""

import os
import re
import shlex
import shutil
import subprocess
import sys


LSF_COMMANDS = ("bsub", "bjobs", "bkill")
JOB_STATES = {"PEND", "WAIT", "RUN", "PROV", "DONE", "EXIT", "PSUSP", "USUSP", "SSUSP", "UNKWN", "ZOMBI"}


def missing_commands():
    return [command for command in LSF_COMMANDS if not shutil.which(command)]


def bsub_args(n, mem):
    return ["bsub", "-q", "dig", "-n", str(n), "-M", "500GB!",
            "-R", "rusage[mem={}] span[hosts=1]".format(mem)]


def call_lsf(args, job, script=None):
    env = dict(os.environ, LC_ALL="C")
    for name in ("GENUS_MCP_TOKEN", "BSUB_BLOCK", "BSUB_QUIET", "BSUB_QUIET2"):
        env.pop(name, None)
    stdin = {"stdin": subprocess.DEVNULL} if script is None else {"input": script.encode("utf-8")}
    return subprocess.run(args, cwd=str(job), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=15, **stdin)


def submit_lsf(job, plan, name, payload):
    minutes = (plan["timeout_s"] + 59) // 60
    args = plan["bsub_args"] + ["-J", name, "-W", str(minutes), "-o", str(job / "lsf.log")]
    script = "#!/bin/sh\ncd {} || exit 21\nexec {}\n".format(
        shlex.quote(str(job)), " ".join(shlex.quote(arg) for arg in payload))
    try:
        result = call_lsf(args, job, script=script)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, "lsf_submission_unconfirmed", str(exc)
    output = result.stdout.decode("utf-8", errors="replace").strip()
    match = re.search(r"\bJob\s+<([1-9][0-9]*)>\s+(?:is\s+)?submitted\b", output)
    if match:
        return int(match.group(1)), None, output
    reason = "lsf_submission_rejected" if result.returncode else "lsf_submission_unconfirmed"
    return None, reason, output or "bsub did not report a job ID"


def job_status(job, job_id):
    try:
        result = call_lsf(["bjobs", "-a", "-noheader", "-o", "stat exit_code", str(job_id)], job)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("bjobs: {}".format(exc), file=sys.stderr, flush=True)
        return None, None
    output = result.stdout.decode("utf-8", errors="replace")
    for line in output.splitlines() if result.returncode == 0 else ():
        fields = line.split()
        if fields and fields[0] in JOB_STATES:
            code = int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else None
            return fields[0], code
    print("bjobs: {}".format(output.strip()), file=sys.stderr, flush=True)
    return None, None


def find_job_by_name(job, name):
    if name != "genus_mcp_" + job.name:
        raise ValueError("Unexpected LSF job name")
    try:
        result = call_lsf(["bjobs", "-a", "-J", name, "-noheader", "-o", "jobid stat exit_code"], job)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, None, None, str(exc)
    output = result.stdout.decode("utf-8", errors="replace").strip()
    matching = []
    if result.returncode == 0:
        for line in output.splitlines():
            fields = line.split()
            if len(fields) >= 2 and re.fullmatch(r"[1-9][0-9]*", fields[0]) and fields[1] in JOB_STATES:
                code = int(fields[2]) if len(fields) > 2 and fields[2].isdigit() else None
                matching.append((int(fields[0]), fields[1], code))
    if len(matching) == 1:
        return (*matching[0], None)
    return None, None, None, ("Multiple LSF jobs match; inspect the scheduler" if len(matching) > 1 else output)


def request_cancel(job, job_id):
    if type(job_id) is not int or job_id < 1:
        raise ValueError("bkill requires a positive LSF job ID")
    try:
        result = call_lsf(["bkill", str(job_id)], job)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return result.returncode == 0, result.stdout.decode("utf-8", errors="replace").strip()
