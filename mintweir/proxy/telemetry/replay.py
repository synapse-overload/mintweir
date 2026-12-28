"""Compare reservation policies on a fixed arrival trace, without provider calls."""

from collections import defaultdict
from dataclasses import dataclass
import heapq
import math
from pathlib import Path
from typing import NamedTuple

from mintweir.proxy.server.budget import Charge, DeploymentBudget
from mintweir.proxy.telemetry.report import Event, _load, _number, _percentiles
from mintweir.shared import paths

# What a record says about its tokens, in the order of the last fields of Request.
_TOKEN_FIELDS = (
    "cost",
    "estimated_input",
    "reserved_output",
    "actual_input",
    "actual_output",
)


class Request(NamedTuple):
    arrival: float
    duration: float
    cost: float
    estimate: float
    reserved: float
    inputs: float
    outputs: float


def _requests(events: list[Event]) -> list[Request]:
    requests = []
    for e in events:
        row = e.data
        if (
            row.get("source") != "azure"
            or row.get("outcome") != "success"
            or row.get("attempt") != 1
        ):
            continue
        total = _number(row, "total_ms")
        dispatch = _number(row, "dispatch_ms")
        if total is None or dispatch is None or dispatch > total:
            continue
        tokens = [n for k in _TOKEN_FIELDS if (n := _number(row, k)) is not None]
        if len(tokens) < len(_TOKEN_FIELDS):
            continue
        duration = (total - dispatch) / 1000
        requests.append(Request(e.at - total / 1000, duration, *tokens))
    return sorted(requests)


def simulate(
    requests: list[Request],
    tpm: int,
    rpm: int | None,
    margin: float | None = None,
    output_scale: float = 1,
) -> tuple[list[float], float, int]:
    """Use the real rolling windows but a single first-in, first-out queue."""
    budget = DeploymentBudget(tpm=tpm, rpm=rpm)
    pending: list[tuple[float, int, Charge, Request]] = []
    waits = []
    now = requests[0].arrival
    over = 0

    def settle() -> float:
        nonlocal over
        end, _, charge, finished = heapq.heappop(pending)
        charge.tokens = finished.inputs
        charge.settled = True
        budget.charge(finished.outputs, end, "-", request=False).settled = True
        if budget.tokens_used(end) > tpm:
            over += 1
        return end

    for index, req in enumerate(requests):
        now = max(now, req.arrival)
        cost = (
            req.cost
            if margin is None
            else min(
                tpm,
                math.ceil(req.estimate * (1 + margin))
                + math.ceil(req.reserved * output_scale),
            )
        )
        while True:
            while pending and pending[0][0] <= now:
                settle()
            budget.prune(now)
            fit = budget.next_fit_time(cost, now)
            if fit <= now:
                break
            now = min(fit, pending[0][0]) if pending else fit
            if not math.isfinite(now):
                raise ValueError("Trace cannot fit the recorded limits")
        waits.append(now - req.arrival)
        charge = budget.charge(cost, now, "-")
        heapq.heappush(pending, (now + req.duration, index, charge, req))
    while pending:
        now = settle()
    return waits, now - requests[0].arrival, over


@dataclass(frozen=True)
class ReplayOptions:
    directory: Path | None
    run: str | None
    deployment: str | None
    margin: float
    output_scale: float


def replay(options: ReplayOptions) -> None:
    if not 0 <= options.margin <= 1 or not 0 <= options.output_scale <= 10:
        raise ValueError("Use margin 0-1 and output scale 0-10")
    events, skipped = _load(options.directory or paths.telemetry(), -math.inf)
    groups: dict[tuple[str, str, int, int | None], list[Event]] = defaultdict(list)
    for e in events:
        if (
            e.kind != "request_completed"
            or (options.run and e.run != options.run)
            or (options.deployment and e.deployment != options.deployment)
        ):
            continue
        tpm = _number(e.data, "configured_tpm")
        rpm = _number(e.data, "configured_rpm")
        if tpm and tpm >= 1:
            groups[e.run, e.deployment, int(tpm), int(rpm) if rpm else None].append(e)
    print(
        "Offline fixed arrivals, single queue; not predicted Azure throttles. "
        f"Skipped records/files: {skipped}"
    )
    found = False
    for (run, deployment, tpm, rpm), group in groups.items():
        requests = _requests(group)
        if not requests:
            continue
        found = True
        print(f"{run} / {deployment}: {len(requests)}/{len(group)} requests")
        for name, margin in [("recorded", None), ("alternative", options.margin)]:
            waits, elapsed, over = simulate(
                requests, tpm, rpm, margin, options.output_scale
            )
            print(
                f"{name}: wait seconds p50/p95/p99 {_percentiles(waits)}, "
                f"elapsed {elapsed:.2f}s, settlements over limit {over}"
            )
    if not found:
        raise ValueError(
            "No successful single-attempt Azure records with configured limits"
        )
