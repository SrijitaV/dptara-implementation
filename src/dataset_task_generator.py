"""Convert a bounded, stratified sample of MIMIC-IV Demo records into simulated tasks.

Clinical records supply observation type, priority metadata and relative timing.
MB, MI, MIPS and application deadline are declared modeling assumptions.
No individual clinical values, identifiers or original timestamps are exported.
"""
import math
import random
from pathlib import Path

import pandas as pd

from .models.entities import Task


VITAL_ITEM_IDS = (220210, 220045, 220277, 220180, 220179, 220181)
PROFILE = {
    "emergency": {"priority": 2.0, "size": (5.0, 15.0),
                  "mips": (100.0, 250.0), "deadline": (10.0, 30.0)},
    "routine_monitoring": {"priority": 1.0, "size": (5.0, 25.0),
                           "mips": (50.0, 200.0), "deadline": (30.0, 70.0)},
    "data_aggregation": {"priority": 1.0, "size": (25.0, 50.0),
                         "mips": (100.0, 250.0), "deadline": (60.0, 100.0)},
}
MI_PER_MB = 100.0


def locate(root, filename):
    matches = sorted(Path(root).rglob(filename))
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one {filename}, found {len(matches)} in dataset root.")
    return matches[0]


def load_records(root):
    root = Path(root)
    if not root.is_dir():
        raise ValueError("Dataset root is not a directory.")
    labs = pd.read_csv(locate(root, "labevents.csv.gz"),
                      usecols=["labevent_id", "subject_id", "charttime", "priority"])
    charts = pd.read_csv(locate(root, "chartevents.csv.gz"),
                        usecols=["subject_id", "stay_id", "charttime", "itemid", "valuenum", "warning"])
    counts = {"lab_rows_read": len(labs), "chart_rows_read": len(charts)}
    labs["charttime"] = pd.to_datetime(labs["charttime"], errors="coerce")
    labs["priority"] = labs["priority"].astype("string").str.strip().str.upper()
    counts["lab_missing_priority"] = int(labs["priority"].isna().sum())
    labs = labs.dropna(subset=["labevent_id", "subject_id", "charttime"])
    labs = labs[labs["priority"].isin(["STAT", "ROUTINE"])].copy()
    if labs["labevent_id"].duplicated().any():
        raise ValueError("Duplicate eligible laboratory event IDs.")
    charts["charttime"] = pd.to_datetime(charts["charttime"], errors="coerce")
    charts["valuenum"] = pd.to_numeric(charts["valuenum"], errors="coerce")
    charts["warning"] = pd.to_numeric(charts["warning"], errors="coerce")
    selected_vitals = charts["itemid"].isin(VITAL_ITEM_IDS)
    counts["selected_vital_rows_before_filter"] = int(selected_vitals.sum())
    # Conservative workload selection. No clinical diagnosis or severity inference.
    charts = charts[selected_vitals & charts["warning"].eq(0)].dropna(
        subset=["subject_id", "stay_id", "charttime", "valuenum"]).copy()
    charts = charts[charts["valuenum"].map(math.isfinite)].copy()
    charts["source_row"] = charts.index
    charts["window"] = charts["charttime"].dt.floor("h")
    counts.update({
        "eligible_stat_labs": int(labs["priority"].eq("STAT").sum()),
        "eligible_routine_labs": int(labs["priority"].eq("ROUTINE").sum()),
        "eligible_numeric_nonwarning_vital_rows": len(charts),
    })
    return labs, charts, counts


def pick(df, n, rng, name):
    if len(df) < n:
        raise ValueError(f"Insufficient {name}: need {n}, found {len(df)}. Reduce --tasks.")
    return df.iloc[rng.sample(range(len(df)), n)]


def build_tasks(dataset_root, task_count=100, seed=42, horizon=20.0):
    """Return fresh Task objects and aggregate mapping metadata."""
    if not isinstance(task_count, int) or task_count < 10 or task_count % 10:
        raise ValueError("task_count must be a positive multiple of 10 (at least 10).")
    if not math.isfinite(horizon) or horizon <= 0:
        raise ValueError("horizon must be positive and finite.")
    rng = random.Random(seed)
    labs, charts, counts = load_records(dataset_root)
    n_stat, n_lab, n_chart, n_agg = (task_count * k // 10 for k in (2, 3, 3, 2))
    e = pick(labs[labs["priority"].eq("STAT")], n_stat, rng, "STAT labs")
    l = pick(labs[labs["priority"].eq("ROUTINE")], n_lab, rng, "routine labs")

    # Group selected vitals by patient, ICU stay and one-hour chart-time window.
    # The group becomes available at its latest constituent observation.
    grouped = charts.groupby(["subject_id", "stay_id", "window"], sort=True)
    groups = grouped.agg(observation_count=("source_row", "size"),
                         event_time=("charttime", "max")).reset_index()
    groups = groups[groups["observation_count"] >= 2].reset_index(drop=True)
    counts["eligible_aggregation_groups"] = len(groups)
    a = pick(groups, n_agg, rng, "aggregation groups")
    key = ["subject_id", "stay_id", "window"]
    # Exclude ALL members of selected aggregation groups from individual chart tasks.
    chosen_keys = pd.MultiIndex.from_frame(a[key])
    chart_keys = pd.MultiIndex.from_frame(charts[key])
    group_members = charts[chart_keys.isin(chosen_keys)]
    remaining = charts[~chart_keys.isin(chosen_keys)]
    c = pick(remaining, n_chart, rng, "disjoint routine chart observations")
    if set(c["source_row"]) & set(group_members["source_row"]):
        raise RuntimeError("Source observation reused in individual and aggregate tasks.")
    if len(group_members) != int(a["observation_count"].sum()):
        raise RuntimeError("Aggregation source-count mismatch.")
    if set(e["labevent_id"]) & set(l["labevent_id"]):
        raise RuntimeError("Laboratory record reused.")
    # A shared anchor within each patient; no cross-patient absolute chronology.
    anchors = pd.concat([labs[["subject_id", "charttime"]],
                         charts[["subject_id", "charttime"]]],
                        ignore_index=True).groupby("subject_id")["charttime"].min()

    rows = []
    for frame, category, source in (
        (e, "emergency", "STAT_lab"),
        (l, "routine_monitoring", "ROUTINE_lab"),
        (c, "routine_monitoring", "individual_vital"),
        (a, "data_aggregation", "grouped_vitals"),
    ):
        for row in frame.itertuples(index=False):
            timestamp = row.event_time if source == "grouped_vitals" else row.charttime
            relative = (timestamp - anchors.loc[row.subject_id]).total_seconds()
            if not math.isfinite(relative) or relative < 0:
                raise RuntimeError("Invalid patient-relative observation time.")
            n_records = int(row.observation_count) if source == "grouped_vitals" else 1
            rows.append((relative, category, source, n_records))
    # The same global compression scales all selected relative times to [0, horizon].
    # This aligns patient timelines synthetically; it is not a measured shared arrival rate.
    rows.sort(key=lambda x: x[0])
    lo, hi = rows[0][0], rows[-1][0]
    span = hi - lo
    tasks = []
    for task_id, (relative, category, source, n_records) in enumerate(rows, 1):
        p = PROFILE[category]
        arrival = horizon * (relative - lo) / span if span > 0 else 0.0
        if category == "data_aggregation":
            size = min(50.0, 25.0 + 0.5 * (n_records - 2))
        else:
            size = rng.uniform(*p["size"])
        size = round(size, 2)
        tasks.append(Task(task_id=task_id,
                          size_mb=size,
                          original_priority=p["priority"],
                          arrival_time=round(arrival, 6),
                          deadline=round(rng.uniform(*p["deadline"]), 2),
                          task_type=category,
                          workload_mi=round(size * MI_PER_MB, 2),
                          cpu_demand_mips=round(rng.uniform(*p["mips"]), 2)))
    if len(tasks) != task_count:
        raise RuntimeError("Task count mismatch.")
    if not all(0 <= t.arrival_time <= horizon + 1e-6 and 5 <= t.size_mb <= 50
               and 10 <= t.deadline <= 100 and 50 <= t.cpu_demand_mips <= 250
               for t in tasks):
        raise RuntimeError("Generated task out of model bounds.")
    counts.update({
        "selected_STAT_lab_tasks": len(e),
        "selected_ROUTINE_lab_tasks": len(l),
        "selected_individual_vital_tasks": len(c),
        "selected_grouped_vital_tasks": len(a),
        "source_chart_rows_in_aggregation": len(group_members),
        "selected_source_records": len(e) + len(l) + len(c) + len(group_members),
        "selected_distinct_patients": int(pd.concat(
            [e["subject_id"], l["subject_id"], c["subject_id"], a["subject_id"]]
        ).nunique()),
        "generated_tasks": len(tasks),
        "relative_time_span_before_compression_seconds": float(span),
        "target_generation_window_seconds": float(horizon),
        "nominal_tasks_per_second": task_count / horizon,
        "seed": seed,
        "source_record_reuse_detected": False,
    })
    return tasks, counts
