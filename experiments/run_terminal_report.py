"""Read-only terminal reporting adapter for the original DPTARA simulator.

Run from the repository root:
    python -m experiments.run_terminal_report
    python -m experiments.run_terminal_report --details 10
    python -m experiments.run_terminal_report --mixed --details 10

This does not change allocation, scheduling, energy or task-generation code.
The optional mixed scenario uses the original generator's profile mechanism.
Its category proportions and priority scores are demonstration assumptions.
"""

import argparse
from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from math import isclose
from statistics import mean

from src.simulator import DPTARASimulator


HIGH_TYPES = {"critical", "high", "priority", "emergency"}
NORMAL_TYPES = {"normal", "routine", "routine_monitoring", "data_aggregation"}
MIXED_PROFILES = [
    {"task_type": "emergency", "original_priority": 2.0, "probability": 0.20},
    {"task_type": "routine_monitoring", "original_priority": 1.0, "probability": 0.60},
    {"task_type": "data_aggregation", "original_priority": 1.0, "probability": 0.20},
]
TOL = 1e-8


def section(title):
    print("\n" + title)
    print("-" * 78)


def item(label, value):
    print(f"{label:<40}: {value}")


def mean_text(values):
    return f"{mean(values):.6f} s" if values else "N/A (no completed tasks)"


def require(condition, message):
    if not condition:
        raise RuntimeError("Terminal report validation failed: " + message)


def outcome(task, makespan):
    deadline = task.arrival_time + task.deadline
    if task.status == "completed":
        require(task.completion_time is not None, f"Missing completion on task {task.task_id}")
        return "on_time" if task.completion_time - deadline <= 1e-9 else "late"
    return "expired" if makespan >= deadline else "unresolved"


def allocation_time(task, resources):
    """Recover allocation time from the original executor's fixed delay."""
    if task.assigned_resource is None or task.start_time is None:
        return None
    return task.start_time - resources[task.assigned_resource].network_latency_ms / 1000.0


def peak_used_resources(tasks, resources, makespan):
    """Maximum simultaneous CPU-reserved servers, counting each server once."""
    changes = {}
    for task in tasks:
        start = allocation_time(task, resources)
        if start is None:
            continue
        end = makespan if task.status != "completed" else task.completion_time
        if end is None or end <= start:
            continue
        rid = task.assigned_resource
        changes.setdefault(start, Counter())[rid] += 1
        changes.setdefault(end, Counter())[rid] -= 1
    active = Counter()
    peaks = Counter()
    for at in sorted(changes):
        active.update(changes[at])
        for kind in ("edge", "cloud", "local"):
            count = sum(n > 0 for rid, n in active.items()
                        if resources[rid].resource_type == kind)
            peaks[kind] = max(peaks[kind], count)
    return peaks


def report(sim, results, details=0, mixed=False):
    tasks = list(sim.tasks)
    resources = {r.resource_id: r for r in sim.resources}
    makespan = results["simulation_clock"]
    require(len({t.task_id for t in tasks}) == len(tasks), "duplicate task IDs")
    require(len(tasks) == results["total_tasks"], "generated count differs")
    for t in tasks:
        require(t.assigned_resource is None or t.assigned_resource in resources,
                f"unknown server on task {t.task_id}")
    states = {t.task_id: outcome(t, makespan) for t in tasks}
    allocated = [t for t in tasks if t.assigned_resource is not None]
    never_allocated = [t for t in tasks if t.assigned_resource is None]
    completed = [t for t in tasks if t.status == "completed"]
    assignment = Counter(resources[t.assigned_resource].resource_type for t in allocated)
    completion = Counter(resources[t.assigned_resource].resource_type for t in completed)
    categories = Counter(str(t.task_type).lower() for t in tasks)
    deadlines = Counter(states.values())

    print("\n" + "=" * 78)
    print("DPTARA SYNTHETIC SIMULATION - DETAILED TERMINAL REPORT")
    print("=" * 78)
    item("Workload mode", "mixed demonstration profiles" if mixed else "original synthetic")
    item("Seed", sim.seed)
    item("Arrival rate", f"{sim.arrival_rate} tasks/s")
    item("Task generation window", f"{sim.simulation_duration:.2f} s")
    item("Simulation makespan", f"{makespan:.4f} s")
    if mixed:
        item("Profile assumptions", "20% emergency, 60% routine, 20% aggregation; scores 2/1/1")

    section("1. TASK GENERATION")
    item("Total generated", len(tasks))
    item("Normal-priority proxy tasks", sum(categories[c] for c in NORMAL_TYPES))
    item("Critical/high-priority proxy tasks", sum(categories[c] for c in HIGH_TYPES))
    item("Other task labels", sum(n for c, n in categories.items() if c not in NORMAL_TYPES | HIGH_TYPES))
    for label in sorted(set(categories) | {"emergency", "routine_monitoring", "data_aggregation"}):
        item(f"Category: {label}", categories[label])

    section("2. TASK ALLOCATION")
    for kind in ("edge", "cloud", "local"):
        item(f"Allocated to {kind}", assignment[kind])
    item("Total allocated", len(allocated))
    item("Never allocated", len(never_allocated))
    item("Final unallocated status", results["unallocated_tasks"])

    section("3. TASK EXECUTION AND DEADLINE PERFORMANCE")
    for kind in ("edge", "cloud", "local"):
        item(f"Completed at {kind}", completion[kind])
    item("Total completed", len(completed))
    item("Incomplete", len(tasks) - len(completed))
    item("Completion rate", f"{results['completion_rate_percent']:.2f}%")
    item("Completed on time", deadlines["on_time"])
    item("Completed late", deadlines["late"])
    item("Expired incomplete", deadlines["expired"])
    item("Unresolved at end", deadlines["unresolved"])
    item("Deadline miss rate", f"{results['deadline_miss_rate_percent']:.2f}%")
    item("Deadline met rate", f"{results['deadline_met_rate_percent']:.2f}%")
    item("Total late-completion violation", f"{results['total_deadline_violation']:.6f} s")

    print("\nBreakdown by original task category:")
    print(f"{'Category':<24}{'Total':>7}{'Done':>7}{'On time':>9}{'Late':>7}{'Expired':>9}{'Open':>7}")
    for category in sorted(categories):
        group = [t for t in tasks if str(t.task_type).lower() == category]
        counts = Counter(states[t.task_id] for t in group)
        print(f"{category:<24}{len(group):>7}{counts['on_time']+counts['late']:>7}"
              f"{counts['on_time']:>9}{counts['late']:>7}{counts['expired']:>9}{counts['unresolved']:>7}")

    section("4. TIMING PERFORMANCE (COMPLETED TASKS ONLY)")
    waits, transfer, execution, latency = [], [], [], []
    for t in completed:
        alloc = allocation_time(t, resources)
        require(alloc is not None, f"missing allocation time for {t.task_id}")
        q = alloc - t.arrival_time
        n = t.start_time - alloc
        e = t.completion_time - t.start_time
        l = t.completion_time - t.arrival_time
        require(q >= -TOL and n >= -TOL and e >= -TOL, f"invalid time order on {t.task_id}")
        require(isclose(e, t.execution_time, abs_tol=TOL), f"execution mismatch on {t.task_id}")
        require(isclose(q+n+e, l, abs_tol=TOL), f"latency decomposition on {t.task_id}")
        waits.append(max(0.0, q))
        transfer.append(n)
        execution.append(e)
        latency.append(l)
    item("Average queue waiting (inferred)", mean_text(waits))
    item("Average network transmission", mean_text(transfer))
    item("Average execution time", mean_text(execution))
    item("Average end-to-end latency", mean_text(latency))
    print("Queue waiting is inferred from execution start minus the configured network delay.")

    section("5. EDGE / CLOUD RESOURCE PERFORMANCE")
    peaks = peak_used_resources(tasks, resources, makespan)
    require(all(r.capacity > 0 for r in resources.values()), "nonpositive CPU capacity")
    resource_stats = []
    for rid, r in resources.items():
        assigned = [t for t in allocated if t.assigned_resource == rid]
        done = [t for t in assigned if t.status == "completed"]
        reserve_area = 0.0
        for t in assigned:
            start = allocation_time(t, resources)
            if start is None:
                continue
            end = t.completion_time if t.status == "completed" else makespan
            require(t.allocated_load is not None, f"missing reserved MIPS for {t.task_id}")
            require(end is not None and end >= start-TOL, f"invalid reservation interval for {t.task_id}")
            reserve_area += t.allocated_load * max(0.0, end - start)
        util = 100.0 * reserve_area / (r.capacity * makespan) if makespan > 0 else 0.0
        require(-TOL <= util <= 100+TOL, f"invalid utilization for {rid}")
        resource_stats.append((r, len(assigned), len(done), reserve_area, util, sum(t.energy_consumption for t in assigned)))

    for kind in ("edge", "cloud", "local"):
        group = [row for row in resource_stats if row[0].resource_type == kind]
        if not group:
            continue
        item(f"{kind.title()} servers initialized", len(group))
        item(f"{kind.title()} servers used during run", sum(row[1] > 0 for row in group))
        item(f"{kind.title()} servers never used", sum(row[1] == 0 for row in group))
        item(f"{kind.title()} servers with work at end", sum(row[0].current_load > TOL for row in group))
        item(f"{kind.title()} peak simultaneous reserved", peaks[kind])
        total_cap = sum(row[0].capacity for row in group)
        util = 100.0 * sum(row[3] for row in group) / (total_cap * makespan) if makespan > 0 else 0.0
        item(f"{kind.title()} reserved CPU utilization", f"{util:.2f}%")

    print("\nPer-server breakdown (full simulation makespan):")
    print(f"{'Server':<9}{'Type':<8}{'MIPS':>8}{'Assigned':>10}{'Done':>8}{'Util %':>9}{'Energy J':>16}")
    for r, a, c, area, u, energy in resource_stats:
        print(f"{r.resource_id:<9}{r.resource_type:<8}{r.capacity:>8.0f}{a:>10}{c:>8}{u:>9.2f}{energy:>16.2f}")
    item("System reserved CPU utilization", f"{results['system_utilization_percent']:.2f}%")
    item("Average load balancing fairness", f"{results['average_balancing_rate_percent']:.2f}%")
    item("Total modeled energy (not measured)", f"{results['total_energy_consumption']:.4f} J")
    print("CPU utilization is reserved MIPS over capacity and simulated time, not hardware monitoring.")

    section("6. DIAGNOSTICS")
    if resources:
        fastest_link = min(r.network_latency_ms for r in resources.values()) / 1000.0
        intrinsic = [t for t in never_allocated
                     if t.workload_mi is not None and t.cpu_demand_mips is not None
                     and t.cpu_demand_mips > 0
                     and t.workload_mi / t.cpu_demand_mips + fastest_link > t.deadline]
        item("Never allocated: fixed-rate infeasible", len(intrinsic))
        item("Other never allocated (cause unverified)", len(never_allocated)-len(intrinsic))
        print("Fixed-rate infeasible means even an empty fastest-link server is too slow at the task's fixed MIPS.")
    else:
        print("No resources initialized; feasibility diagnostic unavailable.")

    require(sum(categories.values()) == len(tasks), "category counts")
    require(len(allocated)+len(never_allocated) == len(tasks), "allocation counts")
    require(sum(assignment.values()) == len(allocated), "allocation tier counts")
    require(sum(completion.values()) == len(completed), "completion tier counts")
    require(sum(deadlines.values()) == len(tasks), "deadline counts")
    require(deadlines["on_time"]+deadlines["late"] == len(completed), "completion/deadline reconciliation")
    for state, result_key in (("on_time","on_time_tasks"), ("late","late_completed_tasks"),
                              ("expired","expired_incomplete_tasks"), ("unresolved","unresolved_tasks")):
        require(deadlines[state] == results[result_key], "deadline metric mismatch: "+state)
    require(len(completed) == results["completed_tasks"], "completion total")
    require(len(tasks)-len(completed) == results["incomplete_tasks"], "incomplete total")
    require(isclose(sum(row[5] for row in resource_stats), results["total_energy_consumption"], abs_tol=TOL),
            "modeled energy totals")
    system_capacity = sum(r.capacity for r in resources.values())
    reconstructed_util = 100.0*sum(row[3] for row in resource_stats)/(system_capacity*makespan) if system_capacity*makespan > 0 else 0.0
    require(isclose(reconstructed_util, results["system_utilization_percent"], abs_tol=TOL),
            "reserved CPU utilization totals")
    if latency:
        require(isclose(mean(latency), results["average_latency"], abs_tol=TOL), "mean latency")
        require(isclose(mean(execution), results["average_execution_time"], abs_tol=TOL), "mean execution")
    print("VALIDATION: category, allocation, completion, deadline, timing, energy and utilization checks PASSED.")

    if details > 0:
        section("7. INDIVIDUAL TASK DETAILS (POST-RUN; LIMITED)")
        print("Times are in seconds; 'P_orig' is initial score, 'P_dyn' is last dynamic score.")
        def fmt(v):
            return f"{v:.4f}" if v is not None else "-"
        for t in sorted(tasks, key=lambda t: t.task_id)[:details]:
            alloc = allocation_time(t, resources)
            wait = alloc-t.arrival_time if alloc is not None else None
            elapsed = t.completion_time-t.arrival_time if t.status == "completed" else None
            print(f"Task {t.task_id} | {t.task_type} | P_orig={fmt(t.original_priority)} | P_dyn={fmt(t.priority)}"
                  f" | server={t.assigned_resource or '-'} | {states[t.task_id]}")
            print(f"  arrival={fmt(t.arrival_time)} deadline_abs={fmt(t.arrival_time+t.deadline)} "
                  f"allocation(inferred)={fmt(alloc)} start={fmt(t.start_time)} finish={fmt(t.completion_time)}")
            print(f"  wait={fmt(wait)} execution={fmt(t.execution_time) if t.status == 'completed' else '-'} "
                  f"latency={fmt(elapsed)} MI={fmt(t.workload_mi)} MIPS={fmt(t.cpu_demand_mips)}")
        item("Task records displayed", min(details, len(tasks)))
    print("\nDETAILED TERMINAL REPORT PASSED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=float, default=10)
    parser.add_argument("--arrival-rate", type=float, default=5.0)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--mixed", action="store_true", help="optional demonstration using existing weighted profiles")
    parser.add_argument("--details", type=int, default=0, help="number of post-run task records to print")
    args = parser.parse_args()
    if args.details < 0:
        parser.error("--details must be nonnegative")
    sim = DPTARASimulator(simulation_duration=args.duration, arrival_rate=args.arrival_rate, seed=args.seed)
    original_output = StringIO()
    try:
        with redirect_stdout(original_output):
            if args.mixed:
                sim.generate_tasks(task_profiles=MIXED_PROFILES)
                if not sim.tasks:
                    raise RuntimeError("No mixed tasks generated; use a longer duration.")
            results = sim.run()
    except Exception:
        print(original_output.getvalue())
        raise
    report(sim, results, details=args.details, mixed=args.mixed)


if __name__ == "__main__":
    main()
