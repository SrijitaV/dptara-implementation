"""Regression tests for capacity-normalized Jain fairness."""
from math import isclose
from src.models.entities import Resource
from src.load_balancer import LoadBalancer


def main():
    balancer = LoadBalancer()
    resources = [Resource("E1", "edge", 100, 50),
                 Resource("E2", "edge", 100, 50),
                 Resource("C1", "cloud", 500, 170)]
    # Utilizations are 0.5, 0.5, 0.34, not raw loads of 50, 50, 170.
    expected = 100 * (0.5 + 0.5 + 0.34)**2 / (3 * (0.5**2 + 0.5**2 + 0.34**2))
    assert isclose(balancer.calculate_balancing_score(resources), expected)
    scores = balancer.calculate_all_balancing_rates(resources)
    assert set(scores) == {"E1", "E2", "C1"}
    for resource in resources:
        assert isclose(scores[resource.resource_id], expected)
        assert isclose(balancer.calculate_balancing_rate(resource, resources), expected)
    # Different absolute loads, equal proportional utilization.
    equal = [Resource("E1", "edge", 100, 50), Resource("C1", "cloud", 500, 250)]
    assert isclose(balancer.calculate_balancing_score(equal), 100)
    skewed = [Resource("E1", "edge", 100, 100), Resource("C1", "cloud", 500, 0)]
    assert isclose(balancer.calculate_balancing_score(skewed), 50)
    idle = [Resource("E1", "edge", 100, 0), Resource("C1", "cloud", 500, 0)]
    assert balancer.calculate_balancing_score(idle) == 100
    for invalid in ([], [Resource("E0", "edge", 0)], [Resource("E1", "edge", 100, 101)],
                    [Resource("E1", "edge", 100, -1)]):
        try:
            balancer.calculate_balancing_score(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError("Invalid resource state accepted")
    print(f"Capacity-normalized Jain fairness: {expected:.6f}% (PASS)")
    print("Equal, skewed, idle and invalid resource cases: PASSED")


if __name__ == "__main__":
    main()
