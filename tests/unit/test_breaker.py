import pytest

from gateway.routing.breaker import BreakerPolicy, CircuitBreaker, RetryBudget, State


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def breaker(clock: Clock) -> CircuitBreaker:
    return CircuitBreaker(BreakerPolicy(), clock)


def fail(breaker: CircuitBreaker, times: int) -> None:
    for _ in range(times):
        assert breaker.allow()
        breaker.failed()


def test_a_few_failures_do_not_open_it(breaker: CircuitBreaker) -> None:
    fail(breaker, 9)
    assert breaker.state is State.CLOSED


def test_opens_at_the_failure_rate(breaker: CircuitBreaker) -> None:
    fail(breaker, 10)
    assert not breaker.allow()


def test_tolerates_a_minority_of_failures(breaker: CircuitBreaker) -> None:
    for i in range(100):
        breaker.allow()
        breaker.failed() if i % 3 == 0 else breaker.succeeded()
    assert breaker.state is State.CLOSED


def test_old_failures_are_forgotten(breaker: CircuitBreaker, clock: Clock) -> None:
    fail(breaker, 9)
    clock.now = 11
    fail(breaker, 9)
    assert breaker.state is State.CLOSED


def test_one_probe_at_a_time_then_recovery(breaker: CircuitBreaker, clock: Clock) -> None:
    fail(breaker, 10)
    clock.now = 15
    assert breaker.allow()
    assert not breaker.allow()
    breaker.succeeded()
    assert breaker.state is State.CLOSED


def test_an_abandoned_probe_frees_the_slot(breaker: CircuitBreaker, clock: Clock) -> None:
    fail(breaker, 10)
    clock.now = 15
    assert breaker.allow()
    breaker.abandoned()
    assert breaker.allow()


def test_waits_longer_after_each_failed_probe(breaker: CircuitBreaker, clock: Clock) -> None:
    fail(breaker, 10)
    clock.now = 15
    assert breaker.allow()
    breaker.failed()
    clock.now = 15 + 29
    assert not breaker.allow()
    clock.now = 15 + 30
    assert breaker.allow()


def test_retry_budget_runs_out_and_refills() -> None:
    budget = RetryBudget(share=0.2, reserve=2)
    assert [budget.take() for _ in range(3)] == [True, True, False]
    for _ in range(5):
        budget.deposit()
    assert budget.take()
    assert not budget.take()
