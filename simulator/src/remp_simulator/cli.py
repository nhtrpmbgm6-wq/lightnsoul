"""Command line for the simulator.

python -m remp_simulator                     # the reference scenario
python -m remp_simulator --scenario smoke
python -m remp_simulator --all-stress --json results.json
python -m remp_simulator --demo              # the demonstration scenario
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import sys
from pathlib import Path

from .engine import run_scenario
from .scenario import REFERENCE_SCENARIO, SMOKE_SCENARIO, STRESS_SCENARIOS, Scenario

SCENARIOS: dict[str, Scenario] = {
    "reference": REFERENCE_SCENARIO,
    "smoke": SMOKE_SCENARIO,
    **STRESS_SCENARIOS,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="remp-simulator",
        description=(
            "Simulate a REMP emergency network under injected loss, latency, "
            "partitions, battery depletion, duplicates and node movement."
        ),
    )
    parser.add_argument(
        "--scenario",
        choices=sorted(SCENARIOS),
        default="reference",
        help="which scenario to run (default: reference)",
    )
    parser.add_argument("--all-stress", action="store_true", help="run every stress scenario")
    parser.add_argument("--minutes", type=float, help="override the simulated duration")
    parser.add_argument("--seed", type=int, help="override the random seed")
    parser.add_argument("--json", type=Path, help="write the results as JSON to this path")
    parser.add_argument("--quiet", action="store_true", help="print JSON only")
    parser.add_argument("--verbose", action="store_true", help="log simulation events")
    return parser


def _apply_overrides(scenario: Scenario, args: argparse.Namespace) -> Scenario:
    changes: dict[str, object] = {}
    if args.minutes is not None:
        changes["duration_minutes"] = args.minutes
    if args.seed is not None:
        changes["seed"] = args.seed
    return dataclasses.replace(scenario, **changes) if changes else scenario


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        format="%(levelname)-7s %(name)s %(message)s",
    )

    names = sorted(STRESS_SCENARIOS) if args.all_stress else [args.scenario]
    results: dict[str, object] = {}

    for name in names:
        scenario = _apply_overrides(SCENARIOS[name], args)
        metrics = run_scenario(scenario)
        results[name] = metrics.summary()
        if not args.quiet:
            print(f"\n=== {name} " + "=" * (60 - len(name)))
            print(
                f"nodes: {scenario.total_nodes}  area: {scenario.area_m:.0f} m  "
                f"airlink range: {scenario.airlink_range_m:.0f} m"
            )
            print(metrics.render())

    if args.json:
        args.json.write_text(json.dumps(results, indent=2), encoding="utf-8")
        if not args.quiet:
            print(f"\nwrote {args.json}")
    elif args.quiet:
        print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
