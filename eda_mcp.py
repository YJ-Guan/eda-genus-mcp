#!/usr/bin/env python3
"""Local stdio MCP server for Genus synthesis on LSF."""

import argparse
import json
from pathlib import Path
import re
import sys
import traceback

from genus_config import DEFAULT_MEM, DEFAULT_N, EFFORTS, MAX_MEM, MAX_N
from genus_runner import ARTIFACTS, JOB_ID_PATTERN, PLAN_ID_PATTERN, GenusRunner


PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
VERSION = "0.5.0"
JOB_ID = {"type": "string", "pattern": JOB_ID_PATTERN}
PLAN_ID = {"type": "string", "pattern": PLAN_ID_PATTERN}
STRINGS = {"type": "array", "items": {"type": "string"}}
PLAN = {
    "profile": {"type": "string", "description": "Technology profile name from genus_list_profiles."},
    "top": {"type": "string", "description": "Top-level Verilog or SystemVerilog module."},
    "project_dir": {"type": "string", "description": "Base directory for HDL and SDC. Defaults to the MCP working directory."},
    "snapshot_root": {"type": "string", "description": "Directory containing the design inputs and their project-local dependencies. Defaults to project_dir."},
    "label": {"type": "string", "description": "Optional experiment label, e.g. 200 MHz LVT."},
    "initiation_interval_cycles": {"type": "integer", "minimum": 1, "maximum": 2147483647,
                                   "description": "Measured or specified cycles between operations, for estimated throughput."},
    "throughput_clock": {"type": "string", "description": "Clock name for throughput when the design has multiple clocks."},
    "rtl": dict(STRINGS, description="Ordered HDL paths. Provide either rtl or filelists."),
    "filelists": dict(STRINGS, description="Genus -f filelists. Provide either rtl or filelists."),
    "sdc": dict(STRINGS, description="Ordered SDC files."),
    "include_dirs": dict(STRINGS, description="Verilog include directories."),
    "defines": dict(STRINGS, description="Verilog macro definitions."),
    "language": {"type": "string", "enum": ["sv", "v2001"], "default": "sv"},
    "require_clocks": {"type": "boolean", "default": False},
    "corner": {"type": "string", "description": "Configured corner. Omit to use the profile default."},
    "vt": {"type": "string", "description": "Standard-cell VT configured for the corner, such as SVT or LVT."},
    "effort": {"type": "string", "enum": list(EFFORTS), "default": "medium"},
    "max_paths": {"type": "integer", "minimum": 1, "maximum": 500, "default": 20},
    "n": {"type": "integer", "minimum": 1, "maximum": MAX_N, "default": DEFAULT_N,
          "description": "LSF bsub -n slots on one host. Also sets the Genus CPU limit."},
    "mem": {"type": "integer", "minimum": 1, "maximum": MAX_MEM, "default": DEFAULT_MEM,
            "description": "LSF rusage[mem] reservation in the site's configured units."},
    "timeout_s": {"type": "integer", "minimum": 1, "maximum": 604800, "default": 7200},
}
JOB_INPUTS = ("profile", "top", "sdc")


def tool(name, description, properties, required=(), read_only=True):
    return {
        "name": "genus_" + name,
        "description": description,
        "inputSchema": {
            "type": "object", "properties": properties, "required": list(required),
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": read_only, "idempotentHint": read_only},
    }


TOOLS = {definition["name"]: definition for definition in (
    tool("list_profiles", "List technology profiles, available PVT corners, VT choices and default LSF resources.", {}),
    tool("project_config", "Read, preview or update the project JSON selected by --config. "
         "Validate checks configured library paths, filelists and VT matches without submitting a job. "
         "Update applies a JSON merge patch against the revision from get or validate.", {
        "action": {"type": "string", "enum": ["get", "validate", "update"]},
        "patch": {"type": "object", "description": "Nested keys merge, arrays replace, null removes a key. "
                  "Accepted for validate and required for update."},
        "revision": {"type": "string", "pattern": "^[0-9a-f]{64}$", "description": "Required for update. "
                     "Use the revision returned by get or validate."},
    }, ["action"], read_only=False),
    tool("plan", "Resolve the supplied RTL and SDC, select Liberty files, and preview LSF resources.",
         PLAN, JOB_INPUTS),
    tool("preflight", "Check the local LSF client and, optionally, the planned design inputs and snapshot root.", PLAN),
    tool("prepare", "Freeze project inputs before queueing. Returns a reusable plan_id. Use genus_plan for a preview.",
         PLAN, JOB_INPUTS, read_only=False),
    tool("submit", "Submit to LSF using a saved plan_id alone, or provide design inputs to create a fresh snapshot. "
         "Returns a job ID for genus_status. Use genus_recover before retrying an unconfirmed submission.",
         dict(PLAN, plan_id=PLAN_ID), read_only=False),
    tool("status", "Get synthesis stage, exit status, report paths and timing, area and gate-count metrics. "
         "Use state for execution and design_status for setup and constraint coverage. Read diagnostic on failures.",
         {"job_id": JOB_ID}, ["job_id"]),
    tool("list_jobs", "Find recent MCP jobs with their IDs, plan IDs and last recorded states.", {
        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
        "state": {"type": "string", "enum": ["queued", "running", "succeeded", "failed", "timed_out", "cancelled", "interrupted"]},
    }),
    tool("recover", "Recheck an existing LSF job by its recorded ID or unique scheduler name, without resubmitting.",
         {"job_id": JOB_ID}, ["job_id"]),
    tool("cancel", "Request cancellation of a queued or running Genus job by MCP job ID.",
         {"job_id": JOB_ID}, ["job_id"], read_only=False),
    tool("read_artifact", "Read a named report, netlist, settings file or log. Use next_offset for the next page.", {
        "job_id": JOB_ID,
        "artifact": {"type": "string", "enum": list(ARTIFACTS)},
        "offset": {"type": "integer", "minimum": 0, "description": "Defaults to the log tail or report start."},
        "max_bytes": {"type": "integer", "minimum": 1, "maximum": 65536, "default": 16384},
    }, ["job_id", "artifact"]),
    tool("compare", "Compare two successful jobs. Deltas are candidate minus baseline for matching run conditions.",
         {"baseline_job_id": JOB_ID, "candidate_job_id": JOB_ID}, ["baseline_job_id", "candidate_job_id"]),
    tool("compare_experiments", "Tabulate sweep results across SDC periods, VT and corners, with explicit condition changes.", {
        "job_ids": {"type": "array", "items": JOB_ID, "minItems": 2, "maxItems": 30, "uniqueItems": True},
        "baseline_job_id": JOB_ID,
    }, ["job_ids"]),
)}


def validate_arguments(schema, arguments):
    if not isinstance(arguments, dict):
        raise ValueError("Tool arguments must be an object")
    for name in schema["required"]:
        if name not in arguments:
            raise ValueError("Missing argument: " + name)
    for name, value in arguments.items():
        spec = schema["properties"].get(name)
        if spec is None:
            raise ValueError("Unknown argument: " + name)
        expected = {"string": str, "integer": int, "boolean": bool, "array": list, "object": dict}[spec["type"]]
        if type(value) is not expected:
            raise ValueError("{} has the wrong type (expected {})".format(name, spec["type"]))
        if expected is list and any(type(item) is not str for item in value):
            raise ValueError(name + " must be an array of strings")
        if "enum" in spec and value not in spec["enum"]:
            raise ValueError("Invalid value for " + name)
        if "pattern" in spec and not re.fullmatch(spec["pattern"], value):
            raise ValueError("Invalid format for " + name)
        if ("minimum" in spec and value < spec["minimum"] or
                "maximum" in spec and value > spec["maximum"]):
            raise ValueError("{} is out of range".format(name))


def write_message(message):
    sys.stdout.buffer.write(json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def reply(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def tool_result(output, protocol, is_error=False):
    reply = {
        "content": [{"type": "text", "text": json.dumps(output, ensure_ascii=False)}],
        "isError": is_error,
    }
    if protocol in PROTOCOLS[:2]:
        reply["structuredContent"] = output
    return reply


class McpTools:
    def __init__(self, runner):
        self.handlers = {name: getattr(runner, name[len("genus_"):]) for name in TOOLS}

    def dispatch(self, message, protocol, supported=PROTOCOLS, ready=True):
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error(None, -32600, "Invalid request")
        request_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str):
            return error(None, -32600, "Request method must be a string")
        if "id" not in message:
            return None
        if type(request_id) not in (str, int):
            return error(None, -32600, "Request ID must be a string or an integer")
        params = message.get("params", {})
        if not isinstance(params, dict):
            return error(request_id, -32602, "params must be an object")
        if method == "initialize":
            version = params.get("protocolVersion")
            if not isinstance(version, str):
                return error(request_id, -32602, "protocolVersion must be a string")
            return reply(request_id, {
                "protocolVersion": version if version in supported else supported[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "eda-genus-mcp", "version": VERSION},
            })
        if method == "ping":
            return reply(request_id, {})
        if not ready:
            return error(request_id, -32000, "Complete MCP initialization first")
        if method == "tools/list":
            return reply(request_id, {"tools": list(TOOLS.values())})
        if method == "tools/call":
            return self.call(request_id, params, protocol)
        return error(request_id, -32601, "Unknown method")

    def call(self, request_id, params, protocol):
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOLS:
            return error(request_id, -32602, "Unknown Genus tool")
        arguments = params.get("arguments", {})
        try:
            validate_arguments(TOOLS[name]["inputSchema"], arguments)
            output = self.handlers[name](**arguments)
        except ValueError as exc:
            return reply(request_id, tool_result({"error": str(exc)}, protocol, is_error=True))
        except OSError:
            traceback.print_exc(file=sys.stderr)
            return reply(request_id, tool_result({"error": "File operation failed. See MCP server log."},
                                                 protocol, is_error=True))
        return reply(request_id, tool_result(output, protocol))


def serve_stdio(tools):
    protocol = None
    ready = False
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            write_message(error(None, -32700, "Invalid JSON"))
            continue
        response = tools.dispatch(message, protocol, ready=ready)
        if response is None:
            if message["method"] == "notifications/initialized" and protocol is not None:
                ready = True
            continue
        if isinstance(message, dict) and message.get("method") == "initialize" and "result" in response:
            protocol = response["result"]["protocolVersion"]
            ready = False
        write_message(response)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--check", action="store_true", help="Validate configuration and the selected Genus")
    parser.add_argument("--transport", choices=("stdio",), default="stdio")
    args = parser.parse_args()
    try:
        runner = GenusRunner(args.config)
    except (ValueError, OSError, re.error) as exc:
        parser.exit(2, "EDA MCP configuration error: {}\n".format(exc))
    if args.check:
        details = runner.check()
        print(json.dumps(details, indent=2, ensure_ascii=True))
        return 0 if details["ok"] else 1
    tools = McpTools(runner)
    try:
        serve_stdio(tools)
    except BrokenPipeError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
