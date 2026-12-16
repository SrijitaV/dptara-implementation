"""Optional bounded CPU-rate adaptation for the existing DPTARA simulator.

The original allocator is tried first. Only if it fails do we consider
a higher rate needed for the remaining deadline, retaining its capacity,
prediction and edge-first/cloud-fallback checks. The initial request is
never changed permanently; allocated_load records the actual reservation.
This is an experimental extension, not an equation from the base paper.
"""
from copy import copy
from math import isfinite

from .resource_allocator import ResourceAllocator
from .task_executor import TaskExecutor


class AdaptiveResourceAllocator(ResourceAllocator):
    def __init__(self, resource_manager, load_predictor=None, max_rate=250.0,
                 margin=0.001):
        super().__init__(resource_manager, load_predictor=load_predictor)
        if not isfinite(max_rate) or max_rate <= 0:
            raise ValueError("max_rate must be positive and finite")
        if not isfinite(margin) or margin < 0:
            raise ValueError("margin must be nonnegative and finite")
        self.max_rate = max_rate
        self.margin = margin

    def allocate_task(self, task, current_time=None):
        # Preserve all normal decisions and checks.
        chosen = super().allocate_task(task, current_time)
        if chosen is not None:
            return chosen
        now = task.arrival_time if current_time is None else current_time
        requested = task.cpu_demand_mips
        deadline = task.arrival_time + task.deadline
        if now >= deadline or requested >= self.max_rate:
            return None

        # Reconsider only a strictly higher CPU rate with a positive time budget.
        candidates = []
        for resource in self.resource_manager.get_available_resources():
            if resource.resource_type not in ("edge", "local", "cloud"):
                continue
            budget = deadline - now - resource.network_latency_ms / 1000.0
            if budget <= 0:
                continue
            required = task.workload_mi / budget
            if not isfinite(required) or required <= requested:
                continue
            ceiling = min(self.max_rate, resource.available_capacity,
                          resource.processing_speed_mips)
            if ceiling < required or ceiling <= requested:
                continue
            rate = min(ceiling, required * (1 + self.margin))
            # Use a trial object, leaving the original request immutable.
            trial = copy(task)
            trial.cpu_demand_mips = rate
            projected = self._get_projected_utilization(resource, trial, now)
            if projected > 1.0 or not isfinite(projected):
                continue
            if not self._is_deadline_feasible(trial, resource, now):
                continue
            tier = 1 if resource.resource_type == "cloud" else 0
            candidates.append((tier, projected, resource.resource_id, resource, rate))

        if not candidates:
            return None
        _, _, _, resource, rate = min(candidates, key=lambda x: x[:3])
        self.resource_manager.add_load(resource.resource_id, rate)
        task.assigned_resource = resource.resource_id
        task.allocated_load = rate
        task.status = "allocated"
        return resource


class AdaptiveTaskExecutor(TaskExecutor):
    """Execute at the actual reservation, retaining original demand metadata."""
    def execute_task(self, task, resource, current_time):
        original = task.cpu_demand_mips
        rate = task.allocated_load
        if rate is None or not isfinite(rate) or rate <= 0:
            raise ValueError("Task has no positive CPU reservation")
        try:
            task.cpu_demand_mips = rate
            return super().execute_task(task, resource, current_time)
        finally:
            task.cpu_demand_mips = original
