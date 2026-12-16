"""Build a private, self-contained interactive HTML dashboard from validated aggregate results.

This is a results explorer, not a live clinical monitoring or simulation service.
Run from repository root with --pilot-json, --summary-csv, --raw-csv and --output.
No raw MIMIC records or patient-level data are loaded or embedded.
"""
import argparse
import csv
import json
import math
from pathlib import Path
from statistics import mean, stdev

ALGORITHMS = ("DPTARA", "A-PBRA", "NBIHA", "CORA-GT")
METRICS = ("completion_rate_percent", "deadline_met_rate_percent", "average_latency",
           "average_execution_time", "system_utilization_percent",
           "average_balancing_rate_percent", "total_energy_consumption",
           "energy_per_completed_task_j", "emergency_deadline_met_rate_percent",
           "arrivals_first_quarter_percent")
PILOT_METRICS = ("total_tasks", "completed_tasks", "incomplete_tasks", "on_time_tasks",
                 "deadline_miss_rate_percent", "completion_rate_percent",
                 "average_latency", "average_execution_time", "total_energy_consumption",
                 "system_utilization_percent", "average_balancing_rate_percent", "simulation_clock")
MAP_KEYS = ("lab_rows_read", "chart_rows_read", "selected_source_records",
            "selected_distinct_patients", "generated_tasks", "selected_STAT_lab_tasks",
            "selected_ROUTINE_lab_tasks", "selected_individual_vital_tasks",
            "selected_grouped_vital_tasks", "source_chart_rows_in_aggregation")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def number(value):
    if value is None or value == "":
        return None
    val = float(value)
    require(math.isfinite(val), "Nonfinite metric")
    return val


def read_pilot(path):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    require(data["schema_version"] == 1, "Unexpected pilot schema")
    m = {k: number(data["metrics"][k]) for k in PILOT_METRICS}
    mapping = {k: int(data["mapping"][k]) for k in MAP_KEYS}
    categories = [{k: (str(c[k]) if k == "category" else int(c[k]))
                   for k in ("category", "generated", "completed", "on_time", "late", "expired", "unresolved")}
                  for c in data["categories"]]
    servers = [{k: (str(r[k]) if k in ("server", "type") else number(r[k]))
                for k in ("server", "type", "capacity_mips", "assigned", "completed",
                          "reserved_cpu_utilization_percent", "modeled_energy_j")}
               for r in data["servers"]]
    require(m["total_tasks"] == mapping["generated_tasks"], "Pilot task count mismatch")
    require(m["completed_tasks"] + m["incomplete_tasks"] == m["total_tasks"], "Pilot completion mismatch")
    require(sum(c["generated"] for c in categories) == m["total_tasks"], "Category total mismatch")
    require(sum(c["completed"] for c in categories) == m["completed_tasks"], "Category completion mismatch")
    require(sum(r["completed"] for r in servers) == m["completed_tasks"], "Server completion mismatch")
    require(math.isclose(sum(r["modeled_energy_j"] for r in servers),m["total_energy_consumption"],rel_tol=1e-8,abs_tol=1e-6),
            "Server energy mismatch")
    require(not data["mapping"]["source_record_reuse_detected"], "Source reuse detected")
    return {"algorithm": data["algorithm"], "metrics": m, "mapping": mapping,
            "categories": categories, "servers": servers, "seed": int(data["mapping"]["seed"]),
            "duration": number(data["mapping"]["target_generation_window_seconds"])}


def load_comparison(summary_csv, raw_csv):
    with summary_csv.open(encoding="utf-8-sig", newline="") as f:
        summary = list(csv.DictReader(f))
    with raw_csv.open(encoding="utf-8-sig", newline="") as f:
        raw = list(csv.DictReader(f))
    require(summary and raw, "No comparative rows")
    groups = {}
    fingerprints = {}
    raw_rows = []
    for r in raw:
        key = (r["timing"], int(r["tasks"]), r["algorithm"])
        condition = (r["timing"], int(r["tasks"]), int(r["seed"]))
        require(r["algorithm"] in ALGORITHMS, "Unknown algorithm")
        fingerprints.setdefault(condition, []).append((r["algorithm"], r["workload_sha256"]))
        vals = {k: number(r[k]) for k in METRICS}
        groups.setdefault(key, []).append(vals)
        raw_rows.append({"timing": key[0], "tasks": key[1], "algorithm": key[2],
                         "seed": condition[2], "values": vals})
    for condition, entries in fingerprints.items():
        require(sorted(x[0] for x in entries) == sorted(ALGORITHMS), f"Incomplete algorithm group: {condition}")
        require(len({x[1] for x in entries}) == 1, f"Inputs differ: {condition}")
    converted = []
    seen = set()
    for r in summary:
        key = (r["timing"], int(r["tasks"]), r["algorithm"])
        require(key in groups and key not in seen, "Summary group absent or duplicated")
        seen.add(key)
        records = groups[key]
        require(int(r["runs"]) == len(records), "Summary run count differs")
        values, sd = {}, {}
        for k in METRICS:
            vals = [x[k] for x in records if x[k] is not None]
            actual = number(r[k + "_mean"])
            spread = number(r[k + "_sd"])
            expected = mean(vals) if vals else None
            expected_sd = stdev(vals) if len(vals) > 1 else None
            for a,b in ((actual,expected),(spread,expected_sd)):
                require((a is None and b is None) or
                        (a is not None and b is not None and math.isclose(a,b,rel_tol=1e-8,abs_tol=1e-8)),
                        f"Summary does not match raw trials: {key}, {k}")
            values[k],sd[k]=actual,spread
        converted.append({"timing": key[0], "tasks": key[1], "algorithm": key[2],
                          "runs": int(r["runs"]), "values": values, "sd": sd})
    require(seen == set(groups), "Missing summary groups")
    return {"summary": converted, "raw": raw_rows, "trial_count": len(raw_rows),
            "group_count": len(converted), "seeds": sorted({r["seed"] for r in raw_rows})}


HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>DPTARA · Healthcare Edge Computing</title>
<style>
:root{--navy:#10283e;--teal:#087f83;--sky:#d7efef;--ink:#183146;--muted:#586e7b;--border:#dce5e9;--bg:#f4f7f9;--card:#fff;--amber:#b46c21}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font-family:Segoe UI,Arial,sans-serif;font-size:15px;line-height:1.45}
header{background:var(--navy);color:white;padding:30px max(24px,calc((100vw - 1260px)/2));border-bottom:5px solid var(--teal)}
header h1{font-size:30px;font-weight:650;letter-spacing:-.5px;margin:4px 0 8px}header p{color:#c9dce3;margin:0;max-width:800px}
.eyebrow{font-size:12px;letter-spacing:1.7px;font-weight:650;color:#a9d9d9;text-transform:uppercase}
nav{position:sticky;top:0;z-index:3;background:#fff;border-bottom:1px solid var(--border);display:flex;gap:24px;justify-content:center;padding:14px 24px;flex-wrap:wrap}
nav a{color:var(--ink);text-decoration:none;font-weight:650}nav a:hover{color:var(--teal)}main{max-width:1260px;margin:auto;padding:26px 24px 50px}
section{margin-bottom:30px;scroll-margin-top:83px}h2{font-size:23px;margin:0 0 7px}h3{font-size:17px;margin:0 0 13px}
.sub{color:var(--muted);margin:0 0 16px}.grid{display:grid;gap:14px}.kpis{grid-template-columns:repeat(4,1fr);margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:18px;box-shadow:0 2px 4px #10283e06;min-width:0}
.kpi small{font-weight:600;color:var(--muted)}.kpi strong{display:block;margin-top:5px;font-size:32px;line-height:1.2;letter-spacing:-.6px}.kpi span{color:var(--muted);font-size:12px}
.kpi.teal{border-left:4px solid var(--teal)}.two{grid-template-columns:1fr 1fr}.wide{grid-template-columns:1.3fr 1fr}.pipeline{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}
.step{background:#edf6f6;border:1px solid #cbe3e3;border-radius:10px;padding:13px}.step b{display:block;font-size:22px;color:var(--teal)}.step span{font-size:13px;color:var(--muted)}
.note{border-left:4px solid var(--amber);padding:12px 16px;border-radius:6px;background:#fff4e5;color:#6e4b21;font-size:13px;margin:14px 0}
table{width:100%;border-collapse:collapse;text-align:left;font-size:13px;font-variant-numeric:tabular-nums}th,td{padding:10px 9px;border-bottom:1px solid var(--border);white-space:nowrap}th{color:var(--muted);font-weight:650;background:#f7fafb}td:first-child{font-weight:600}tr:last-child td{border-bottom:0}td.num,th.num{text-align:right}.scroll{overflow-x:auto}
.stack{display:flex;height:24px;border-radius:6px;overflow:hidden;background:#e7edf0;margin:12px 0}.stack div{min-width:0;transition:width .2s}.edge{background:#087f83}.cloud{background:#548ab7}.incomplete{background:#ce934b}.legend{display:flex;gap:16px;flex-wrap:wrap;font-size:13px;color:var(--muted)}.legend i{display:inline-block;width:11px;height:11px;border-radius:2px;margin-right:5px}
.controls{display:grid;grid-template-columns:repeat(4,1fr);gap:13px;margin-bottom:16px}.controls label{font-weight:650;font-size:13px;display:block;color:var(--muted)}select{display:block;width:100%;border:1px solid #c2d3dc;border-radius:7px;background:white;font:inherit;color:var(--ink);padding:9px 10px;margin-top:5px}select:focus{outline:2px solid #3cb4b0}
.bar-row{display:grid;grid-template-columns:95px minmax(110px,1fr) 130px;align-items:center;gap:10px;margin:16px 0}
.track{height:23px;background:#e9eff2;border-radius:5px;position:relative}.bar{height:100%;border-radius:5px;background:#7793a7}.bar.dptara{background:var(--teal)}.barval{text-align:right;font-variant-numeric:tabular-nums;font-size:13px;white-space:nowrap}.err{position:absolute;border-top:2px solid #243747;top:10px;height:2px;min-width:1px}.err:before,.err:after{content:"";position:absolute;width:2px;background:#243747;height:9px;top:-5px}.err:before{left:0}.err:after{right:0}
.caption{color:var(--muted);font-size:12px}.metric-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin:12px 0}.metric-grid div{padding:11px;background:#f3f8fa;border-radius:8px}.metric-grid b{display:block;font-size:19px}.metric-grid small{color:var(--muted)}
.badge{display:inline-block;background:var(--sky);color:#075f64;border-radius:20px;padding:5px 9px;font-size:12px;font-weight:650}.foot{border-top:1px solid var(--border);padding-top:15px;color:var(--muted);font-size:12px}
@media(max-width:900px){.kpis,.controls{grid-template-columns:repeat(2,1fr)}.two,.wide{grid-template-columns:1fr}.pipeline{grid-template-columns:repeat(2,1fr)}}
@media(max-width:520px){main{padding:20px 12px}.kpi strong{font-size:25px}.card{padding:13px}.bar-row{grid-template-columns:75px 1fr 100px;gap:5px}.metric-grid{grid-template-columns:1fr 1fr}nav{position:static;justify-content:flex-start;gap:15px}}@media print{nav,.controls{display:none}body{background:white}.card{break-inside:avoid}header{background:white;color:var(--ink);padding:10px 0}header p,.eyebrow{color:var(--muted)}}
</style></head><body>
<header><div class="eyebrow">DPTARA research implementation · Dataset-derived simulation</div>
<h1>Healthcare edge–cloud resource allocation</h1><p>Explore the MIMIC-IV Demo pilot, resource usage and controlled comparative experiments. All values below are loaded from saved simulation outputs.</p></header>
<nav><a href="#overview">Pilot overview</a><a href="#comparison">Algorithm comparison</a><a href="#resources">Resources</a><a href="#methods">Method &amp; limitations</a></nav>
<main>
<section id="overview"><h2>Dataset pilot</h2><p class="sub" id="pilot-description"></p><div class="grid kpis" id="kpi"></div>
<div class="card"><h3>From clinical observations to computational workloads</h3><div class="pipeline" id="pipeline"></div><p class="caption">Lab and chart rows are read locally; selected source observations are transformed using modeled size, CPU request and deadline profiles. Raw patient identifiers and clinical values are not embedded.</p></div>
<div class="grid two" style="margin-top:14px"><div class="card"><h3>Task completion and allocation</h3><div class="stack" id="allocation"></div><div class="legend" id="allocation-labels"></div><div class="metric-grid" id="timing"></div></div>
<div class="card"><h3>Completion by workload category</h3><div class="scroll"><table id="category-table"><thead><tr><th>Category</th><th class="num">Tasks</th><th class="num">Completed</th><th class="num">On time</th><th class="num">Expired</th></tr></thead><tbody></tbody></table></div><p class="caption">Emergency is a STAT-priority workload proxy, not an emergency diagnosis.</p></div></div>
</section>
<section id="comparison"><h2>Controlled algorithm comparison</h2><p class="sub" id="trial-description"></p>
<div class="card"><div class="controls"><label>Arrival timing<select id="timing-mode"></select></label><label>Workload size<select id="task-count"></select></label><label>Random seed<select id="seed"></select></label><label>Chart metric<select id="metric"></select></label></div>
<h3 id="bar-title"></h3><div id="bars"></div><p class="caption" id="chart-note"></p><div class="scroll"><table id="comparison-table"><thead><tr><th>Strategy</th><th class="num">Completion %</th><th class="num">Deadline met %</th><th class="num">Latency (s)</th><th class="num">Utilization %</th><th class="num">Fairness %</th><th class="num">Energy/task (J)</th></tr></thead><tbody></tbody></table></div>
<p class="caption">Energy/task is modeled energy divided by completed tasks. Sample standard deviations are available when the multi-seed mean is selected. The starred strategies are experimental adaptations.</p></div>
<div class="note" id="timing-note"></div></section>
<section id="resources"><h2>Per-server performance</h2><p class="sub">Resource measurements are from the single pilot run shown above, not averages across the comparison trials.</p><div class="card"><label for="tier">Filter resource type</label><select id="tier" style="max-width:220px;margin-bottom:12px"><option value="all">All resources</option><option value="edge">Edge only</option><option value="cloud">Cloud only</option></select><div class="scroll"><table id="resources-table"><thead><tr><th>Server</th><th>Type</th><th class="num">CPU (MIPS)</th><th class="num">Assigned</th><th class="num">Completed</th><th class="num">Reserved CPU %</th><th class="num">Modeled energy (J)</th></tr></thead><tbody></tbody></table></div></div></section>
<section id="methods"><h2>Method and interpretation</h2><div class="card"><ul><li>MIMIC-IV Demo v2.2 records provide observation metadata and patient-relative order. Computational workloads and application deadlines are simulation assumptions.</li><li>Compressed timing scales historical patient-relative observations; ordered replay preserves their order but uses even arrival spacing. Neither is a measured shared arrival stream.</li><li>All compared strategies receive identical tasks and resource settings per matched condition. A-PBRA, NBIHA and CORA-GT are paper-informed adaptations.</li><li>CPU utilization reflects reserved simulated MIPS over makespan. Energy is modeled, not measured. Latency averages apply to completed tasks.</li><li>This is a local research results explorer, not a clinical decision system or a live healthcare metaverse deployment.</li></ul></div></section>
<div class="foot">DPTARA · Offline interactive results dashboard · Generated from validated aggregate pilot JSON and comparative CSVs. No external JavaScript, network services or patient-level data.</div>
</main>
<script id="dashboard-data" type="application/json">__DATA__</script>
<script>
"use strict";
const D=JSON.parse(document.getElementById("dashboard-data").textContent);
const P=D.pilot,C=D.comparison,M=P.metrics;
const byId=id=>document.getElementById(id);
const fmt=(v,d=2)=>v===null||v===undefined?"N/A":Number(v).toLocaleString("en-US",{minimumFractionDigits:d,maximumFractionDigits:d});
const name=x=>({"emergency":"Emergency proxy","routine_monitoring":"Routine monitoring","data_aggregation":"Data aggregation","ordered_replay":"Ordered replay","compressed":"Linear compression"}[x]||x);
const alg=x=>x==="DPTARA"?x:x+"*";
const add=(parent,tag,text,cls)=>{const el=document.createElement(tag);if(text!==undefined)el.textContent=text;if(cls)el.className=cls;parent.append(el);return el};
const kpi=[["Generated tasks",fmt(M.total_tasks,0),"Dataset-derived workload"],["On-time completion",fmt(M.on_time_tasks,0),"Out of "+fmt(M.total_tasks,0)+" tasks"],["Completion rate",fmt(M.completion_rate_percent)+"%","Deadline miss "+fmt(M.deadline_miss_rate_percent)+"%"],["Average latency",fmt(M.average_latency,3)+" s","Completed tasks only"]];
byId("pilot-description").textContent=P.algorithm+" · seed "+P.seed+" · generation window "+P.duration+" s · makespan "+fmt(M.simulation_clock,3)+" s";
for(const [label,value,description] of kpi){const el=add(byId("kpi"),"div",undefined,"card kpi teal");add(el,"small",label);add(el,"strong",value);add(el,"span",description)}
const pipeline=[["Clinical rows read",P.mapping.lab_rows_read+P.mapping.chart_rows_read],["Selected source records",P.mapping.selected_source_records],["Patients represented",P.mapping.selected_distinct_patients],["Simulated tasks generated",P.mapping.generated_tasks]];
for(const [label,value] of pipeline){const box=add(byId("pipeline"),"div",undefined,"step");add(box,"b",fmt(value,0));add(box,"span",label)}
const edge=P.servers.filter(r=>r.type==="edge").reduce((s,r)=>s+r.completed,0),cloud=P.servers.filter(r=>r.type==="cloud").reduce((s,r)=>s+r.completed,0);
const segments=[["Edge completed",edge,"edge"],["Cloud completed",cloud,"cloud"],["Other / incomplete",M.total_tasks-edge-cloud,"incomplete"]];
for(const [label,n,cls] of segments){const seg=add(byId("allocation"),"div",undefined,cls);seg.style.width=100*n/M.total_tasks+"%";seg.title=label+": "+n;const l=add(byId("allocation-labels"),"span");add(l,"i",undefined,cls);l.append(label+": "+n)}
for(const [label,value] of [["Execution",fmt(M.average_execution_time,3)+" s"],["CPU reserved",fmt(M.system_utilization_percent)+"%"],["Modeled energy",fmt(M.total_energy_consumption/1000,2)+" kJ"]]){const b=add(byId("timing"),"div");add(b,"small",label);add(b,"b",value)}
function tableRows(id, rows){const body=byId(id).querySelector("tbody");body.replaceChildren();for(const row of rows){const tr=add(body,"tr");row.forEach((v,i)=>add(tr,"td",v,i>0?"num":""));}}
tableRows("category-table",P.categories.map(r=>[name(r.category),r.generated,r.completed,r.on_time,r.expired]));
function resourceTable(){const tier=byId("tier").value;tableRows("resources-table",P.servers.filter(r=>tier==="all"||r.type===tier).map(r=>[r.server,r.type,fmt(r.capacity_mips,0),fmt(r.assigned,0),fmt(r.completed,0),fmt(r.reserved_cpu_utilization_percent),fmt(r.modeled_energy_j)]))}
byId("tier").addEventListener("change",resourceTable);resourceTable();
const metrics={
completion_rate_percent:["Completion rate","%",2],deadline_met_rate_percent:["Deadline met rate","%",2],
average_latency:["Mean latency","s",3],average_execution_time:["Mean execution time","s",3],
system_utilization_percent:["Reserved CPU utilization","%",2],average_balancing_rate_percent:["Jain fairness","%",2],
total_energy_consumption:["Total modeled energy","J",1],energy_per_completed_task_j:["Modeled energy per completed task","J",1],
emergency_deadline_met_rate_percent:["Emergency proxy deadline met rate","%",2],
arrivals_first_quarter_percent:["Arrivals in first quarter","%",2]};
function option(id,value,label){const el=add(byId(id),"option",label);el.value=value}
[...new Set(C.summary.map(r=>r.timing))].forEach(x=>option("timing-mode",x,name(x)));
[...new Set(C.summary.map(r=>r.tasks))].sort((a,b)=>a-b).forEach(x=>option("task-count",x,x+" tasks"));
option("seed","mean","Mean across seeds");C.seeds.forEach(x=>option("seed",x,"Seed "+x));
Object.entries(metrics).forEach(([x,v])=>option("metric",x,v[0]));byId("metric").value="average_latency";
byId("trial-description").textContent=C.trial_count+" validated trials · "+C.group_count+" grouped summaries · "+C.seeds.length+" random seeds";
function render(){
 const timing=byId("timing-mode").value,n=Number(byId("task-count").value),seed=byId("seed").value,key=byId("metric").value;
 const [label,unit,digits]=metrics[key];
 const rows=(seed==="mean"?C.summary:C.raw).filter(r=>r.timing===timing&&r.tasks===n&&(seed==="mean"||r.seed===Number(seed)));
 const ordered=["DPTARA","A-PBRA","NBIHA","CORA-GT"].map(a=>rows.find(r=>r.algorithm===a)).filter(Boolean);
 byId("bar-title").textContent=label+" ("+unit+") — "+name(timing)+", "+n+" tasks";
 const max=unit==="%"?100:Math.max(1,...ordered.map(r=>(r.values[key]||0)+(r.sd?.[key]||0)))*1.08;
 const box=byId("bars");box.replaceChildren();
 for(const r of ordered){const row=add(box,"div",undefined,"bar-row");add(row,"b",alg(r.algorithm));const tr=add(row,"div",undefined,"track");const v=r.values[key],sd=r.sd?.[key];const bar=add(tr,"div",undefined,"bar"+(r.algorithm==="DPTARA"?" dptara":""));bar.style.width=Math.max(0,Math.min(100,(v||0)/max*100))+"%";if(v!==null&&v!==undefined&&sd>0){const error=add(tr,"div",undefined,"err");const lo=Math.max(0,(v-sd)/max*100),hi=Math.min(100,(v+sd)/max*100);error.style.left=lo+"%";error.style.width=Math.max(0,hi-lo)+"%";error.title="Sample SD: "+fmt(sd,digits)}add(row,"span",fmt(v,digits)+(sd!==null&&sd!==undefined?" ±"+fmt(sd,digits):""),"barval")}
 byId("chart-note").textContent=seed==="mean"?"Bars are arithmetic means; whiskers and ± values are sample standard deviations across seeds. Axis starts at zero.":"Individual trial values, no averaging. Axis starts at zero.";
 tableRows("comparison-table",ordered.map(r=>[alg(r.algorithm),fmt(r.values.completion_rate_percent),fmt(r.values.deadline_met_rate_percent),fmt(r.values.average_latency,3),fmt(r.values.system_utilization_percent),fmt(r.values.average_balancing_rate_percent),fmt(r.values.energy_per_completed_task_j,1)]));
 byId("timing-note").textContent=timing==="compressed"?"Linear compression can cluster arrivals into bursts because patient-relative observation spans may be long. This is a modeled replay, not a measured shared arrival rate.":"Ordered replay retains observation order but deliberately replaces inter-arrival spacing with equal intervals. It is a sensitivity condition, not natural clinical timing.";
}
["timing-mode","task-count","seed","metric"].forEach(id=>byId(id).addEventListener("change",render));render();
</script></body></html>"""


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--pilot-json", type=Path, required=True)
    p.add_argument("--summary-csv", type=Path, required=True)
    p.add_argument("--raw-csv", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    repo = Path(__file__).resolve().parents[1]
    for path in (a.pilot_json, a.summary_csv, a.raw_csv, a.output):
        require(not path.resolve().is_relative_to(repo), "Keep dataset results and generated HTML outside repository.")
    require(not a.output.exists(), "Output already exists; no overwrite.")
    require(a.output.parent.is_dir(), "Output parent does not exist.")
    data={"pilot":read_pilot(a.pilot_json),"comparison":load_comparison(a.summary_csv,a.raw_csv)}
    js=json.dumps(data,ensure_ascii=False,allow_nan=False).replace("<","\\u003c").replace(">","\\u003e")
    html=HTML.replace("__DATA__",js)
    with a.output.open("x",encoding="utf-8") as f:
        f.write(html)
    print("Pilot category, completion and server totals validated.")
    print(f"Comparison workload fingerprints and CSV statistics validated for {data['comparison']['trial_count']} trials.")
    print(f"Dashboard saved: {a.output}")
    print("DASHBOARD BUILD VALIDATION PASSED")


if __name__=="__main__":
    main()
