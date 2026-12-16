"""Regression tests for deadline classification at an explicit observation time."""
from math import isclose
from src.models.entities import Task, Resource
from src.metrics import Metrics


def task(i, deadline, arrival=0, finish=None, status="pending"):
    return Task(i, 10, 1, arrival, deadline, "normal",
                status="completed" if finish is not None else status,
                completion_time=finish)


def main():
    tasks = [
        task(1, 10, finish=8),          # on time
        task(2, 5, finish=8),           # three seconds late
        task(3, 4, status="unallocated"),
        task(4, 5, arrival=3, finish=8), # exactly on deadline
        task(5, 10, arrival=2),          # still unresolved at t=8
        task(6, 8),                     # expires exactly at t=8
    ]
    metrics = Metrics()
    resources = [Resource("E1", "edge", 1000)]
    r = metrics.calculate_metrics(tasks, resources, current_time=8)
    expected = {
        "total_tasks": 6, "completed_tasks": 3, "incomplete_tasks": 3,
        "on_time_tasks": 2, "late_completed_tasks": 1,
        "expired_incomplete_tasks": 2, "unresolved_tasks": 1,
        "deadline_missed_tasks": 3, "deadline_evaluated_tasks": 5,
        "unallocated_tasks": 1, "deadline_met_rate_percent": 100/3,
        "deadline_miss_rate_percent": 50, "unresolved_rate_percent": 100/6,
        "total_deadline_violation": 3, "average_deadline_violation": 3,
        "maximum_deadline_violation": 3, "minimum_deadline_violation": 3,
    }
    for key, value in expected.items():
        assert isclose(r[key], value, abs_tol=1e-9), (key, r[key], value)
    assert isclose(r["deadline_met_rate_percent"] + r["deadline_miss_rate_percent"]
                   + r["unresolved_rate_percent"], 100)
    # Without a horizon, incomplete tasks cannot be classified as expired.
    unknown = metrics.calculate_metrics(tasks, resources)
    assert unknown["expired_incomplete_tasks"] == 0
    assert unknown["unresolved_tasks"] == 3
    assert unknown["deadline_missed_tasks"] == 1
    # The same pending task changes classification at its deadline.
    before = metrics.calculate_metrics([tasks[5]], resources, current_time=7.999)
    at = metrics.calculate_metrics([tasks[5]], resources, current_time=8)
    assert before["unresolved_tasks"] == 1 and before["deadline_missed_tasks"] == 0
    assert at["unresolved_tasks"] == 0 and at["deadline_missed_tasks"] == 1
    print("Deadline classification, exact boundary, unknown horizon and counts: PASSED")


if __name__ == "__main__":
    main()
