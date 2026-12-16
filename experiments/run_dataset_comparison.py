"""Controlled comparison of the four implemented strategies on MIMIC-derived tasks.

Original linear compression is retained; ordered replay is a separate sensitivity
condition that preserves task order but replaces real interval spacing with uniform
spacing. All strategies receive deep copies of exactly the same tasks per condition.
"""
import argparse
import copy
import csv
import hashlib
import io
import json
import math
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path
from statistics import mean, stdev

from src.dataset_task_generator import build_tasks
from src.simulator import DPTARASimulator
from experiments.run_terminal_report import report, outcome


ALGORITHMS = ("DPTARA", "A-PBRA", "NBIHA", "CORA-GT")
MODES = ("compressed", "ordered_replay")
METRICS = (
    "total_tasks", "completed_tasks", "incomplete_tasks",
    "completion_rate_percent", "deadline_met_rate_percent",
    "deadline_miss_rate_percent", "unresolved_tasks", "unallocated_tasks",
    "average_latency", "average_execution_time",
    "total_energy_consumption", "system_utilization_percent",
    "average_balancing_rate_percent", "simulation_clock",
)
EXTRA_METRICS = ("energy_per_completed_task_j", "emergency_deadline_met_rate_percent",
                 "edge_completed", "cloud_completed", "arrivals_first_quarter_percent")


def fingerprint(tasks):
    return hashlib.sha256(json.dumps([asdict(t) for t in tasks], sort_keys=True,
                                     allow_nan=False).encode()).hexdigest()


def resource_signature(sim):
    return tuple(sorted((r.resource_id, r.resource_type, r.capacity,
                         r.processing_speed_mips, r.network_latency_ms,
                         r.power_consumption_w) for r in sim.resources))


def summarize_trial(sim, result, meta, mode, workload_hash, algorithm):
    if any(key not in result for key in METRICS):
        raise RuntimeError("Unexpected simulator metrics schema.")
    row = {"timing": mode, "tasks": len(sim.tasks), "duration_seconds": sim.simulation_duration,
           "seed": sim.seed, "algorithm": algorithm, "workload_sha256": workload_hash}
    row.update({k: result[k] for k in METRICS})
    row["energy_per_completed_task_j"] = (result["total_energy_consumption"] /
                                         result["completed_tasks"] if result["completed_tasks"] else None)
    emergency = [t for t in sim.tasks if t.task_type == "emergency"]
    row["emergency_deadline_met_rate_percent"] = (
        100 * sum(outcome(t, result["simulation_clock"]) == "on_time" for t in emergency) / len(emergency)
        if emergency else None)
    resource_types = {r.resource_id: r.resource_type for r in sim.resources}
    for tier in ("edge", "cloud"):
        row[tier + "_completed"] = sum(t.status == "completed" and
                                     resource_types.get(t.assigned_resource) == tier for t in sim.tasks)
    row["arrivals_first_quarter_percent"] = 100 * sum(
        t.arrival_time <= sim.simulation_duration / 4 for t in sim.tasks) / len(sim.tasks)
    row["source_records_selected"] = meta["selected_source_records"]
    row["source_patients_selected"] = meta["selected_distinct_patients"]
    return row


def write_csv(path, rows):
    if not rows:
        raise RuntimeError("No comparison rows available.")
    with path.open("x", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def aggregate(rows):
    groups = {}
    for r in rows:
        groups.setdefault((r["timing"], r["tasks"], r["algorithm"]), []).append(r)
    out = []
    for (timing, tasks, algorithm), runs in groups.items():
        row = {"timing": timing, "tasks": tasks, "algorithm": algorithm, "runs": len(runs)}
        for key in METRICS + EXTRA_METRICS:
            vals = [float(r[key]) for r in runs if r[key] is not None]
            row[key + "_mean"] = mean(vals) if vals else None
            row[key + "_sd"] = stdev(vals) if len(vals) > 1 else None
        out.append(row)
    return out


def plots(summary, folder, task_counts, modes):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    labels = ["DPTARA", "A-PBRA*", "NBIHA*", "CORA-GT*"]
    specs = [
        ("completion_rate_percent", "Completion rate (%)", "completion"),
        ("average_latency", "Mean completed-task latency (s)", "latency"),
        ("system_utilization_percent", "Reserved CPU utilization (%)", "utilization"),
        ("energy_per_completed_task_j", "Modeled energy / completed task (J)", "energy"),
    ]
    lookup = {(r["timing"], r["tasks"], r["algorithm"]): r for r in summary}
    for timing in modes:
        fig, axes = plt.subplots(2, 2, figsize=(12, 8), constrained_layout=True)
        for ax, (key, title, name) in zip(axes.flat, specs):
            width = 0.7 / len(task_counts)
            for i, n in enumerate(task_counts):
                rr = [lookup[(timing,n,a)] for a in ALGORITHMS]
                values = [r[key+"_mean"] if r[key+"_mean"] is not None else float("nan") for r in rr]
                errors = [r[key+"_sd"] if r[key+"_sd"] is not None else 0 for r in rr]
                ax.bar([j+(i-(len(task_counts)-1)/2)*width for j in range(4)],
                       values, width, label=f"{n} tasks", yerr=errors, capsize=3)
            ax.set_xticks(range(4), labels)
            ax.set_ylabel(title)
            ax.grid(axis="y", alpha=.25)
            ax.legend(fontsize=8)
        fig.suptitle(f"Dataset-derived workload — {timing.replace('_',' ')}\nMeans and sample SD across seeds; * = adapted comparison strategy", fontsize=13)
        fig.savefig(folder / f"EXP-004_Comparison_{timing}.png", dpi=200)
        plt.close(fig)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset-root", type=Path, required=True)
    p.add_argument("--output-dir", type=Path, required=True)
    p.add_argument("--task-counts", type=int, nargs="+", default=[100, 200])
    p.add_argument("--seeds", type=int, nargs="+", default=[42, 43, 44])
    p.add_argument("--duration", type=float, default=20.0)
    p.add_argument("--timing-modes", nargs="+", choices=MODES, default=list(MODES))
    p.add_argument("--no-plots", action="store_true")
    args = p.parse_args()
    if (not math.isfinite(args.duration) or args.duration <= 0 or
        any(n < 10 or n % 10 for n in args.task_counts)):
        p.error("Use positive duration and task counts that are multiples of 10.")
    if any(len(set(a)) != len(a) for a in (args.task_counts, args.seeds, args.timing_modes)):
        p.error("Duplicate task counts, seeds or timing modes are not allowed.")
    repo = Path(__file__).resolve().parents[1]
    if args.dataset_root.resolve().is_relative_to(repo) or args.output_dir.resolve().is_relative_to(repo):
        p.error("Dataset and outputs must remain outside the public repository.")
    if args.output_dir.exists():
        p.error("Output directory exists; choose a new directory.")
    rows, mapping_log = [], []
    total = len(args.task_counts)*len(args.seeds)*len(args.timing_modes)*len(ALGORITHMS)
    print(f"Running {total} controlled trials. Baselines are experimental adaptations.", flush=True)
    print("Timing conditions: original linear compression and optional ordered replay.", flush=True)
    for n in args.task_counts:
        for seed in args.seeds:
            base_tasks, mapping = build_tasks(args.dataset_root, n, seed, args.duration)
            original_hash = fingerprint(base_tasks)
            for mode in args.timing_modes:
                workload = copy.deepcopy(base_tasks)
                if mode == "ordered_replay":
                    # Generator assigned task IDs in sorted patient-relative observation order.
                    for i, task in enumerate(sorted(workload, key=lambda t: t.task_id)):
                        task.arrival_time = round(i * args.duration / len(workload), 6)
                workload_hash = fingerprint(workload)
                expected_resources = None
                mapping_log.append({"tasks": n, "seed": seed, "timing": mode,
                                    "workload_sha256": workload_hash, "mapping": mapping})
                for algorithm in ALGORITHMS:
                    sim = DPTARASimulator(simulation_duration=args.duration, arrival_rate=n/args.duration,
                                          seed=seed, algorithm=algorithm)
                    sim.tasks = copy.deepcopy(workload)
                    if fingerprint(sim.tasks) != workload_hash:
                        raise RuntimeError("Workload copy differs before run.")
                    with redirect_stdout(io.StringIO()):
                        result = sim.run()
                        report(sim, result)
                    signature = resource_signature(sim)
                    if expected_resources is None:
                        expected_resources = signature
                    elif signature != expected_resources:
                        raise RuntimeError("Resource settings differ across algorithms.")
                    row = summarize_trial(sim, result, mapping, mode, workload_hash, algorithm)
                    rows.append(row)
                    print(f"[{len(rows):>2}/{total}] {mode:<14} N={n:<3} seed={seed} {algorithm:<8} "
                          f"completion={row['completion_rate_percent']:.2f}% "
                          f"latency={row['average_latency']:.4f}s", flush=True)
                if fingerprint(base_tasks) != original_hash or fingerprint(workload) != workload_hash:
                    raise RuntimeError("Shared original task list was mutated.")
    summary = aggregate(rows)
    args.output_dir.mkdir(parents=True, exist_ok=False)
    write_csv(args.output_dir / "EXP-004_Raw_Trials.csv", rows)
    write_csv(args.output_dir / "EXP-004_Mean_SD_Summary.csv", summary)
    with (args.output_dir / "EXP-004_Experiment_Manifest.json").open("x", encoding="utf-8") as f:
        json.dump({"schema_version": 1, "algorithms": ALGORITHMS, "task_counts": args.task_counts,
                   "seeds": args.seeds, "duration_seconds": args.duration, "timing_modes": args.timing_modes,
                   "trials": len(rows), "mapping_runs": mapping_log,
                   "baseline_note": "A-PBRA, NBIHA and CORA-GT are paper-informed adaptations, not exact reproductions.",
                   "timing_note": "Ordered replay replaces interval spacing with evenly spaced arrivals while retaining generator task order.",
                   "energy_note": "Modeled energy; not measured electricity consumption."}, f, indent=2, allow_nan=False)
    if not args.no_plots:
        plots(summary, args.output_dir, args.task_counts, args.timing_modes)
    print(f"Saved {len(rows)} trials and {len(summary)} grouped summaries in {args.output_dir}")
    print("CONTROLLED COMPARISON VALIDATION PASSED")


if __name__ == "__main__":
    main()
