"""Regression checks for the standalone fixed-rate TaskExecutor."""
from math import isclose
from src.models.entities import Task, Resource
from src.task_executor import TaskExecutor


def main():
    resource = Resource("E1", "edge", 1000, current_load=200,
                        processing_speed_mips=2000, power_consumption_w=50,
                        network_latency_ms=5, downtime_rate=0.0)

    def allocated():
        return Task(1, 10, 5, 0, 60, "emergency",
                    assigned_resource="E1", status="allocated",
                    workload_mi=10000, cpu_demand_mips=200, allocated_load=200)

    executor = TaskExecutor()
    result = executor.execute_task(allocated(), resource, current_time=1)
    # 10000 MI / 200 MIPS = 50 s, plus 5 ms network delay.
    # Efficiency 200/1000 = 0.2, energy = (50 W / 0.2) * 50 s.
    expected = {"execution_time": 50, "start_time": 1.005,
                "completion_time": 51.005, "energy_consumption": 12500,
                "cpu_demand_mips": 200, "allocated_load": 200}
    for key, value in expected.items():
        assert isclose(getattr(result, key), value, abs_tol=1e-9), (key, value)
    assert result.status == "running" and result.assigned_resource == "E1"
    assert resource.current_load == 200  # executor must not reserve twice
    for field, bad_value in (("status", "pending"), ("assigned_resource", "E2"),
                             ("workload_mi", 0), ("cpu_demand_mips", 0),
                             ("cpu_demand_mips", 2001), ("arrival_time", 2)):
        invalid = allocated()
        setattr(invalid, field, bad_value)
        try:
            executor.execute_task(invalid, resource, current_time=1)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Invalid {field} accepted")
    print("Fixed-rate execution time, network delay, model energy and input guards: PASSED")


if __name__ == "__main__":
    main()
