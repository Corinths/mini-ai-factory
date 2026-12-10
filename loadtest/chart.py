# /// script
# requires-python = ">=3.12"
# dependencies = ["matplotlib==3.11.2"]
# ///
"""Turn a k6 run (loadtest/chat.js) into the latency/throughput chart.

Run with `make chart`, or directly:

    uv run loadtest/chart.py [--summary loadtest/results/summary.json]
                             [--out docs/images/latency-throughput.png]
                             [--prometheus http://localhost:9090] [--tenant loadtest]

The block at the top of this file is inline script metadata (PEP 723): `uv run`
reads it and runs the script in a throwaway environment with exactly that
matplotlib version. The chart tool's dependency stays out of the workspace
lock, so the gateway's image never carries a plotting library.

The chart has two panels, both with one point per step of the run:

- Left, latency against throughput: p50 and p99 end-to-end latency (from k6)
  and p50 and p99 time to first token (from the gateway's own histogram in
  Prometheus), plotted against the output tokens per second the model
  actually delivered. The curve stays flat while the model keeps up and turns
  upward when requests begin to queue: that knee is the capacity.
- Right, offered against completed requests per second. While the two match,
  the system keeps up; when completed falls below offered, the excess is
  queueing, being dropped, or failing.

Why TTFT comes from Prometheus: k6 receives a streamed answer as one body, so
it can time the first response byte (when the gateway sends its headers) but
not the first token. The gateway timestamps each chunk as it arrives
(ADR-003), so its histogram is the honest TTFT. It is an estimate from bucket
counts, interpolated within buckets (1 s, 2.5 s, 5 s, 10 s, ...), so read it
as "about". If Prometheus cannot be reached, the chart is drawn without it.
Reasoning: docs/adr/005-load-testing-with-k6.md
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import urllib.parse
import urllib.request
from pathlib import Path

TTFT_METRIC = "gen_ai_client_inference_time_to_first_chunk_seconds_bucket"


def step_metric(summary: dict, name: str, step: int) -> dict:
    """One metric's values for one step, or {} if k6 recorded none."""
    metric = summary["metrics"].get(f"{name}{{scenario:step_{step}}}")
    return metric["values"] if metric else {}


def load_steps(summary: dict) -> list[dict]:
    """Per-step numbers from the k6 summary, in the order the steps ran."""
    run = summary["run"]
    duration = run["step_duration_s"]
    steps = []
    for i, offered in enumerate(run["rates"], start=1):
        ok = step_metric(summary, "chat_ok_duration", i)
        steps.append(
            {
                "step": i,
                "offered_rps": offered,
                # Completed answers per second over the step's own duration.
                # Requests that finish in the gap after it still count toward
                # their step, so this is "work the step got done", averaged.
                "completed_rps": ok.get("count", 0) / duration,
                "tokens_per_s": step_metric(summary, "completion_tokens", i).get(
                    "count", 0
                )
                / duration,
                "p50_s": ok["med"] / 1000 if ok else None,
                "p99_s": ok["p(99)"] / 1000 if ok else None,
                "failed_pct": step_metric(summary, "chat_failed", i).get("rate", 0)
                * 100,
                "dropped": step_metric(summary, "dropped_iterations", i).get(
                    "count", 0
                ),
            }
        )
        # Started but neither finished nor dropped: interrupted at the end of
        # the step's gap, so missing from the latency numbers (see chat.js).
        scheduled = round(offered * duration)
        steps[-1]["cut_off"] = max(
            0,
            scheduled
            - step_metric(summary, "iterations", i).get("count", 0)
            - steps[-1]["dropped"],
        )
    return steps


def prometheus_quantile(
    base_url: str, quantile: float, tenant: str, at_s: float, window_s: int
) -> float | None:
    """Gateway TTFT quantile for the `window_s` seconds before `at_s`.

    increase() over exactly the step's window (plus its gap, so slow answers
    that finish late are included) counts only that step's requests. The
    tenant label keeps any other traffic on the stack out of the numbers.
    """
    query = (
        f"histogram_quantile({quantile}, sum by (le) ("
        f'increase({TTFT_METRIC}{{gateway_tenant_id="{tenant}"}}[{window_s}s])))'
    )
    url = f"{base_url}/api/v1/query?" + urllib.parse.urlencode(
        {"query": query, "time": f"{at_s:.3f}"}
    )
    with urllib.request.urlopen(url, timeout=10) as response:  # noqa: S310
        result = json.load(response)["data"]["result"]
    if not result:
        return None
    value = float(result[0]["value"][1])
    return None if math.isnan(value) else value


def add_ttft(steps: list[dict], summary: dict, base_url: str, tenant: str) -> bool:
    """Fill in each step's ttft_p50_s and ttft_p99_s; False if Prometheus is down."""
    run = summary["run"]
    if not run.get("started_at_ms"):
        return False
    window = run["step_duration_s"] + run["step_gap_s"]
    # The gateway pushes metrics every 15 s and Prometheus scrapes the
    # collector every 15 s, so the last requests of a step can take up to
    # ~30 s to be visible. The run's gap covers that for all but the last
    # step; run this script a minute after k6 finishes.
    for step in steps:
        end_s = run["started_at_ms"] / 1000 + step["step"] * window
        try:
            step["ttft_p50_s"] = prometheus_quantile(
                base_url, 0.5, tenant, end_s, window
            )
            step["ttft_p99_s"] = prometheus_quantile(
                base_url, 0.99, tenant, end_s, window
            )
        except OSError as error:
            print(f"Prometheus not reachable ({error}); drawing without TTFT.")
            return False
    return True


def draw(steps: list[dict], summary: dict, out: Path, with_ttft: bool) -> None:
    import matplotlib

    matplotlib.use("Agg")  # Write a file; no window, works without a display.
    import matplotlib.pyplot as plt

    run = summary["run"]
    fig, (left, right) = plt.subplots(1, 2, figsize=(12, 5), layout="constrained")
    mode = "streamed" if run["stream"] else "non-streamed"
    fig.suptitle(
        f"Gateway baseline: {run['model']}, {mode}, max_tokens={run['max_tokens']}, "
        f"{run['step_duration_s']} s per step"
    )

    measured = [s for s in steps if s["p50_s"] is not None]
    x = [s["tokens_per_s"] for s in measured]
    series = [("p50_s", "end-to-end p50", "-o"), ("p99_s", "end-to-end p99", "--o")]
    if with_ttft:
        series += [
            ("ttft_p50_s", "time to first token p50", "-s"),
            ("ttft_p99_s", "time to first token p99", "--s"),
        ]
    for key, label, style in series:
        points = [(xi, s.get(key)) for xi, s in zip(x, measured, strict=True)]
        points = [(xi, yi) for xi, yi in points if yi is not None]
        if points:
            left.plot(*zip(*points, strict=True), style, label=label)
    for s in measured:
        left.annotate(
            f"{s['offered_rps']:g}/s",
            (s["tokens_per_s"], s["p99_s"]),
            textcoords="offset points",
            xytext=(4, 4),
            fontsize=8,
        )
    left.set_xlabel("Output tokens per second delivered")
    left.set_ylabel("Latency (s)")
    left.set_yscale("log")
    left.set_title("Latency against throughput (labels: offered requests/s)")
    left.grid(True, which="both", alpha=0.3)
    left.legend()

    offered = [s["offered_rps"] for s in steps]
    right.plot(
        offered, offered, ":", color="grey", label="keeping up (completed = offered)"
    )
    right.plot(offered, [s["completed_rps"] for s in steps], "-o", label="completed")
    for s in steps:
        if s["failed_pct"] or s["dropped"] or s["cut_off"]:
            right.annotate(
                f"{s['failed_pct']:.0f}% failed, {s['dropped']:.0f} dropped, "
                f"{s['cut_off']:.0f} cut off",
                (s["offered_rps"], s["completed_rps"]),
                textcoords="offset points",
                xytext=(4, -12),
                fontsize=8,
            )
    right.margins(x=0.2)  # Room for the notes beside the last points.
    right.set_xlabel("Offered requests per second")
    right.set_ylabel("Completed requests per second")
    right.set_title("Offered against completed")
    right.grid(True, alpha=0.3)
    right.legend()

    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=120)
    print(f"Chart written to {out}")


def print_table(steps: list[dict]) -> None:
    def fmt(value: float | None, digits: int = 2) -> str:
        return "-" if value is None else f"{value:.{digits}f}"

    print(
        "step offered/s done/s tokens/s  p50 s  p99 s  ttft p50  ttft p99  "
        "failed  cut off"
    )
    for s in steps:
        print(
            f"{s['step']:>4} {s['offered_rps']:>9g} {s['completed_rps']:>6.2f} "
            f"{s['tokens_per_s']:>8.1f} {fmt(s['p50_s']):>6} {fmt(s['p99_s']):>6} "
            f"{fmt(s.get('ttft_p50_s')):>9} {fmt(s.get('ttft_p99_s')):>9} "
            f"{s['failed_pct']:>6.1f}% {s['cut_off']:>8}"
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--summary", type=Path, default=Path("loadtest/results/summary.json")
    )
    parser.add_argument(
        "--out", type=Path, default=Path("docs/images/latency-throughput.png")
    )
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--tenant", default="loadtest")
    parser.add_argument(
        "--no-prometheus", action="store_true", help="skip the TTFT lines"
    )
    args = parser.parse_args(argv)

    if not args.summary.exists():
        print(f"{args.summary} not found. Run `make loadtest` first.", file=sys.stderr)
        return 1
    summary = json.loads(args.summary.read_text())
    steps = load_steps(summary)
    with_ttft = not args.no_prometheus and add_ttft(
        steps, summary, args.prometheus, args.tenant
    )
    print_table(steps)
    draw(steps, summary, args.out, with_ttft)
    return 0


if __name__ == "__main__":
    sys.exit(main())
