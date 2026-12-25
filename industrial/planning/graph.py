"""Render a truthful Graphviz view of persisted execution events."""

from graphviz import Digraph

COLORS = {
    "succeeded": "#CDEFD8",
    "failed": "#F7C6C7",
    "blocked": "#F5D7A6",
    "pending": "#FFF1B8",
    "running": "#B9D9F5",
    "skipped": "#EEEEEE",
    "cancelled": "#F5D7A6",
    "timed_out": "#F5D7A6",
    "clarify": "#F5D7A6",
    "unsupported": "#E8E8E8",
    "no_business_result": "#E8E8E8",
}


def duration(ms):
    if ms is None:
        return "—"
    if ms >= 1000:
        return f"{ms / 1000:,.2f} s"
    return f"{ms:.1f} ms"


def call_status(call):
    if call.get("status"):
        return call["status"]
    payload = call.get("data")
    if isinstance(payload, dict) and payload.get("error"):
        return "failed"
    return "succeeded" if payload is not None else "unconfirmed"


def execution_graph(record, *, dark=False):
    """Return a graph containing only recorded stages, tasks and tool results."""
    palette = (
        {
            key: {
                "#CDEFD8": "#124338",
                "#F7C6C7": "#59282E",
                "#F5D7A6": "#523820",
                "#FFF1B8": "#574215",
                "#B9D9F5": "#173C71",
            }.get(value, "#233247")
            for key, value in COLORS.items()
        }
        if dark
        else COLORS
    )
    graph = Digraph("industrial_execution", format="svg")
    graph.attr(rankdir="TB", bgcolor="transparent", nodesep="0.35", ranksep="0.25")
    graph.attr(
        "node",
        shape="box",
        style="rounded,filled",
        fontname="sans-serif",
        color="#95A9BD",
        fontcolor="#EDF5FF" if dark else "#122B46",
        fontsize="12",
    )
    graph.attr(
        "edge",
        fontcolor="#AFC2DC" if dark else "#3A526E",
        color="#7894B6",
        fontname="sans-serif",
        fontsize="10",
        arrowsize="0.7",
    )
    trace = record.get("trace") or {}
    stages = trace.get("stages", [])
    previous = None
    stage_ids = set()
    for index, stage in enumerate(stages):
        node_id = str(stage.get("id") or f"stage_{index}")
        stage_ids.add(node_id)
        status = stage.get("status", "pending")
        timing = stage.get("elapsed_ms")
        suffix = f"\\n{duration(timing)}" if isinstance(timing, (int, float)) else ""
        graph.node(
            node_id,
            f"{stage.get('label', node_id)}\\n[{status}]{suffix}",
            fillcolor=palette.get(status, palette["skipped"]),
        )
        if previous and not (
            record.get("tasks")
            and previous == "task_fetching"
            and node_id == "aggregation"
        ):
            graph.edge(previous, node_id)
        previous = node_id

    attempts = trace.get("slm_invocation", [])
    invoked = [item for item in attempts if item.get("slm_invoked")]
    for number, measured in enumerate(invoked, 1):
        invocation_id = f"slm_invocation_{number}"
        succeeded = measured.get("generated_tokens") is not None
        status = "succeeded" if succeeded else "unconfirmed"
        timing = []
        for key, label in (("prompt_ms", "prompt"), ("predicted_ms", "generation")):
            value = measured.get(key)
            if isinstance(value, (int, float)):
                timing.append(
                    f"{label} {value:.0f} ms"
                    if value < 1000
                    else f"{label} {duration(value)}"
                )
        suffix = "\\n" + ", ".join(timing) if timing else ""
        graph.node(
            invocation_id,
            f"Qwen SLM invocation\\n[{status}]{suffix}",
            fillcolor=palette.get(status, palette["skipped"]),
        )
        if "route" in stage_ids:
            graph.edge("route", invocation_id)
        if "planner" in stage_ids:
            graph.edge(invocation_id, "planner")

    tasks = record.get("tasks", [])
    if tasks:
        roots = []
        terminals = []
        known = {task["task_id"] for task in tasks}
        for task in tasks:
            tid = task["task_id"]
            node_id = f"task_{tid}"
            timing = task.get("elapsed_ms")
            suffix = (
                f"\\n{duration(timing)}" if isinstance(timing, (int, float)) else ""
            )
            status = task.get("status", "pending")
            graph.node(
                node_id,
                f"Task {tid}: {task['tool']}\\n[{status}]{suffix}",
                fillcolor=palette.get(status, palette["skipped"]),
            )
            deps = [dep for dep in (task.get("dependencies") or []) if dep in known]
            for dep in deps:
                graph.edge(f"task_{dep}", node_id, label="depends on")
            if not deps:
                roots.append(node_id)
            if not any(tid in (other.get("dependencies") or []) for other in tasks):
                terminals.append(
                    f"result_{tid}" if task.get("result") is not None else node_id
                )
            if task.get("result") is not None:
                result_id = f"result_{tid}"
                graph.node(
                    result_id,
                    f"PostgreSQL result\\n[{status}]",
                    fillcolor=palette.get(status, palette["skipped"]),
                )
                graph.edge(node_id, result_id)
        if "task_fetching" in stage_ids:
            for root in roots:
                graph.edge("task_fetching", root)
        if "aggregation" in stage_ids:
            for terminal in terminals:
                graph.edge(terminal, "aggregation")

    all_calls = ([] if tasks else list(trace.get("tool_calls", []))) + list(
        trace.get("pagination_calls", [])
    )
    for index, call in enumerate(all_calls):
        tool_id = f"tool_{index}"
        status = call_status(call)
        label = call.get("tool", "tool")
        elapsed = call.get("elapsed_ms")
        suffix = f"\\n{duration(elapsed)}" if isinstance(elapsed, (int, float)) else ""
        graph.node(
            tool_id,
            f"{label}\\n[{status}]{suffix}",
            fillcolor=palette.get(status, palette["skipped"]),
        )
        if "tool_fetching" in stage_ids:
            graph.edge("tool_fetching", tool_id)
        if call.get("data") is not None:
            result_id = f"call_result_{index}"
            graph.node(
                result_id,
                f"PostgreSQL result\\n[{status}]",
                fillcolor=palette.get(status, palette["skipped"]),
            )
            graph.edge(tool_id, result_id)
            if "aggregation" in stage_ids:
                graph.edge(result_id, "aggregation")

    workflow = trace.get("workflow_dag") or {}
    recorded = {node["id"] for node in workflow.get("nodes", [])}
    for node in workflow.get("nodes", []):
        node_id = f"hamilton_{node['id']}"
        status = node.get("status", "pending")
        graph.node(
            node_id,
            f"Hamilton: {node['label']}\\n[{status}]",
            fillcolor=palette.get(status, palette["skipped"]),
        )
    for source, target in workflow.get("edges", []):
        if source in recorded and target in recorded:
            graph.edge(f"hamilton_{source}", f"hamilton_{target}")

    plan = record.get("validated_plan") or record.get("planner_output") or {}
    if not plan:
        plan = trace.get("validated_plan") or trace.get("planner_output") or {}
    execution_status = record.get("status") or trace.get("final_status") or "unknown"
    if execution_status == "unknown":
        return graph
    empty_execution_plan = (
        isinstance(plan, dict)
        and plan.get("decision") == "execute"
        and not plan.get("tasks")
    )
    technical_ok = execution_status in {
        "succeeded",
        "clarify",
        "unsupported",
        "forbidden",
        "validated",
        "human_review",
        "approval_required",
    }
    technical_status = "succeeded" if technical_ok else execution_status
    graph.node(
        "technical_processing",
        f"Technical processing\n[{technical_status}]",
        fillcolor=palette.get(technical_status, palette["skipped"]),
    )
    if previous:
        graph.edge(previous, "technical_processing")

    if empty_execution_plan:
        business_status = "failed"
        business_label = "Business outcome: no execution\n[empty task plan]"
    else:
        empty_results = False
        for call in trace.get("tool_calls", []):
            payload = call.get("data") or {}
            if isinstance(payload, dict) and "data" in payload:
                payload = payload.get("data")
            if (isinstance(payload, list) and not payload) or (
                isinstance(payload, dict)
                and "records" in payload
                and not payload["records"]
            ):
                empty_results = True
        if execution_status == "succeeded" and empty_results:
            business_status = "no_business_result"
            business_label = "Business outcome: no matching records"
        else:
            business_status, business_label = {
                "succeeded": ("succeeded", "Business outcome: request completed"),
                "clarify": ("clarify", "Business outcome: clarification required"),
                "unsupported": ("unsupported", "Business outcome: unsupported request"),
                "forbidden": ("blocked", "Business outcome: operation rejected"),
                "validated": (
                    "no_business_result",
                    "Business outcome: plan validated only",
                ),
                "human_review": ("blocked", "Business outcome: human review required"),
                "approval_required": (
                    "pending",
                    "Business outcome: operator approval required",
                ),
                "failed": ("failed", "Business outcome: execution failed"),
                "cancelled": ("cancelled", "Business outcome: cancelled"),
                "timed_out": ("timed_out", "Business outcome: timed out"),
            }.get(
                execution_status,
                ("no_business_result", f"Business outcome: {execution_status}"),
            )
    graph.node(
        "business_outcome",
        f"{business_label}\n[{business_status}]",
        fillcolor=palette.get(business_status, palette["skipped"]),
    )
    graph.edge("technical_processing", "business_outcome")
    return graph
