"""EXP-006: matched fixed-rate vs bounded adaptive DPTARA experiments.

The original simulation, synthetic generator, dataset mapping and metrics
are unchanged. Fresh task copies and identical server configurations are
used for each matched pair; no clinical records are exported.
"""
import argparse
import copy
import io
import json
import math
from collections import defaultdict
from contextlib import redirect_stdout
from pathlib import Path
from statistics import mean, stdev

from src.adaptive_resource_allocator import AdaptiveResourceAllocator, AdaptiveTaskExecutor
from src.dataset_task_generator import build_tasks
from src.models.entities import Resource, Task
from src.resource_allocator import ResourceAllocator
from src.resource_manager import ResourceManager
from src.simulator import DPTARASimulator
from src.task_generator import TaskGenerator
from experiments.run_dataset_comparison import fingerprint, resource_signature, summarize_trial, write_csv
from experiments.run_terminal_report import report, MIXED_PROFILES, outcome

CAP = 250.0
MARGIN = 0.001
MODES = ("compressed", "ordered_replay")
VARIANTS = ("fixed", "adaptive")
METRICS = ("completed_tasks", "completion_rate_percent", "deadline_met_rate_percent",
           "deadline_miss_rate_percent", "unallocated_tasks", "unresolved_tasks",
           "average_latency", "average_execution_time", "system_utilization_percent",
           "average_balancing_rate_percent", "total_energy_consumption",
           "energy_per_completed_task_j", "emergency_deadline_met_rate_percent",
           "simulation_clock", "boosted_tasks", "boosted_on_time_tasks",
           "fixed_rate_infeasible_unallocated")


def require(condition, message):
    if not condition:
        raise RuntimeError("EXP-006 validation failed: " + message)


def self_test():
    def task(work=1000, rate=50, deadline=10):
        return Task(task_id=1, size_mb=10, original_priority=1, arrival_time=0,
                    deadline=deadline, task_type="normal", workload_mi=work,
                    cpu_demand_mips=rate)

    def manager(edge=300, cloud=None, load=0):
        rm = ResourceManager()
        rm.register_resource(Resource("E1", "edge", edge, load, edge, 50, 5))
        if cloud is not None:
            rm.register_resource(Resource("C1", "cloud", cloud, 0, cloud, 200, 80))
        return rm

    rm = manager()
    t = task()
    require(ResourceAllocator(rm).allocate_task(t, 0) is None, "fixed infeasible test")
    require(rm.get_resource("E1").current_load == 0, "failed allocation reserved CPU")
    t.status = "pending"
    allocator = AdaptiveResourceAllocator(rm, max_rate=CAP, margin=MARGIN)
    r = allocator.allocate_task(t, 0)
    require(r is not None and t.allocated_load > 50 and t.cpu_demand_mips == 50,
            "adaptive recovery or immutable request")
    AdaptiveTaskExecutor().execute_task(t, r, 0)
    require(t.completion_time <= 10 and t.cpu_demand_mips == 50, "adaptive execution")
    require(math.isclose(t.execution_time, 1000/t.allocated_load), "actual execution rate")
    allocator.release_task(t)
    require(r.current_load == 0, "release actual reserved rate")

    t = task(work=100, rate=50)
    require(allocator.allocate_task(t, 0) is not None and t.allocated_load == 50,
            "fixed feasible task should not be boosted")
    allocator.release_task(t)

    for t, rm, now in ((task(work=3000), manager(), 0),
                       (task(), manager(load=250), 0),
                       (task(), manager(), 11)):
        allocator = AdaptiveResourceAllocator(rm)
        before = rm.get_resource("E1").current_load
        require(allocator.allocate_task(t, now) is None, "infeasible case accepted")
        require(rm.get_resource("E1").current_load == before and t.cpu_demand_mips == 50,
                "rejected case changed request or load")

    rm = manager(edge=80, cloud=300)
    t = task()
    r = AdaptiveResourceAllocator(rm).allocate_task(t, 0)
    require(r is not None and r.resource_type == "cloud", "cloud fallback")
    print("ADAPTIVE ALLOCATION UNIT CHECKS PASSED", flush=True)


def validate_run(sim, base_tasks, result, variant):
    originals = {t.task_id: t for t in base_tasks}
    timeline = defaultdict(list)
    servers = {r.resource_id: r for r in sim.resources}
    boosted, boosted_on_time, intrinsic = 0, 0, 0
    fastest_link = min(r.network_latency_ms for r in servers.values()) / 1000
    for task in sim.tasks:
        base = originals[task.task_id]
        for attr in ("arrival_time", "deadline", "workload_mi", "size_mb",
                     "original_priority", "task_type", "cpu_demand_mips"):
            require(getattr(task, attr) == getattr(base, attr), f"original {attr} changed")
        if task.assigned_resource is None:
            intrinsic += (task.workload_mi / task.cpu_demand_mips + fastest_link > task.deadline)
            require(task.allocated_load is None, "unassigned task has reservation")
            continue
        r = servers[task.assigned_resource]
        rate = task.allocated_load
        require(task.status == "completed", "assigned task not completed")
        require(rate is not None and task.cpu_demand_mips <= rate <= CAP+1e-8,
                "reserved rate outside original/cap bounds")
        require(rate <= r.processing_speed_mips+1e-8, "server rate exceeded")
        require(math.isclose(task.execution_time, task.workload_mi/rate, abs_tol=1e-8),
                "execution time does not use reserved rate")
        require(outcome(task, result["simulation_clock"]) == "on_time", "late assigned task")
        start = task.start_time-r.network_latency_ms/1000
        require(start >= task.arrival_time-1e-8, "reserved before arrival")
        timeline[r.resource_id].extend([(start, rate), (task.completion_time, -rate)])
        if rate > task.cpu_demand_mips+1e-8:
            boosted += 1
            boosted_on_time += outcome(task, result["simulation_clock"]) == "on_time"
    # Independently reconstruct reservation concurrency, allowing near-equal
    # timestamps to coalesce because allocation times are inferred by subtraction.
    for rid, r in servers.items():
        load = 0.0
        events = sorted(timeline[rid])
        i = 0
        while i < len(events):
            at = events[i][0]
            delta = 0.0
            while i < len(events) and events[i][0] - at <= 1e-9:
                delta += events[i][1]
                i += 1
            load += delta
            require(-1e-6 <= load <= r.capacity+1e-6, f"capacity timeline violation {rid}")
        require(abs(load) <= 1e-6 and abs(r.current_load) <= 1e-6, "CPU not fully released")
    if variant == "fixed":
        require(boosted == 0, "fixed mode boosted CPU")
    return {"boosted_tasks": boosted, "boosted_on_time_tasks": boosted_on_time,
            "fixed_rate_infeasible_unallocated": intrinsic}


def execute_pair(workload, mode, seed, duration, kind, meta):
    workload_hash = fingerprint(workload)
    rows, states, expected_signature = [], {}, None
    on_time_latency = {}
    for variant in VARIANTS:
        sim = DPTARASimulator(simulation_duration=duration, arrival_rate=5.0 if kind.startswith("synthetic") else len(workload)/duration,
                              seed=seed, algorithm="DPTARA")
        sim.tasks = copy.deepcopy(workload)
        require(fingerprint(sim.tasks) == workload_hash, "workload copy differs")
        if variant == "adaptive":
            sim.resource_allocator = AdaptiveResourceAllocator(sim.resource_manager,
                load_predictor=sim.load_predictor, max_rate=CAP, margin=MARGIN)
            sim.task_executor = AdaptiveTaskExecutor()
        with redirect_stdout(io.StringIO()):
            result = sim.run()
            report(sim, result)
        extras = validate_run(sim, workload, result, variant)
        signature = resource_signature(sim)
        if expected_signature is None:
            expected_signature = signature
        require(signature == expected_signature, "paired resource settings differ")
        row = summarize_trial(sim, result, meta, mode, workload_hash, "DPTARA")
        row.update(extras)
        row.update({"workload": kind, "variant": variant,
                    "max_adaptive_rate_mips": CAP if variant == "adaptive" else None})
        rows.append(row)
        states[variant] = {t.task_id: outcome(t, result["simulation_clock"]) == "on_time"
                           for t in sim.tasks}
        on_time_latency[variant] = {t.task_id: t.completion_time-t.arrival_time
                                    for t in sim.tasks if states[variant][t.task_id]}
        print(f"{kind:<16} {mode:<14} N={len(workload):>3} seed={seed} {variant:<8} "
              f"done={row['completed_tasks']:>3} ({row['completion_rate_percent']:.2f}%) "
              f"unallocated={row['unallocated_tasks']:>2} boosted={extras['boosted_tasks']:>2} "
              f"latency={row['average_latency']:.4f}s", flush=True)
    require(fingerprint(workload) == workload_hash, "shared original workload changed")
    fixed, adaptive = rows
    common = sorted(set(on_time_latency["fixed"]) & set(on_time_latency["adaptive"]))
    paired = {"workload": kind, "timing": mode, "tasks": len(workload), "seed": seed,
              "workload_sha256": workload_hash,
              "newly_on_time": sum(not states["fixed"][k] and states["adaptive"][k] for k in states["fixed"]),
              "no_longer_on_time": sum(states["fixed"][k] and not states["adaptive"][k] for k in states["fixed"]),
              "common_on_time_tasks": len(common),
              "common_fixed_latency_s": mean(on_time_latency["fixed"][k] for k in common) if common else None,
              "common_adaptive_latency_s": mean(on_time_latency["adaptive"][k] for k in common) if common else None}
    for metric in METRICS:
        a, b = adaptive.get(metric), fixed.get(metric)
        paired[metric + "_delta"] = a-b if a is not None and b is not None else None
    require(paired["newly_on_time"]-paired["no_longer_on_time"] ==
            adaptive["completed_tasks"]-fixed["completed_tasks"], "paired task transition reconciliation")
    return rows, paired


def grouped(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[(row["workload"],row["timing"],row["tasks"],row["variant"])].append(row)
    summary = []
    for (kind, mode, n, variant), group in groups.items():
        out = {"workload": kind, "timing": mode, "tasks": n, "variant": variant, "runs": len(group)}
        for key in METRICS:
            vals = [r[key] for r in group if r[key] is not None]
            out[key+"_mean"] = mean(vals) if vals else None
            out[key+"_sd"] = stdev(vals) if len(vals)>1 else None
        summary.append(out)
    return summary


def plot(summary, output):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    lookup = {(r["workload"],r["timing"],r["tasks"],r["variant"]):r for r in summary}
    groups = sorted({k[:3] for k in lookup})
    fig, axes = plt.subplots(2, 2, figsize=(13, 8), constrained_layout=True)
    labels = [f"{g[0].replace('_',' ')}\n{g[1].replace('_',' ')}\nN={g[2]}" for g in groups]
    for ax, metric, title in zip(axes.flat,
        ("completion_rate_percent","unallocated_tasks","average_latency","energy_per_completed_task_j"),
        ("Completed tasks (%)","Unallocated tasks (count)","Mean latency, completed tasks (s)",
         "Modeled energy per completed task (J)")):
        for j, (variant, color) in enumerate(zip(VARIANTS, ("#7892a4","#087c82"))):
            rr = [lookup[(*g,variant)] for g in groups]
            ax.bar([i+(j-.5)*.36 for i in range(len(groups))],
                   [r[metric+"_mean"] if r[metric+"_mean"] is not None else float("nan") for r in rr],
                   .36, yerr=[r[metric+"_sd"] or 0 for r in rr], capsize=3, color=color, label=variant.title())
        ax.set_xticks(range(len(groups)), labels, fontsize=7)
        ax.set_ylabel(title)
        ax.grid(axis="y", alpha=.2)
        ax.legend()
    fig.suptitle("EXP-006 · Fixed-rate vs bounded adaptive DPTARA\nMeans ± sample SD; modeled energy, not measured power", fontsize=13)
    fig.savefig(output / "EXP-006_Adaptive_Comparison.png", dpi=180)
    plt.close(fig)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset-root", type=Path)
    p.add_argument("--output-dir", type=Path)
    p.add_argument("--task-counts", type=int, nargs="+", default=[100,200])
    p.add_argument("--seeds", type=int, nargs="+", default=[42,43,44])
    p.add_argument("--timing-modes", nargs="+", choices=MODES, default=list(MODES))
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--no-plots", action="store_true")
    args = p.parse_args()
    self_test()
    if args.self_test:
        return
    if args.dataset_root is None or args.output_dir is None:
        p.error("--dataset-root and --output-dir are required unless --self-test")
    if any(n<10 or n%10 for n in args.task_counts):
        p.error("Task counts must be multiples of 10")
    if any(len(set(x))!=len(x) for x in (args.task_counts,args.seeds,args.timing_modes)):
        p.error("Duplicate experiment settings")
    repo = Path(__file__).resolve().parents[1]
    if any(x.resolve().is_relative_to(repo) for x in (args.dataset_root,args.output_dir)):
        p.error("Keep dataset and outputs outside the repository")
    if args.output_dir.exists():
        p.error("Output directory already exists; choose a new one")

    rows, pairs, mappings = [], [], []
    # Re-run the two exact synthetic terminal scenarios at seed 42.
    for kind, profiles in (("synthetic_original",None),("synthetic_mixed",MIXED_PROFILES)):
        workload = TaskGenerator(arrival_rate=5.0,seed=42).generate_tasks(10,task_profiles=profiles)
        r, pair = execute_pair(workload,"poisson",42,10,kind,
                                {"selected_source_records":0,"selected_distinct_patients":0})
        rows.extend(r)
        pairs.append(pair)

    # Match EXP-004 conditions exactly; ordered replay is a sensitivity test.
    for n in args.task_counts:
        for seed in args.seeds:
            base, meta = build_tasks(args.dataset_root,n,seed,20.0)
            mappings.append({"tasks":n,"seed":seed,"mapping":meta})
            for mode in args.timing_modes:
                workload = copy.deepcopy(base)
                if mode == "ordered_replay":
                    for i,t in enumerate(sorted(workload,key=lambda t:t.task_id)):
                        t.arrival_time = round(i*20.0/len(workload),6)
                r, pair = execute_pair(workload,mode,seed,20.0,"dataset",meta)
                rows.extend(r)
                pairs.append(pair)
    summary = grouped(rows)
    args.output_dir.mkdir(parents=True,exist_ok=False)
    write_csv(args.output_dir/"EXP-006_Raw_Trials.csv",rows)
    write_csv(args.output_dir/"EXP-006_Paired_Differences.csv",pairs)
    write_csv(args.output_dir/"EXP-006_Mean_SD_Summary.csv",summary)
    manifest = {"trials":len(rows),"matched_pairs":len(pairs),"cap_mips":CAP,
                "safety_margin_fraction":MARGIN,"task_counts":args.task_counts,"seeds":args.seeds,
                "timing_modes":args.timing_modes,"dataset_window_seconds":20,
                "synthetic_window_seconds":10,"dataset_mappings":mappings,
                "note":"Experimental extension. Fixed policy is unchanged; adaptive policy tries it first.",
                "energy":"Original modeled task energy; no measured power.",
                "latency":"Completed-task average may change because additional tasks complete; common-task latency in paired CSV."}
    with (args.output_dir/"EXP-006_Manifest.json").open("x",encoding="utf-8") as f:
        json.dump(manifest,f,indent=2,allow_nan=False)
    if not args.no_plots:
        plot(summary,args.output_dir)
    for pair in pairs:
        print(f"PAIR {pair['workload']} {pair['timing']} N={pair['tasks']} seed={pair['seed']}: "
              f"newly on time={pair['newly_on_time']}, lost={pair['no_longer_on_time']}")
    print(f"Saved {len(rows)} trials and {len(pairs)} matched pairs to {args.output_dir}")
    print("ADAPTIVE VALIDATION PASSED")


if __name__ == "__main__":
    main()
