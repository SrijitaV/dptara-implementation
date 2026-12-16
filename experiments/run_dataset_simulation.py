"""Run DPTARA on dataset-derived workload and optionally export aggregate JSON.

Run from repository root as python -m experiments.run_dataset_simulation.
Inputs and output location must remain outside the public Git repository.
"""
import argparse
import json
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from src.dataset_task_generator import build_tasks, PROFILE, MI_PER_MB
from src.simulator import DPTARASimulator
from experiments.run_terminal_report import report, outcome, allocation_time


def export_summary(sim, metrics, metadata, algorithm):
    makespan = metrics["simulation_clock"]
    resources = {r.resource_id: r for r in sim.resources}
    states = {t.task_id: outcome(t, makespan) for t in sim.tasks}
    categories = []
    for label in sorted(Counter(t.task_type for t in sim.tasks)):
        tasks = [t for t in sim.tasks if t.task_type == label]
        counts = Counter(states[t.task_id] for t in tasks)
        categories.append({"category": label, "generated": len(tasks),
                           "completed": counts["on_time"] + counts["late"],
                           "on_time": counts["on_time"], "late": counts["late"],
                           "expired": counts["expired"], "unresolved": counts["unresolved"]})
    servers = []
    for rid, r in resources.items():
        assigned = [t for t in sim.tasks if t.assigned_resource == rid]
        completed = [t for t in assigned if t.status == "completed"]
        area = 0.0
        for task in assigned:
            start = allocation_time(task, resources)
            if start is not None:
                end = task.completion_time if task.status == "completed" else makespan
                area += task.allocated_load * max(0.0, end - start)
        servers.append({"server": rid, "type": r.resource_type, "capacity_mips": r.capacity,
                        "assigned": len(assigned), "completed": len(completed),
                        "reserved_cpu_utilization_percent": 100 * area / (r.capacity * makespan) if makespan else 0.0,
                        "modeled_energy_j": sum(t.energy_consumption for t in assigned)})
    return {"schema_version": 1, "workload": "MIMIC-IV Demo v2.2 derived simulated tasks",
            "algorithm": algorithm, "mapping": metadata, "profiles": PROFILE,
            "mi_per_mb_assumption": MI_PER_MB,
            "metrics": metrics, "categories": categories, "servers": servers,
            "limitations": ["Clinical metadata is not a clinical triage diagnosis.",
                            "Computing parameters are modeled; energy is not measured.",
                            "Patient-relative observations are synthetically aligned and compressed.",
                            "Stratified sample proportions are experimental assumptions."]}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset-root", required=True, type=Path)
    p.add_argument("--tasks", type=int, default=100, help="positive multiple of 10")
    p.add_argument("--duration", type=float, default=20.0, help="simulation generation window in seconds")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--details", type=int, default=0)
    p.add_argument("--algorithm", choices=["DPTARA", "A-PBRA", "NBIHA", "CORA-GT"], default="DPTARA")
    p.add_argument("--output", type=Path, help="new aggregate JSON file outside repo")
    args = p.parse_args()
    if args.details < 0:
        p.error("--details must be nonnegative")
    repo = Path(__file__).resolve().parents[1]
    if args.dataset_root.resolve().is_relative_to(repo):
        p.error("Keep the raw dataset outside the Git repository.")
    if args.output:
        if args.output.resolve().is_relative_to(repo):
            p.error("Keep the dataset-derived output outside the Git repository.")
        if args.output.exists():
            p.error("Output already exists; choose a fresh filename.")
        if not args.output.parent.is_dir():
            p.error("Output parent directory does not exist.")
    tasks, mapping = build_tasks(args.dataset_root, args.tasks, args.seed, args.duration)
    print("DATASET MAPPING SUMMARY (aggregate counts only)")
    print("MIMIC-IV clinical database demo v2.2 (local input)")
    for k, value in mapping.items():
        print(f"{k:<52}: {value}")
    print("Source records selected without reuse; model parameters are assumptions.")
    sim = DPTARASimulator(simulation_duration=args.duration, arrival_rate=args.tasks / args.duration,
                          seed=args.seed, algorithm=args.algorithm)
    # Nonempty task list bypasses the original synthetic generator.
    sim.tasks = tasks
    with redirect_stdout(StringIO()):
        results = sim.run()
    if len(sim.tasks) != args.tasks:
        raise RuntimeError("Simulator did not preserve dataset-derived task count.")
    # Reuse verified reporting and reconciliation without overwriting the V1 report.
    output = StringIO()
    with redirect_stdout(output):
        report(sim, results, details=args.details, mixed=False)
    text = output.getvalue().replace(
        "DPTARA SYNTHETIC SIMULATION - DETAILED TERMINAL REPORT",
        f"{args.algorithm} DATASET-DERIVED SIMULATION - DETAILED TERMINAL REPORT")
    for line in text.splitlines():
        if line.startswith("Workload mode"):
            line = "Workload mode                           : MIMIC-IV-derived simulated tasks"
        elif line.startswith("Arrival rate"):
            line = f"Nominal task count / window             : {args.tasks / args.duration:g} tasks/s (not Poisson)"
        print(line)
    summary = export_summary(sim, results, mapping, args.algorithm)
    if args.output:
        with args.output.open("x", encoding="utf-8") as f:
            json.dump(summary, f, indent=2, allow_nan=False)
        print(f"Aggregate JSON saved: {args.output}")
    print("DATASET SIMULATION VALIDATION PASSED")


if __name__ == "__main__":
    main()
