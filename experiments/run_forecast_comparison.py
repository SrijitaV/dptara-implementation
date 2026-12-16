"""EXP-008: compare forecast policies under matched adaptive DPTARA workloads.

Linear = unchanged predictor. Persistence = current reserved utilization.
Damped = blend current utilization and original linear forecast, with
exp(-horizon / observed history span) weight on the linear forecast.
No existing module changes and no parameter fitting on the test data.
"""
import argparse
import copy
import csv
import io
import json
import math
from contextlib import redirect_stdout
from pathlib import Path
from statistics import mean

from src.adaptive_resource_allocator import AdaptiveResourceAllocator, AdaptiveTaskExecutor
from src.dataset_task_generator import build_tasks
from src.models.load_predictor import LoadPredictor
from experiments.run_adaptive_validation import validate_run, CAP, MARGIN
from experiments.run_dataset_comparison import fingerprint, resource_signature, write_csv
from experiments.run_terminal_report import report, outcome
from experiments.run_technical_audit import (
    AuditedSimulator, AuditedEnergy, AuditedPredictor,
    forecast_summary, summary_errors,
)

POLICIES = ("linear", "persistence", "damped")
TIMINGS = ("compressed", "ordered_replay")


def require(condition, message):
    if not condition:
        raise RuntimeError("EXP-008 validation failed: " + message)


class ComparativePredictor(AuditedPredictor):
    def __init__(self, sim, policy):
        super().__init__(sim)
        self.policy = policy
        self.common_calls = {p: [] for p in POLICIES}

    def predict_load(self, resource_id, future_time):
        linear = LoadPredictor.predict_load(self, resource_id, future_time)
        now = self.sim.simulation_clock
        current = self.sim.resource_manager.get_resource(resource_id).utilization
        require(-1e-9 <= current <= 1+1e-9, "current utilization out of bounds")
        current = min(1.0,max(0.0,current))
        history = self.history[resource_id]
        span = history[-1][0]-history[0][0]
        horizon = max(0.0,float(future_time)-now)
        weight = math.exp(-horizon/span) if span > 1e-12 else 0.0
        damped = current + weight*(linear-current)
        values = {"linear":linear,"persistence":current,"damped":damped}
        for p,value in values.items():
            require(0 <= value <= 1, "forecast out of bounds")
            # Shadow scores: all three models at the same calls, regardless of
            # which forecast controls allocation. No future observation used.
            self.common_calls[p].append((resource_id,now,float(future_time),
                                         value,current,len(history)))
        selected=values[self.policy]
        self.calls.append((resource_id,now,float(future_time),
                           selected,current,len(history)))
        return selected


class CallView:
    def __init__(self,calls):
        self.calls=calls


def execute(workload,seed,timing,policy):
    before=fingerprint(workload)
    sim=AuditedSimulator(simulation_duration=20,arrival_rate=len(workload)/20,
                         seed=seed,algorithm="DPTARA")
    predictor=ComparativePredictor(sim,policy)
    energy=AuditedEnergy()
    sim.load_predictor=predictor
    sim.resource_allocator=AdaptiveResourceAllocator(sim.resource_manager,
        load_predictor=predictor,max_rate=CAP,margin=MARGIN)
    sim.task_executor=AdaptiveTaskExecutor(energy_manager=energy)
    sim.tasks=copy.deepcopy(workload)
    require(fingerprint(sim.tasks)==before,"workload copy mismatch")
    with redirect_stdout(io.StringIO()):
        result=sim.run()
        report(sim,result)
    extras=validate_run(sim,workload,result,"adaptive")
    require(fingerprint(workload)==before,"original workload mutated")
    require(math.isclose(sum(e[2] for e in energy.entries),result["total_energy_consumption"],
                         rel_tol=1e-10,abs_tol=1e-8),"energy total")
    done=[t for t in sim.tasks if t.status=="completed"]
    common={"timing":timing,"tasks":len(workload),"seed":seed,"policy":policy,
            "workload_sha256":before}
    row={**common,"completed":result["completed_tasks"],"completion_percent":result["completion_rate_percent"],
         "deadline_met_percent":result["deadline_met_rate_percent"],"unallocated":result["unallocated_tasks"],
         "boosted":extras["boosted_tasks"],"mean_latency_s":result["average_latency"],
         "mean_execution_s":result["average_execution_time"],"reserved_cpu_percent":result["system_utilization_percent"],
         "fairness_percent":result["average_balancing_rate_percent"],"model_energy_j":result["total_energy_consumption"],
         "energy_per_completed_task_j":result["total_energy_consumption"]/len(done) if done else None,
         "makespan_s":result["simulation_clock"]}
    shadow=[]
    for evaluated in POLICIES:
        calls=predictor.common_calls[evaluated]
        require(len(calls)==len(predictor.calls),"shadow call count differs")
        scored=forecast_summary(sim,CallView(calls),result,
                                {**common,"evaluated_predictor":evaluated})
        errors=summary_errors(scored)
        shadow.append({**common,"evaluated_predictor":evaluated,
                       "forecast_calls":len(calls),"evaluable":len(scored),
                       "coverage_percent":100*len(scored)/len(calls) if calls else None,
                       "mae_pp":errors["forecast_mae_percentage_points"],
                       "rmse_pp":errors["forecast_rmse_percentage_points"],
                       "sum_abs_error":sum(x["prediction_abs_error"] for x in scored),
                       "sum_sq_error":sum(x["prediction_sq_error"] for x in scored)})
    require(len({s["evaluable"] for s in shadow})==1,"common forecast points differ")
    selected=next(x for x in shadow if x["evaluated_predictor"]==policy)
    row.update({"forecast_calls":selected["forecast_calls"],"evaluable":selected["evaluable"],
                "coverage_percent":selected["coverage_percent"],"mae_pp":selected["mae_pp"],"rmse_pp":selected["rmse_pp"]})
    fmt=lambda x:f"{x:.3f}" if x is not None else "N/A"
    print(f"{timing:<14} N={len(workload):>3} seed={seed} {policy:<11} "
          f"done={len(done):>3} latency={row['mean_latency_s']:.4f}s "
          f"forecast MAE={fmt(row['mae_pp'])}pp coverage={fmt(row['coverage_percent'])}%",flush=True)
    ontime={t.task_id for t in sim.tasks if outcome(t,result["simulation_clock"])=="on_time"}
    return row,shadow,resource_signature(sim),ontime


def audit_document(summary_path,doc_path):
    """Generate EXP-007 interpretation from the actual previously saved CSV."""
    if doc_path.exists():
        raise FileExistsError(f"Documentation already exists: {doc_path}")
    with summary_path.open(newline="",encoding="utf-8-sig") as f:
        rows=list(csv.DictReader(f))
    require(len(rows)==4,"EXP-007 summary should have four conditions")
    require({(r["timing"],float(r["network_multiplier"])) for r in rows}==
            {(t,x) for t in TIMINGS for x in (1.0,10.0)},"unexpected EXP-007 conditions")
    require(all(int(r["runs"])==3 for r in rows),"expected 3 seeds per audit condition")
    text=["# EXP-007 — Technical model validation","",
          "Execution: 16 December 2026. 12 trials, 100 dataset-derived tasks per trial, adaptive allocation, seeds 42/43/44.",
          "Source: local EXP-007_Summary.csv from Run_20261216_201032.", "",
          "## Results","",
          "| Arrival timing | Delay factor | Completion (%) | Latency (s) | Modeled energy (J) | Illustrative busy-energy proxy (J) | Regression MAE (pp) | Persistence MAE (pp) | Coverage (%) |",
          "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in rows:
        keys=("completion_percent_mean","mean_latency_s_mean","model_energy_j_mean","illustrative_busy_energy_j_mean",
              "forecast_mae_percentage_points","persistence_mae_percentage_points","forecast_coverage_percent")
        vals=[f"{float(r[k]):.3f}" if r[k] else "N/A" for k in keys]
        text.append("| "+ " | ".join([r["timing"],r["network_multiplier"]+"x"]+vals)+" |")
    text+=["","## Interpretation","",
           "- Energy equation and latency decomposition passed implementation-level checks. The original per-task P/efficiency × execution duration is not calibrated against hardware. The illustrative busy-energy proxy counts union of server execution intervals at configured constant power with zero idle power; it is not a measured value or a replacement for the original equation.",
           "- The delay stress test multiplies fixed network delay by ten; it is not a bandwidth, congestion, packet-level or two-hop model.",
           "- Forecast MAE uses actual candidate forecast calls at task deadline horizons and evaluates only targets within observed makespan. Persistence uses current reserved CPU utilization. Coverage and correlated calls limit interpretation; lower MAE alone does not prove better scheduling.",
           "- The remaining forecast deviation from the paper's Eq. 13 is documented. EXP-008 separately evaluates alternative policies. No original code or previous results are overwritten.",""]
    with doc_path.open("x",encoding="utf-8") as f:
        f.write("\n".join(text))
    print(f"EXP-007 documentation saved: {doc_path}")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset-root",type=Path,required=True)
    p.add_argument("--output-dir",type=Path,required=True)
    p.add_argument("--audit-summary",type=Path)
    p.add_argument("--audit-doc",type=Path)
    p.add_argument("--task-counts",type=int,nargs="+",default=[100,200])
    p.add_argument("--seeds",type=int,nargs="+",default=[42,43,44])
    args=p.parse_args()
    if (args.audit_summary is None)!=(args.audit_doc is None):
        p.error("Supply both audit summary and audit doc, or neither")
    if any(n<10 or n%10 for n in args.task_counts):
        p.error("Task counts must be multiples of ten")
    if any(len(set(x))!=len(x) for x in (args.task_counts,args.seeds)):
        p.error("Duplicate experiment settings")
    repo=Path(__file__).resolve().parents[1]
    paths=[args.dataset_root,args.output_dir]+([args.audit_summary,args.audit_doc] if args.audit_doc else [])
    if any(x.resolve().is_relative_to(repo) for x in paths):
        p.error("Keep dataset, outputs and local documentation outside repository")
    if args.output_dir.exists():
        p.error("Output directory already exists")
    if args.audit_doc and args.audit_doc.exists():
        p.error("EXP-007 documentation already exists; use a new filename or omit both doc arguments")
    if args.audit_doc:
        audit_document(args.audit_summary,args.audit_doc)
    rows,shadows,pairs=[],[],[]
    for n in args.task_counts:
        for seed in args.seeds:
            base,_=build_tasks(args.dataset_root,n,seed,20.0)
            for timing in TIMINGS:
                workload=copy.deepcopy(base)
                if timing=="ordered_replay":
                    for i,t in enumerate(sorted(workload,key=lambda t:t.task_id)):
                        t.arrival_time=round(i*20/len(workload),6)
                ref_signature=None
                ref_ontime=None
                for policy in POLICIES:
                    row,shadow,signature,ontime=execute(workload,seed,timing,policy)
                    if ref_signature is None:
                        ref_signature=signature
                        ref_ontime=ontime
                    require(signature==ref_signature,"resource configurations differ")
                    rows.append(row)
                    shadows.extend(shadow)
                    pairs.append({"timing":timing,"tasks":n,"seed":seed,"policy":policy,
                                  "newly_on_time_vs_linear":len(ontime-ref_ontime),
                                  "lost_on_time_vs_linear":len(ref_ontime-ontime)})
    summary=[]
    for n in args.task_counts:
        for timing in TIMINGS:
            for policy in POLICIES:
                group=[r for r in rows if (r["tasks"],r["timing"],r["policy"])==(n,timing,policy)]
                scored=[s for s in shadows if (s["tasks"],s["timing"],s["policy"],s["evaluated_predictor"])==(n,timing,policy,policy)]
                evaluable=sum(s["evaluable"] for s in scored)
                calls=sum(s["forecast_calls"] for s in scored)
                row={"tasks":n,"timing":timing,"policy":policy,"runs":len(group),
                     "forecast_calls":calls,"evaluable":evaluable,"coverage_percent":100*evaluable/calls if calls else None,
                     "pooled_mae_pp":100*sum(s["sum_abs_error"] for s in scored)/evaluable if evaluable else None,
                     "pooled_rmse_pp":100*math.sqrt(sum(s["sum_sq_error"] for s in scored)/evaluable) if evaluable else None}
                for k in ("completion_percent","deadline_met_percent","unallocated","mean_latency_s","reserved_cpu_percent",
                          "fairness_percent","model_energy_j","energy_per_completed_task_j"):
                    valid=[r[k] for r in group if r[k] is not None]
                    row[k+"_mean"]=mean(valid) if valid else None
                pg=[r for r in pairs if (r["tasks"],r["timing"],r["policy"])==(n,timing,policy)]
                row["newly_on_time_vs_linear"]=sum(r["newly_on_time_vs_linear"] for r in pg)
                row["lost_on_time_vs_linear"]=sum(r["lost_on_time_vs_linear"] for r in pg)
                summary.append(row)
    # Aggregate shadow policy scores on the same linear-controlled trajectories.
    common_scores=[]
    for evaluated in POLICIES:
        ss=[s for s in shadows if s["policy"]=="linear" and s["evaluated_predictor"]==evaluated]
        n=sum(s["evaluable"] for s in ss)
        common_scores.append({"evaluated_predictor":evaluated,"controller":"linear","evaluable":n,
                              "pooled_mae_pp":100*sum(s["sum_abs_error"] for s in ss)/n if n else None,
                              "pooled_rmse_pp":100*math.sqrt(sum(s["sum_sq_error"] for s in ss)/n) if n else None})
    require(len({x["evaluable"] for x in common_scores})==1,"common score counts mismatch")
    args.output_dir.mkdir(parents=True,exist_ok=False)
    for name,data in (("Raw_Trials",rows),("Summary",summary),("Shadow_Forecast_Scores",shadows),
                      ("Common_Trajectory_Forecasts",common_scores),("Paired_Task_Transitions",pairs)):
        write_csv(args.output_dir/f"EXP-008_{name}.csv",data)
    with (args.output_dir/"EXP-008_Manifest.json").open("x",encoding="utf-8") as f:
        json.dump({"trials":len(rows),"policies":POLICIES,"task_counts":args.task_counts,"seeds":args.seeds,
                   "timings":TIMINGS,"network_delay_multiplier":1,"duration":20,
                   "damped_formula":"current + exp(-horizon/history_span)*(linear-current); when span is zero use current",
                   "validation":"Fresh matched workloads/resources; same allocator and executor. Shadow forecasts scored at identical calls on each realized trajectory. Common_Trajectory_Forecasts uses original linear-controlled trajectories only. Forecasts beyond makespan excluded.",
                   "caveat":"Neither persistence nor damped regression is a reproduction of paper Eq. 13. No guarantee of improvement on unseen workloads. Energy modeled, not measured."},f,indent=2,allow_nan=False)
    print("\nMATCHED SCHEDULING SUMMARY")
    for r in summary:
        print(f"N={r['tasks']} {r['timing']:<14} {r['policy']:<11} completion={r['completion_percent_mean']:.2f}% "
              f"latency={r['mean_latency_s_mean']:.4f}s new={r['newly_on_time_vs_linear']} lost={r['lost_on_time_vs_linear']}")
    print("\nCOMMON-TRAJECTORY FORECAST ERRORS (same evaluated points)")
    for r in common_scores:
        fmt=lambda x:f"{x:.3f}" if x is not None else "N/A"
        print(f"{r['evaluated_predictor']:<11} MAE={fmt(r['pooled_mae_pp'])}pp RMSE={fmt(r['pooled_rmse_pp'])}pp N={r['evaluable']}")
    print(f"Saved {len(rows)} runs to {args.output_dir}")
    print("FORECAST COMPARISON VALIDATION PASSED")


if __name__=="__main__":
    main()
