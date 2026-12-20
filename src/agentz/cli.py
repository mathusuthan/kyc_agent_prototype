"""``agentz`` command line: run cases, work the review queue, verify the audit trail, evals.

    agentz run-case --case-id G-00008 [--split golden] [--llm stub|anthropic [--paid]]
    agentz run [--split golden] [--llm stub|anthropic [--paid]] [--limit N]
    agentz review list [--status pending|approved|declined|returned|all]
    agentz review decide CASE_ID --reviewer ID --action approve|decline|return [--note TEXT]
    agentz audit verify [PATH] [--expected-head HASH]
    agentz eval ...            (delegates to agentz.evals.cli)

Everything is written under ``--runs-dir`` (default ``runs/``): one folder per
run with ``results.jsonl`` and ``summary.json``, plus the shared ``audit.jsonl``
and the ``review/`` queue. ``--llm stub`` uses the offline stub model and the
stub decision backend; its results are marked ``release_valid: false``.
``--llm anthropic`` makes paid calls. It first prints the plan (model ids,
number of cases, estimated cost and how it was estimated, the cap). Without
``--paid`` it stops there with exit 3 and nothing is called (``--profile``: the measured
usage profile the plan reads, default ``runs/usage-profile.json``); with ``--paid`` it
refuses an estimate over ``AGENTZ_MAX_RUN_COST_USD``
(``budgets.per_run_max_cost_usd``). No key is ever printed.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from agentz.audit import AuditTrail, head_path, read_head, verify
from agentz.config import Settings, load_settings
from agentz.contracts import LLMClient, LLMError
from agentz.datasets.load import load_inputs, load_world, verify_manifest
from agentz.decision import DecisionModel, DecisionUnavailable, StubDecisionModel
from agentz.models import CaseInput
from agentz.review import ReviewError, ReviewQueue

__all__ = ["main"]

REPO_ROOT = Path(__file__).resolve().parents[2]


def _split_dir(args: argparse.Namespace) -> Path:
    return Path(args.data_dir) if args.data_dir else REPO_ROOT / "data" / args.split / "v1"


def _models(settings: Settings, kind: str) -> tuple[LLMClient, DecisionModel]:
    from agentz.decision import build_decision_model
    from agentz.llm import AnthropicLLM, StubLLM
    from agentz.pipeline import STUB_HANDLERS

    if kind == "stub":
        return StubLLM(), StubDecisionModel(dict(STUB_HANDLERS))
    llm = AnthropicLLM.from_settings(settings)
    return llm, build_decision_model(settings, llm=llm, handlers=dict(STUB_HANDLERS))


EXIT_REFUSED = 3


def _money_gate(args: argparse.Namespace, settings: Settings, cases: list[CaseInput]
                ) -> int | None:
    """Print the plan of a paid run; return an exit code to stop with, or None to go on."""
    if args.llm != "anthropic":
        return None
    from agentz.evals.plan import format_plan, plan_paid_run
    from agentz.pipeline import build_agent
    from agentz.pipeline.clock import VirtualClock

    def factory(world: object, llm: LLMClient, decision: DecisionModel) -> object:
        clock = VirtualClock()
        return build_agent(settings, world, llm=llm, decision=decision,  # type: ignore[arg-type]
                           clock=clock.now, sleep=clock.sleep)

    from agentz.evals import plan as plan_module

    # The measured usage profile: --profile, else its default location (runs/usage-profile.json),
    # whatever --runs-dir is: results going elsewhere must not make the plan fall back to
    # assumed output sizes.
    profile = Path(args.profile) if args.profile else plan_module.PROFILE_PATH
    plan = plan_paid_run(settings, split=None, cases=cases, world=load_world(_split_dir(args)),
                         agent_factory=factory, judge=None, calibration_items=None,
                         mode="live", paid_agent=True, paid_judge=False, profile_path=profile)
    print(format_plan(plan, paid=args.paid))
    if not args.paid:
        print("Dry run: nothing was called. Pass --paid to make these paid calls.")
        return EXIT_REFUSED
    if not plan.within_cap:
        print(f"refusing to start: estimated ${plan.cost_usd:.2f} for {len(cases)} case(s) "
              f"exceeds AGENTZ_MAX_RUN_COST_USD=${plan.cap_usd:.2f}; pass --limit to run fewer "
              "cases", file=sys.stderr)
        return EXIT_REFUSED
    return None


def _run_cases(args: argparse.Namespace, cases: list[CaseInput], run_name: str) -> int:
    from agentz.pipeline import build_agent
    from agentz.pipeline.decide import policy_version

    settings = load_settings()
    stop = _money_gate(args, settings, cases)
    if stop is not None:
        return stop
    try:
        llm, decision = _models(settings, args.llm)
    except (LLMError, DecisionUnavailable) as exc:
        print(f"cannot start the {args.llm} models: {exc}", file=sys.stderr)
        return 2
    runs = Path(args.runs_dir)
    audit = AuditTrail(runs / "audit.jsonl")
    queue = ReviewQueue(runs / "review", audit=audit, policy_version=policy_version(settings))
    agent = build_agent(settings, load_world(_split_dir(args)), llm=llm, decision=decision,
                        audit=audit, review_queue=queue, operator_id=args.operator)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = runs / f"{stamp}-{run_name}-{args.llm}"
    out.mkdir(parents=True, exist_ok=True)
    outcomes: Counter[str] = Counter()
    cost = 0.0
    latencies: list[int] = []
    with (out / "results.jsonl").open("w", encoding="utf-8") as fh:
        for case in cases:
            result = agent.run(case)
            fh.write(result.model_dump_json() + "\n")
            outcomes[result.decision.outcome.value] += 1
            cost += result.usage.cost_usd
            latencies.append(result.latency_ms)
            if len(cases) == 1:
                print(result.model_dump_json(indent=1))
    summary = {
        "split": args.split, "cases": len(cases), "llm": args.llm,
        "decision_backend": decision.name,
        "release_valid": bool(getattr(llm, "release_valid", False)),
        "outcomes": dict(outcomes), "cost_usd": round(cost, 4),
        "latency_ms": _latency(latencies),
        "results": str(out / "results.jsonl"), "audit_head": audit.head,
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=1))
    return 0


def _latency(latencies: list[int]) -> int | dict[str, float] | None:
    """One case: its latency in ms (``CaseResult.latency_ms``). Several: median and max."""
    if not latencies:
        return None
    if len(latencies) == 1:
        return latencies[0]
    return {"median": statistics.median(latencies), "max": max(latencies)}


def _cmd_run_case(args: argparse.Namespace) -> int:
    d = _split_dir(args)
    verify_manifest(d)
    cases = [c for c in load_inputs(d) if c.case_id == args.case_id]
    if not cases:
        print(f"no case {args.case_id!r} in {d}", file=sys.stderr)
        return 2
    return _run_cases(args, cases, args.case_id)


def _cmd_run(args: argparse.Namespace) -> int:
    d = _split_dir(args)
    verify_manifest(d)
    cases = load_inputs(d)
    if args.limit is not None:
        cases = cases[: args.limit]
    return _run_cases(args, cases, args.split)


def _queue(args: argparse.Namespace) -> ReviewQueue:
    runs = Path(args.runs_dir)
    return ReviewQueue(runs / "review", audit=AuditTrail(runs / "audit.jsonl"))


def _cmd_review(args: argparse.Namespace) -> int:
    queue = _queue(args)
    if args.review_cmd == "list":
        status = None if args.status == "all" else args.status
        for item in queue.list(status):
            print(json.dumps(item.model_dump(mode="json")))
        return 0
    try:
        item = queue.decide(args.case_id, reviewer=args.reviewer, action=args.action,
                            note=args.note)
    except ReviewError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(item.model_dump(mode="json"), indent=1))
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    path = Path(args.path) if args.path else Path(args.runs_dir) / "audit.jsonl"
    # Without --expected-head, verify() checks the chain's end against the head sidecar
    # (audit.jsonl.head) that every append writes. A real deployment must keep the head
    # where the writer cannot edit it and pass it here.
    stored = read_head(path)
    result = verify(path, expected_head=args.expected_head)
    print(json.dumps({"path": str(path), "ok": result.ok, "records": result.records,
                      "head": result.head,
                      "expected_head_from": "--expected-head" if args.expected_head else
                      (str(head_path(path)) if stored else "none (no head sidecar)"),
                      "errors": result.errors}, indent=1))
    return 0 if result.ok else 1


def _cmd_eval(argv: list[str]) -> int:
    try:
        from agentz.evals.cli import main as eval_main
    except ImportError as exc:
        print(f"agentz eval: the eval harness is not available ({exc}). It lives in "
              "agentz.evals.cli.", file=sys.stderr)
        return 2
    return int(eval_main(argv) or 0)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentz", description="KYC agent prototype")
    p.add_argument("--runs-dir", default="runs", help="output folder (default: runs)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def data_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--split", default="golden", choices=["golden", "heldout"])
        sp.add_argument("--data-dir", default=None, help="split folder (overrides --split)")
        sp.add_argument("--llm", default="stub", choices=["stub", "anthropic"])
        sp.add_argument("--operator", default="agentz-operator",
                        help="maker id recorded on queued reviews")
        sp.add_argument("--paid", action="store_true",
                        help="allow paid calls with --llm anthropic (without it: print the "
                             "plan and stop)")
        sp.add_argument("--profile", default=None,
                        help="usage profile with measured output tokens for the cost plan "
                             "(default: runs/usage-profile.json, whatever --runs-dir is)")

    rc = sub.add_parser("run-case", help="run one case")
    data_args(rc)
    rc.add_argument("--case-id", required=True)
    run = sub.add_parser("run", help="run a dataset split")
    data_args(run)
    run.add_argument("--limit", type=int, default=None)

    rv = sub.add_parser("review", help="human review queue")
    rsub = rv.add_subparsers(dest="review_cmd", required=True)
    ls = rsub.add_parser("list")
    ls.add_argument("--status", default="pending",
                    choices=["pending", "approved", "declined", "returned", "all"])
    dec = rsub.add_parser("decide")
    dec.add_argument("case_id")
    dec.add_argument("--reviewer", required=True)
    dec.add_argument("--action", required=True, choices=["approve", "decline", "return"])
    dec.add_argument("--note", default=None)

    au = sub.add_parser("audit", help="audit trail")
    asub = au.add_subparsers(dest="audit_cmd", required=True)
    ver = asub.add_parser("verify")
    ver.add_argument("path", nargs="?", default=None)
    ver.add_argument("--expected-head", default=None)
    sub.add_parser("eval", help="eval harness (delegates to agentz.evals.cli)")
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "eval":
        return _cmd_eval(argv[1:])
    args = _parser().parse_args(argv)
    handlers = {"run-case": _cmd_run_case, "run": _cmd_run, "review": _cmd_review,
                "audit": _cmd_audit}
    return handlers[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
