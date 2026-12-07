"""Compare forward/reverse test baselines and assemble a combined suite report."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    cmp_p = sub.add_parser("compare", help="Assert two baseline JSON files have identical nodeid dispositions.")
    cmp_p.add_argument("left", type=Path)
    cmp_p.add_argument("right", type=Path)

    merge_p = sub.add_parser("merge", help="Merge per-invocation baseline JSON files into one summary artifact.")
    merge_p.add_argument("--output", type=Path, required=True)
    merge_p.add_argument("inputs", nargs="+", type=str, help="name=path pairs (e.g. unit=unit.json)")

    args = parser.parse_args(argv)
    if args.cmd == "compare":
        left = _load(args.left)
        right = _load(args.right)
        if left.get("missing") or right.get("missing"):
            print(
                f"Missing test outcomes detected: left={len(left.get('missing', []))} right={len(right.get('missing', []))}",
                file=sys.stderr,
            )
            return 1
        if left["outcomes"] != right["outcomes"]:
            left_o = left["outcomes"]
            right_o = right["outcomes"]
            only_left = sorted(set(left_o) - set(right_o))
            only_right = sorted(set(right_o) - set(left_o))
            changed = sorted(k for k in set(left_o) & set(right_o) if left_o[k] != right_o[k])
            print(
                f"Baseline mismatch: only_left={len(only_left)} only_right={len(only_right)} changed={len(changed)}",
                file=sys.stderr,
            )
            for k in only_left[:10]:
                print(f"  - only in {args.left}: {k} ({left_o[k]})", file=sys.stderr)
            for k in only_right[:10]:
                print(f"  - only in {args.right}: {k} ({right_o[k]})", file=sys.stderr)
            for k in changed[:10]:
                print(f"  - changed: {k}: {left_o[k]} != {right_o[k]}", file=sys.stderr)
            return 1
        if left["deselected"] != right["deselected"]:
            print(
                f"Deselected mismatch: {len(left['deselected'])} vs {len(right['deselected'])}",
                file=sys.stderr,
            )
            return 1
        print(
            f"Baseline parity verified: {len(left['outcomes'])} identical nodeid outcomes, "
            f"{len(left['deselected'])} deselected."
        )
        return 0

    runs: dict[str, Any] = {}
    for spec in args.inputs:
        name, raw_path = spec.split("=", 1)
        runs[name] = _load(Path(raw_path))

    summary = {
        "runs": {
            name: {
                "totals": data["totals"],
                "suites": data["suites"],
            }
            for name, data in runs.items()
        },
        "outcomes_by_run": {name: data["outcomes"] for name, data in runs.items()},
        "deselected_by_run": {name: data["deselected"] for name, data in runs.items()},
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(summary, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    print(f"Wrote combined baseline to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
