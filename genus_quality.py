"""Decode Genus report evidence into structured, nullable PPA measurements."""

import math
import re


NUMBER = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?"
POWER_FIELDS = ("leakage", "internal", "switching", "total")
POWER_UNITS = {"w": 1, "mw": 1e-3, "uw": 1e-6, "µw": 1e-6, "μw": 1e-6, "nw": 1e-9, "pw": 1e-12}


def number(value):
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) else None


def labeled_count(report, labels):
    matches = re.findall(r"^[ \t]*(?:total[ \t]+)?(?:" + labels + r")[ \t]*[:=][ \t]*([0-9]+)[ \t]*$",
                         report, re.MULTILINE | re.IGNORECASE)
    return int(matches[0]) if len(set(matches)) == 1 else None


def power_summary(report):
    report = report.replace("|", " ")
    unit_match = re.search(r"^[ \t]*Power Unit\s*:?\s*([^\s]+)", report, re.MULTILINE | re.IGNORECASE)
    unit = unit_match.group(1) if unit_match else None
    scale = POWER_UNITS.get(unit.casefold()) if unit else None
    values = {field + "_w": None for field in POWER_FIELDS}
    headers = list(re.finditer(r"\bLeakage\s+Internal\s+Switching\s+Total\b", report, re.IGNORECASE))
    if scale is not None and len(headers) == 1:
        row = r"^[ \t]*Subtotal[ \t]+" + r"[ \t]+".join("(" + NUMBER + ")" for _ in POWER_FIELDS) + r"(?=\s|$)"
        matches = re.findall(row, report[headers[0].end():], re.MULTILINE | re.IGNORECASE)
        if len(matches) == 1:
            for field, raw in zip(POWER_FIELDS, matches[0]):
                value = number(raw)
                values[field + "_w"] = number(value * scale) if value is not None else None
    return dict(values, report_unit=unit, activity_source="tool_default_no_input_activity",
                available=values["total_w"] is not None, artifact="power")


def quality_summary(raw, parsed, timing_summary, timing_intent, power_report, timing_names):
    clocks = []
    for key, value in raw.items():
        if key.startswith("clock:"):
            period = number(value)
            if period is not None and period > 0:
                clocks.append(dict(name=key[6:], period_ps=period, frequency_mhz=number(1e6 / period)))

    paths = {}
    for name in timing_names:
        slack = parsed[name + "_worst_slack_ps"]
        if slack is not None:
            paths[name] = dict(slack_ps=slack, startpoint=raw.get(name + "_startpoint") or None,
                               endpoint=raw.get(name + "_endpoint") or None)

    failing = labeled_count(timing_summary, r"(?:setup[ \t]+)?(?:failing|violating)[ \t]+endpoints")
    unconstrained = labeled_count(timing_intent, r"unconstrained[ \t]+endpoints")
    unconstrained_text = re.search(
        r"No clocks (?:were )?defined|The following[^.\n]*(?:have no clocks?|have no clocked external delays)|"
        r"(?:The following|[1-9][0-9]*)\s+(?:unconstrained|missing clock)",
        timing_intent, flags=re.IGNORECASE)
    if (unconstrained is not None and unconstrained > 0) or unconstrained_text:
        coverage = "incomplete"
    elif unconstrained == 0:
        coverage = "complete"
    else:
        coverage = "unknown"

    slack = parsed["setup_worst_slack_ps"]
    tns = parsed["setup_tns_ps"]
    if (slack is not None and slack < 0) or (tns is not None and tns < 0) or (failing is not None and failing > 0):
        setup = "violated"
    elif slack is None:
        setup = "unavailable"
    else:
        setup = "met"
    if setup == "violated":
        design_status = "violated"
    elif setup == "met" and coverage == "complete":
        design_status = "meets_setup"
    else:
        design_status = "incomplete"

    return dict(design_status=design_status, scope="genus_setup", clocks=clocks, worst_paths=paths,
                setup=dict(status=setup, failing_endpoints=failing, worst_slack_ps=slack,
                           wns_ps=parsed["setup_wns_ps"], tns_ps=tns),
                constraint_coverage=dict(status=coverage, unconstrained_endpoints=unconstrained,
                                         artifact="timing_intent"),
                hold=dict(status="unavailable", artifact="hold"), power=power_summary(power_report))


def experiment_row(job, baseline_basis):
    summary = job.get("summary", {})
    quality = summary.get("quality", {})
    metrics = summary.get("metrics", {})
    basis = summary.get("basis", {})
    changes = sorted(key for key in baseline_basis.keys() | basis.keys()
                     if baseline_basis.get(key) != basis.get(key)) if basis else []
    clocks = quality.get("clocks", [])
    experiment = summary.get("experiment", {})
    interval = experiment.get("initiation_interval_cycles")
    clock_name = experiment.get("throughput_clock")
    if clock_name is None and len(clocks) == 1:
        clock_name = clocks[0]["name"]
    chosen = next((clock for clock in clocks if clock["name"] == clock_name), None)
    period = chosen["period_ps"] if chosen else None
    throughput = chosen["frequency_mhz"] / interval if interval and chosen and chosen["frequency_mhz"] else None
    power = quality.get("power", {})
    return dict(job_id=job["job_id"], plan_id=job.get("plan_id"), label=job.get("label"), state=job["state"],
                design_status=quality.get("design_status", "not_evaluated"), profile=job.get("profile"),
                top=job.get("top"), corner=job.get("corner"), vt=job.get("vt"), effort=job.get("effort"),
                clocks=clocks, period_ps=period, setup_wns_ps=metrics.get("setup_wns_ps"),
                setup_tns_ps=metrics.get("setup_tns_ps"), cell_area=metrics.get("cell_area"),
                power_w=power.get("total_w"), power_activity_source=power.get("activity_source"),
                throughput_clock=clock_name, estimated_mops=throughput, basis_differences=changes,
                input_sha256=summary.get("provenance", {}).get("input_sha256"))


def experiment_markdown(rows, baseline_job_id):
    columns = (("Run", "label"), ("Run status", "state"), ("Corner", "corner"), ("VT", "vt"), ("Clock periods (ps)", "clock_periods"),
               ("Setup", "design_status"), ("WNS (ps)", "setup_wns_ps"), ("TNS (ps)", "setup_tns_ps"),
               ("Cell area", "cell_area"), ("Power (W)", "power_w"), ("Est. Mops/s", "estimated_mops"))
    lines = ["| " + " | ".join(label for label, _ in columns) + " |", "|" + "---|" * len(columns)]
    for row in rows:
        label = row["label"] or row["job_id"]
        if row["job_id"] == baseline_job_id:
            label += " (baseline)"
        periods = ", ".join("{} {}".format(clock["name"], clock["period_ps"]) for clock in row["clocks"])
        row = dict(row, label=label, clock_periods=periods or None)
        cells = []
        for _, key in columns:
            value = row[key]
            cells.append("—" if value is None else " ".join(str(value).splitlines()).replace("|", r"\|"))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)
