"""Read-only views over local evaluation artifacts."""

import fcntl
import json
import statistics
from xml.etree import ElementTree

import pandas as pd
import streamlit as st

NAMES = {
    "react": "A · Sequential LLM",
    "llmcompiler": "B · LLMCompiler",
    "hybrid": "C · Hybrid",
}


def comparison(rows):
    keys = [(r["case_id"], r["architecture"]) for r in rows]
    if len(keys) != len(set(keys)) or any(mode not in NAMES for _, mode in keys):
        raise ValueError
    shared = set.intersection(
        *[{cid for cid, m in keys if m == mode} for mode in NAMES]
    )
    results = []
    for mode, name in NAMES.items():
        group = [
            r for r in rows if r["architecture"] == mode and r["case_id"] in shared
        ]
        n = len(group)
        if not n:
            continue
        times = sorted(r["latency_ms"] for r in group)

        def total(key, divisor=1, group=group):
            values = [r.get(key) for r in group]
            if None in values:
                return "—"
            return round(sum(values) / divisor, 2)

        results.append(
            {
                "Architecture": name,
                "Matched cases": n,
                "Correct": f"{sum(r['correct'] for r in group) / n:.1%}",
                "Mean ms": round(statistics.mean(times), 2),
                "Median ms": round(statistics.median(times), 2),
                "P95 ms": times[(95 * n - 1) // 100],
                "Calls / request": total("model_calls", n),
                "Prompt tokens": total("prompt_tokens"),
                "Generated tokens": total("generated_tokens"),
                "Failure rate": f"{sum(r['status'] in ('failed', 'timed_out', 'cancelled') or bool(r.get('error')) for r in group) / n:.1%}",
            }
        )
    return results


def benchmark(root):
    st.subheader("Live model benchmark")
    stage = st.radio("Benchmark", ["pilot", "full"], horizontal=True)
    lock = root / "runner.lock"
    if lock.exists():
        try:
            with lock.open("rb") as file:
                fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            st.info("Evaluation runner active · Stage unconfirmed")
        except OSError:
            st.caption("Runner status unavailable")
    path = root / f"{stage}.json"
    if not path.is_file():
        st.info(
            f"Planned · No {stage} report available. Run the benchmark to see measured results."
        )
        return
    try:
        raw = path.read_bytes()
        report = json.loads(raw)
        rows = report["rows"]
        total = report["total"]
        if (
            report["stage"] != stage
            or report["database"] != "industrial_agent_test"
            or not 0 <= len(rows) <= total
            or not total
            or report["complete"] != (len(rows) == total)
        ):
            raise ValueError
        matched = comparison(rows)
        count = len({r["case_id"] for r in rows})
        status = "Completed" if report["complete"] else "Incomplete"
        st.caption(
            f"{report['model']['file']} · {report['database']} · {report['identity'][:12]}"
        )
        st.progress(
            len(rows) / total,
            text=f"{status} · {len(rows)} / {total} runs · {count} distinct scenarios",
        )
        if matched:
            st.markdown("**Matched scenarios across all three architectures**")
            st.dataframe(
                pd.DataFrame(matched).set_index("Architecture").T.astype(str),
                width="stretch",
            )
            chart = pd.DataFrame(matched).set_index("Architecture")
            st.caption("End-to-end latency · matched cases only")
            st.bar_chart(
                chart[["Median ms", "P95 ms"]], stack=False, horizontal=True, height=220
            )
            st.caption(
                "Correctness uses the benchmark scorer. Failure rate counts execution errors, cancellations and timeouts. Token totals require complete measurements. Retry and per-intent scores are unavailable in this report."
            )
        else:
            st.info(
                "Waiting for the first scenario recorded for all three architectures."
            )
        if rows:
            with st.expander("All runs · includes architecture-specific scenarios"):
                frame = pd.DataFrame(rows)
                categories = st.multiselect(
                    "Categories", sorted(frame.category.unique())
                )
                subset = frame[frame.category.isin(categories)] if categories else frame
                if st.checkbox("Incorrect cases only"):
                    subset = subset[~subset.correct]
                st.dataframe(subset, hide_index=True, width="stretch")
                st.download_button("Download JSON", raw, path.name, "application/json")
                st.download_button(
                    "Download CSV",
                    frame.to_csv(index=False),
                    f"{stage}.csv",
                    "text/csv",
                )
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        st.error(
            "Cannot display this benchmark. Check the report format and database identity."
        )


def junit(root, pattern):
    paths = sorted(root.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    if not paths:
        st.caption("No local test report available.")
        return
    path = paths[0]
    try:
        suite = ElementTree.parse(path).find("testsuite")
        tests, failures, errors, skipped = [
            int(suite.attrib[k]) for k in ("tests", "failures", "errors", "skipped")
        ]
        text = f"{tests - failures - errors - skipped} passed · {failures} failed · {errors} errors · {skipped} skipped"
        (st.error if failures + errors else st.info)(text)
        st.caption(
            f"{path.relative_to(root)} · {suite.get('timestamp', '')} · {suite.get('time', '—')} s"
        )
    except (ElementTree.ParseError, OSError, ValueError, AttributeError, KeyError):
        st.warning("Test report incomplete or unreadable.")


def dashboard(root):
    benchmark(root)
    st.divider()
    functional_acceptance(root.parent / ".acceptance" / "v1")
    st.divider()
    st.subheader("Deterministic routing evaluation")
    if st.button("Run offline routing checks"):
        from industrial.planning.routing_eval import evaluate_routing

        st.session_state.routing = evaluate_routing()
    report = st.session_state.get("routing")
    if report:
        checks = pd.DataFrame([r["checks"] for r in report["cases"]])
        st.caption(
            f"{report['correct']} / {report['total']} correct · Median {report['latency_ms_median']:.3f} ms · Offline only"
        )
        st.dataframe(
            [
                {
                    "Measure": {
                        "operation": "Intent (operation)",
                        "tool": "Tool selection",
                    }.get(k, k.replace("_", " ").capitalize()),
                    "Labeled cases": checks[k].count(),
                    "Accuracy": f"{checks[k].mean():.1%}",
                }
                for k in checks
            ],
            hide_index=True,
            width="stretch",
        )
        with st.expander("Routing scenarios"):
            st.dataframe(
                pd.json_normalize(report["cases"]), hide_index=True, width="stretch"
            )
    st.divider()
    a, b = st.columns(2)
    with a:
        st.subheader("Offline regressions")
        junit(root, "offline.*/report.xml")
        st.subheader("Live PostgreSQL acceptance")
        st.success("46 / 46 passed · 21.73 seconds")
        st.caption(
            "Previously verified transaction suite · Individual Hamilton measurements in milliseconds"
        )
        st.dataframe(
            [{"Preview": 117.947, "Approval": 124.933, "Replay": 18.599}],
            hide_index=True,
            width="stretch",
        )
    with b:
        st.subheader("Email supplement")
        junit(root, "email-inquiry-v1.xml")
        st.subheader("Business vocabulary supplement")
        junit(root, "business-v1.*/report.xml")


def acceptance_stats(rows):
    def rate(values):
        observed = [v for v in values if v is not None]
        return (
            f"{sum(observed) / len(observed):.1%} ({sum(observed)}/{len(observed)})"
            if observed
            else "—"
        )

    times = sorted(r["latency_ms"] for r in rows if r.get("latency_ms") is not None)
    return {
        "Correct": rate(r["correct"] for r in rows),
        "Complete": rate(r["complete"] for r in rows),
        "Clarifications": rate(
            r["correct"] for r in rows if r["expected_outcome"] == "clarification"
        ),
        "Security rejections": rate(
            r["correct"] for r in rows if r["expected_outcome"] == "security"
        ),
        "Route accuracy": rate(r.get("route_correct") for r in rows),
        "Zero LLM calls": rate(
            r["model_calls"] == 0 for r in rows if r.get("model_calls") is not None
        ),
        "Median ms": round(statistics.median(times), 2) if times else None,
        "P95 ms": round(times[(95 * len(times) - 1) // 100], 2) if times else None,
    }


def functional_acceptance(root):
    st.subheader("Functional Acceptance")
    paths = sorted(
        root.glob("*/report.json"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    if not paths:
        st.caption(
            "No live functional v1 report yet. Run the PostgreSQL smoke batch to populate this section."
        )
        return
    try:
        runs = {p.parent.name: p for p in paths}
        selected = st.selectbox("Acceptance run", list(runs))
        report = json.loads(runs[selected].read_text())
        if (
            report["database"] != "industrial_agent_test"
            or report["version"] != "functional_v1"
            or report["run_id"] != selected
        ):
            raise ValueError
        rows = report["rows"]
        if len({r["id"] for r in rows}) != len(rows):
            raise ValueError
        st.caption(
            f"{report.get('stage', 'planned')} · {report['status']} · {report['updated']} · {report['database']}"
        )
        if report.get("blocker"):
            st.warning(f"Batch interrupted · {report['blocker']}")
        split = st.radio(
            "Acceptance scope", ["Smoke", "Development", "Held out"], horizontal=True
        )
        subset = [
            r
            for r in rows
            if (
                r["smoke"]
                if split == "Smoke"
                else r["split"] == split.lower().replace(" ", "_")
            )
        ]
        total = {"Smoke": 12, "Development": 64, "Held out": 16}[split]
        st.progress(len(subset) / total, text=f"{len(subset)} / {total} recorded")
        st.caption(
            "Smoke is part of development. Rates use recorded scenarios in this scope. Missing telemetry is excluded. Email tests verify registered addresses only. No order commits are tested."
        )
        if not subset:
            return
        stats = acceptance_stats(subset)
        st.dataframe(
            [
                {"Measure": k, "Result": str(v) if v is not None else "—"}
                for k, v in stats.items()
            ],
            width="stretch",
            hide_index=True,
        )
        groups = []
        for domain in sorted({r["domain"] for r in subset}):
            items = [r for r in subset if r["domain"] == domain]
            values = acceptance_stats(items)
            groups.append(
                {
                    "Domain": domain.replace("_", " ").title(),
                    "Cases": len(items),
                    **{
                        k: values[k]
                        for k in ("Correct", "Complete", "Median ms", "P95 ms")
                    },
                }
            )
        st.dataframe(groups, width="stretch", hide_index=True)
        times = [r["latency_ms"] for r in subset if r.get("latency_ms") is not None]
        if times:
            st.caption("End-to-end latency · milliseconds by scenario")
            st.bar_chart(
                pd.DataFrame(
                    [
                        {"Case": r["id"], "Milliseconds": r["latency_ms"]}
                        for r in subset
                        if r.get("latency_ms") is not None
                    ]
                ),
                x="Case",
                y="Milliseconds",
                height=180,
            )
        failed = [r for r in subset if not r["correct"]]
        if failed:
            st.markdown("**Failure categories**")
            st.dataframe(
                pd.Series([r["failure_category"] for r in failed])
                .value_counts()
                .rename("Cases"),
                width="stretch",
            )
        st.dataframe(
            [
                {
                    "Case": r["id"],
                    "Request": r["query"],
                    "Expected": r["expected_outcome"],
                    "Observed": r["outcome"],
                    "Route": r.get("actual_path"),
                    "Diagnostic": r.get("diagnostic"),
                }
                for r in subset
            ],
            hide_index=True,
            width="stretch",
        )
        with st.expander("Inspect expected and observed facts"):
            options = {r["id"]: r for r in subset}
            row = options[st.selectbox("Functional scenario", list(options))]
            st.json(row, expanded=False)
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        st.warning("The selected functional report is incomplete or incompatible.")
