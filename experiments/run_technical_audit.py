"""EXP-007: non-invasive energy, forecast and network sensitivity audit.

Use the EXP-006 adaptive variant. The existing energy/forecast equations are
not changed. A second busy-time energy proxy is reported separately, not
substituted for paper-inspired modeled energy. Forecast calls are evaluated
only where their deadline horizon lies within the observed simulation.
"""
import argparse
import bisect
import copy
import io
import json
import math
from collections import defaultdict
from contextlib import redirect_stdout
from pathlib import Path
from statistics import mean

from src.adaptive_resource_allocator import AdaptiveResourceAllocator, AdaptiveTaskExecutor
from src.dataset_task_generator import build_tasks
from src.energy_manager import EnergyManager
from src.models.load_predictor import LoadPredictor
from src.simulator import DPTARASimulator
from experiments.run_dataset_comparison import fingerprint, write_csv
from experiments.run_adaptive_validation import validate_run, CAP, MARGIN
from experiments.run_terminal_report import report, allocation_time


def require(condition, message):
    if not condition:
        raise RuntimeError("EXP-007 validation failed: " + message)


class AuditedEnergy(EnergyManager):
    def __init__(self):
        self.entries = []

    def calculate_energy(self, resource, start_time, end_time):
        actual = super().calculate_energy(resource, start_time, end_time)
        # Direct evaluation using allocation-time resource state.
        eta = resource.current_load / resource.capacity * (1 - resource.downtime_rate)
        expected = resource.power_consumption_w * (end_time - start_time) / eta
        require(math.isclose(actual, expected, rel_tol=1e-10, abs_tol=1e-8),
                "energy equation differs from implementation")
        require(math.isfinite(actual) and actual >= 0, "invalid energy")
        self.entries.append((resource.resource_id, eta, actual))
        return actual


class AuditedPredictor(LoadPredictor):
    def __init__(self, sim):
        super().__init__()
        self.sim = sim
        self.calls = []

    def predict_load(self, resource_id, future_time):
        prediction = super().predict_load(resource_id, future_time)
        now = self.sim.simulation_clock
        current = self.sim.resource_manager.get_resource(resource_id).utilization
        require(0 <= prediction <= 1, "forecast out of bounds")
        require(-1e-9 <= current <= 1+1e-9, "persistence out of bounds")
        self.calls.append((resource_id, now, float(future_time), prediction, current,
                           len(self.history[resource_id])))
        return prediction


class AuditedSimulator(DPTARASimulator):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.trace = defaultdict(list)

    def _dispatch_waiting_tasks(self):
        super()._dispatch_waiting_tasks()
        # Right-continuous post-event utilization, including new reservations.
        for r in self.resources:
            point = (self.simulation_clock, r.utilization)
            if self.trace[r.resource_id] and self.trace[r.resource_id][-1][0] == point[0]:
                self.trace[r.resource_id][-1] = point
            else:
                self.trace[r.resource_id].append(point)


def union_duration(intervals):
    if not intervals:
        return 0.0
    merged = []
    for a, b in sorted(intervals):
        require(b >= a, "invalid energy interval")
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return sum(b-a for a,b in merged)


def energy_summary(sim, energy, results, common):
    tasks = [t for t in sim.tasks if t.status == "completed"]
    require(len(energy.entries) == len(tasks), "energy entry count")
    require(math.isclose(sum(e[2] for e in energy.entries), results["total_energy_consumption"],
                         rel_tol=1e-10, abs_tol=1e-8), "modeled energy total mismatch")
    rows = []
    for r in sim.resources:
        group = [t for t in tasks if t.assigned_resource == r.resource_id]
        entries = [e for e in energy.entries if e[0] == r.resource_id]
        duration = union_duration([(t.start_time,t.completion_time) for t in group])
        # Illustrative fixed busy power, zero idle power; concurrency counted once.
        busy_proxy = duration * r.power_consumption_w
        original = sum(t.energy_consumption for t in group)
        require(len(group) == len(entries), "server energy entry count")
        require(math.isclose(original, sum(x[2] for x in entries), rel_tol=1e-10, abs_tol=1e-8),
                "server task energy mismatch")
        require(duration <= results["simulation_clock"]+1e-8, "busy interval beyond makespan")
        rows.append({**common,"server":r.resource_id,"tier":r.resource_type,
                     "completed":len(group),"configured_power_w":r.power_consumption_w,
                     "busy_execution_seconds":duration,"original_modeled_energy_j":original,
                     "illustrative_busy_energy_j":busy_proxy,
                     "mean_allocation_efficiency":mean(x[1] for x in entries) if entries else None})
    return rows


def forecast_summary(sim, predictor, results, common):
    """Match actual prediction calls to realized utilization at their target.

    Candidate calls are correlated, not independent observations. Forecasts
    whose deadlines exceed the simulated makespan are excluded, not assigned
    an artificial zero target. Compare against current-utilization persistence.
    """
    times = {k:[t for t,u in v] for k,v in sim.trace.items()}
    rows = []
    for rid, now, target, prediction, persistence, history_count in predictor.calls:
        require(target >= now-1e-9, "scheduler predicted at a past deadline")
        if target > results["simulation_clock"]:
            continue
        i = bisect.bisect_right(times[rid],target)-1
        require(i>=0, "forecast target before trace")
        actual = sim.trace[rid][i][1]
        rows.append({**common,"server":rid,"prediction_time_s":now,"target_time_s":target,
                     "horizon_s":target-now,"history_count":history_count,
                     "prediction":prediction,"persistence":persistence,"observed":actual,
                     "prediction_abs_error":abs(prediction-actual),
                     "persistence_abs_error":abs(persistence-actual),
                     "prediction_sq_error":(prediction-actual)**2,
                     "persistence_sq_error":(persistence-actual)**2})
    return rows


def summary_errors(rows):
    return {
        "forecast_mae_percentage_points":100*mean(r["prediction_abs_error"] for r in rows) if rows else None,
        "persistence_mae_percentage_points":100*mean(r["persistence_abs_error"] for r in rows) if rows else None,
        "forecast_rmse_percentage_points":100*math.sqrt(mean(r["prediction_sq_error"] for r in rows)) if rows else None,
        "persistence_rmse_percentage_points":100*math.sqrt(mean(r["persistence_sq_error"] for r in rows)) if rows else None,
    }


def run(workload, seed, timing, factor):
    before = fingerprint(workload)
    sim = AuditedSimulator(simulation_duration=20,arrival_rate=len(workload)/20,seed=seed,algorithm="DPTARA")
    predictor = AuditedPredictor(sim)
    energy = AuditedEnergy()
    sim.load_predictor = predictor
    sim.resource_allocator = AdaptiveResourceAllocator(sim.resource_manager,
        load_predictor=predictor,max_rate=CAP,margin=MARGIN)
    sim.task_executor = AdaptiveTaskExecutor(energy_manager=energy)
    sim.tasks = copy.deepcopy(workload)
    with redirect_stdout(io.StringIO()):
        sim.initialize_resources()
        signature = tuple(sorted((r.resource_id,r.resource_type,r.capacity,r.processing_speed_mips,
                                  r.power_consumption_w,r.network_latency_ms,r.downtime_rate)
                                 for r in sim.resources))
        for r in sim.resources:
            r.network_latency_ms *= factor
        result = sim.run()
        report(sim,result)
    extras=validate_run(sim,workload,result,"adaptive")
    require(fingerprint(workload)==before,"input workload mutated")
    common={"timing":timing,"seed":seed,"network_multiplier":factor,"workload_sha256":before}
    e_rows=energy_summary(sim,energy,result,common)
    f_rows=forecast_summary(sim,predictor,result,common)
    done=[t for t in sim.tasks if t.status=="completed"]
    servers={r.resource_id:r for r in sim.resources}
    delays=[servers[t.assigned_resource].network_latency_ms/1000 for t in done]
    waits=[max(0,allocation_time(t,servers)-t.arrival_time) for t in done]
    execution=[t.execution_time for t in done]
    avg_network=mean(delays) if delays else None
    avg_wait=mean(waits) if waits else None
    avg_execution=mean(execution) if execution else None
    if done:
        require(math.isclose(avg_network+avg_wait+avg_execution,result["average_latency"],abs_tol=1e-8),
                "latency decomposition")
    row={**common,"tasks":len(workload),"completed":result["completed_tasks"],
         "completion_percent":result["completion_rate_percent"],"deadline_met_percent":result["deadline_met_rate_percent"],
         "unallocated":result["unallocated_tasks"],"boosted":extras["boosted_tasks"],
         "mean_latency_s":result["average_latency"],"mean_network_s":avg_network,
         "mean_wait_s":avg_wait,"mean_execution_s":avg_execution,
         "reserved_cpu_percent":result["system_utilization_percent"],
         "fairness_percent":result["average_balancing_rate_percent"],
         "model_energy_j":result["total_energy_consumption"],
         "illustrative_busy_energy_j":sum(x["illustrative_busy_energy_j"] for x in e_rows),
         "forecast_calls":len(predictor.calls),"forecasts_evaluable":len(f_rows),
         "forecast_coverage_percent":100*len(f_rows)/len(predictor.calls) if predictor.calls else None,
         **summary_errors(f_rows),"makespan_s":result["simulation_clock"]}
    print(f"{timing:<14} seed={seed} network={factor:g}x "
          f"done={row['completed']}/{len(workload)} latency={row['mean_latency_s']:.4f}s "
          f"network={avg_network:.4f}s forecasts={len(f_rows)}/{len(predictor.calls)}",flush=True)
    return row,e_rows,f_rows,signature


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-root",type=Path,required=True)
    parser.add_argument("--output-dir",type=Path,required=True)
    parser.add_argument("--seeds",type=int,nargs="+",default=[42,43,44])
    args=parser.parse_args()
    if len(set(args.seeds))!=len(args.seeds):
        parser.error("Duplicate seeds")
    repo=Path(__file__).resolve().parents[1]
    if any(x.resolve().is_relative_to(repo) for x in (args.dataset_root,args.output_dir)):
        parser.error("Keep dataset and outputs outside repository")
    if args.output_dir.exists():
        parser.error("Output directory exists; choose a new directory")
    rows,energy,forecasts=[],[],[]
    for seed in args.seeds:
        base,_=build_tasks(args.dataset_root,100,seed,20.0)
        for timing in ("compressed","ordered_replay"):
            workload=copy.deepcopy(base)
            if timing=="ordered_replay":
                for i,t in enumerate(sorted(workload,key=lambda t:t.task_id)):
                    t.arrival_time=round(i*20/len(workload),6)
            signature=None
            for factor in (1.0,10.0):
                row,er,fr,sig=run(workload,seed,timing,factor)
                if signature is None: signature=sig
                require(signature==sig,"resource parameters differ before network multiplier")
                rows.append(row)
                energy.extend(er)
                forecasts.extend(fr)
    groups=[]
    for timing in ("compressed","ordered_replay"):
        for factor in (1.0,10.0):
            runs=[r for r in rows if r["timing"]==timing and r["network_multiplier"]==factor]
            fr=[r for r in forecasts if r["timing"]==timing and r["network_multiplier"]==factor]
            calls=sum(r["forecast_calls"] for r in runs)
            group={"timing":timing,"network_multiplier":factor,"runs":len(runs),
                   "forecast_calls":calls,"forecasts_evaluable":len(fr),
                   "forecast_coverage_percent":100*len(fr)/calls if calls else None,
                   **summary_errors(fr)}
            for key in ("completion_percent","mean_latency_s","mean_network_s","mean_wait_s",
                        "mean_execution_s","model_energy_j","illustrative_busy_energy_j",
                        "reserved_cpu_percent","fairness_percent"):
                vals=[r[key] for r in runs if r[key] is not None]
                group[key+"_mean"]=mean(vals) if vals else None
            groups.append(group)
    args.output_dir.mkdir(parents=True,exist_ok=False)
    write_csv(args.output_dir/"EXP-007_Run_Metrics.csv",rows)
    write_csv(args.output_dir/"EXP-007_Summary.csv",groups)
    write_csv(args.output_dir/"EXP-007_Energy_By_Server.csv",energy)
    if forecasts:
        write_csv(args.output_dir/"EXP-007_Evaluable_Forecasts.csv",forecasts)
    notes={"trials":len(rows),"seeds":args.seeds,"tasks_per_run":100,
           "network":"Multiply configured fixed per-server delay by 10; no bandwidth, packets or two-hop modeling.",
           "energy":"Original allocation-time P/eta × execution duration is verified; illustrative busy proxy counts each server once during union of task execution intervals at configured power, zero idle power, no network energy. Neither is measured.",
           "forecast":"Actual allocation prediction calls at absolute deadlines, scored against realized post-event reserved CPU utilization within observed makespan. Out-of-window predictions excluded. Persistence is current utilization at the prediction call. Errors pooled across correlated candidate calls, not independent samples.",
           "extension":"Adaptive allocator/executor of EXP-006. No base equations changed."}
    with (args.output_dir/"EXP-007_Manifest.json").open("x",encoding="utf-8") as f:
        json.dump(notes,f,indent=2,allow_nan=False)
    print("\nENERGY EQUATION AND LATENCY DECOMPOSITION CHECKS PASSED")
    for g in groups:
        pm=g["forecast_mae_percentage_points"]; bm=g["persistence_mae_percentage_points"]
        fmt=lambda v:f"{v:.3f}" if v is not None else "N/A"
        print(f"{g['timing']:<14} {g['network_multiplier']:g}x: "
              f"completion={g['completion_percent_mean']:.2f}% latency={g['mean_latency_s_mean']:.4f}s "
              f"model energy={g['model_energy_j_mean']:.1f}J busy proxy={g['illustrative_busy_energy_j_mean']:.1f}J "
              f"forecast MAE={fmt(pm)}pp persistence MAE={fmt(bm)}pp "
              f"coverage={fmt(g['forecast_coverage_percent'])}%")
    print(f"Saved {len(rows)} runs to {args.output_dir}")
    print("TECHNICAL AUDIT VALIDATION PASSED")


if __name__=="__main__":
    main()
