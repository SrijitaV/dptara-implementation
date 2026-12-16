"""Additional regression cases for partial runs, reserved CPU and zero workloads."""
from math import isclose
from src.models.entities import Task, Resource
from src.metrics import Metrics


def main():
    resources = [Resource("E1", "edge", 1000), Resource("C1", "cloud", 3000)]
    tasks = [
        Task(1, 10, 1, 0, 5, "normal", assigned_resource="E1",
             allocated_load=100, start_time=1, completion_time=4,
             execution_time=3, energy_consumption=10, status="completed"),
        Task(2, 20, 2, 1, 2, "priority", assigned_resource="C1",
             allocated_load=300, start_time=2, completion_time=4,
             execution_time=2, energy_consumption=20, status="completed"),
        Task(3, 15, 1, 2, 5, "normal", status="pending"),
        Task(4, 5, 1, 3, 20, "normal", assigned_resource="E1",
             allocated_load=200, cpu_demand_mips=100, start_time=5,
             completion_time=15, status="running"),
    ]
    metrics = Metrics()
    r = metrics.calculate_metrics(tasks, resources, current_time=8)
    # Task 4: count only 5..8, using reserved 200 instead of demand 100.
    # Total CPU-time: 100*3 + 300*2 + 200*3 = 1500.
    expected = {
        "total_tasks": 4, "completed_tasks": 2, "incomplete_tasks": 2,
        "completion_rate_percent": 50, "average_latency": 3.5,
        "average_execution_time": 2.5, "total_energy_consumption": 30,
        "on_time_tasks": 1, "late_completed_tasks": 1,
        "expired_incomplete_tasks": 1, "unresolved_tasks": 1,
        "deadline_missed_tasks": 2, "deadline_evaluated_tasks": 3,
        "total_deadline_violation": 1, "average_deadline_violation": 1,
        "system_utilization_percent": 100 * 1500 / (4000 * 8),
        "deadline_met_rate_percent": 25, "deadline_miss_rate_percent": 50,
        "unresolved_rate_percent": 25,
    }
    for key, value in expected.items():
        assert isclose(r[key], value, abs_tol=1e-9), (key, r[key], value)
    empty = metrics.calculate_metrics([], resources, current_time=8)
    assert all(value == 0 for value in empty.values()), empty
    print("Partial-run counts, reserved CPU, horizon clipping and zero-workload metrics: PASSED")


if __name__ == "__main__":
    main()
