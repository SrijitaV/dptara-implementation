"""Regression tests for aggregate performance and time-weighted CPU utilization."""
from math import isclose
from src.models.entities import Task, Resource
from src.metrics import Metrics


def main():
    tasks = [
        Task(1, 10, 5, 0, 20, "emergency", assigned_resource="E1",
             allocated_load=40, start_time=1, completion_time=5,
             execution_time=4, energy_consumption=10, status="completed"),
        Task(2, 20, 3, 2, 30, "routine", assigned_resource="C1",
             allocated_load=100, start_time=4, completion_time=10,
             execution_time=6, energy_consumption=20, status="completed"),
        Task(3, 15, 4, 4, 25, "routine"),
    ]
    resources = [Resource("E1", "edge", 100, 0), Resource("C1", "cloud", 500, 0)]
    metrics = Metrics()
    r = metrics.calculate_metrics(tasks, resources, current_time=10)
    # CPU-time = 40*4 + 100*6 = 760 MIPS*s; available = (100+500)*10.
    expected = {
        "total_tasks": 3, "completed_tasks": 2, "incomplete_tasks": 1,
        "completion_rate_percent": 200/3, "average_latency": (5 + 8)/2,
        "average_execution_time": (4 + 6)/2, "total_energy_consumption": 30,
        "system_utilization_percent": 100 * 760 / 6000,
        "on_time_tasks": 2, "unresolved_tasks": 1, "deadline_missed_tasks": 0,
    }
    for key, value in expected.items():
        assert isclose(r[key], value, abs_tol=1e-9), (key, r[key], value)
    # Direct Metrics accounting needs a horizon; it is not a snapshot-load ratio.
    assert metrics.calculate_metrics(tasks, resources)["system_utilization_percent"] == 0
    assert metrics.calculate_metrics(tasks, resources, current_time=0)["system_utilization_percent"] == 0
    assert metrics.calculate_metrics(tasks, [], current_time=10)["system_utilization_percent"] == 0
    print("Aggregates and time-weighted execution-interval CPU utilization: PASSED")


if __name__ == "__main__":
    main()
