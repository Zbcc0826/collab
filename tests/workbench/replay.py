"""Offline CLI for the synthetic peer state machines. Run from a source checkout."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from collab.test_factory_sequences import GRAPHS, MUTANT_SEED, Trace, corpus, generate, minimize, replay


def traces(args):
    if args.file is not None:
        if args.seed is not None or args.lane is not None:
            raise ValueError("use --file or --lane and --seed")
        if not args.file.is_file():
            raise ValueError("expected a trace file")
        with args.file.open("rb") as reader:
            raw = reader.read(8193)
        if len(raw) > 8192:
            raise ValueError("trace exceeds 8192 bytes")
        return [Trace.parse(raw.decode("utf-8"))]
    if args.lane is None and args.seed is None:
        return [generate("direct", MUTANT_SEED)] if args.inject else list(corpus())
    if args.lane is None or args.seed is None:
        raise ValueError("supply both --lane and --seed")
    return [generate(args.lane, args.seed)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lane", choices=tuple(GRAPHS))
    parser.add_argument("--seed", type=int)
    parser.add_argument("--file", type=Path, help="replay the exact operations in this JSON file")
    parser.add_argument("--inject", action="store_true", help="forget consumed direct IDs in the fixture")
    parser.add_argument("--save-min", type=Path, help="write the first reduced failure to a new file")
    args = parser.parse_args()
    try:
        cases = traces(args)
        for trace in cases:
            failure = replay(trace, inject=args.inject)
            if failure is None:
                continue
            small = minimize(trace, failure, inject=args.inject)
            print(f"FAIL {trace.lane} seed={trace.seed} step={failure.position} "
                  f"{failure.phase}/{failure.step} {failure.code} "
                  f"({len(trace.steps)} -> {len(small.steps)})")
            print(small.json(), end="")
            if args.save_min:
                with args.save_min.open("x", encoding="utf-8") as writer:
                    writer.write(small.json())
            return 1
    except (ValueError, OSError, RecursionError) as exc:
        parser.error(str(exc))
    print(f"PASS {len(cases)} traces, {sum(len(t.steps) for t in cases)} steps")
    return 0


if __name__ == "__main__":
    sys.exit(main())
