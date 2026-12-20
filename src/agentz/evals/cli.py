"""Command line for the eval harness: ``agentz.evals.cli.main(argv)``.

Commands: run, gate, calibrate, bakeoff, matrix, heldout, report, label. Exit codes: 0
pass and release-valid, 1 fail, 2 pass but not release-valid, 3 harness error,
a refused paid run, or (report) an answer missing from disk.

Money gate. Any command that would use a paid agent (``pipeline``) or a paid
judge (``claude``, ``jev``, ``jev-cascade``) first prints a plan: the model
ids, the number of cases, judge items and calibration items, the estimated
cost and how it was estimated, and the cap. Without ``--paid`` it stops there
(exit 3) and nothing is called; no vendor client is even constructed. With
``--paid`` it refuses an estimate over the cap, then runs.

``--mode batch`` sends the model calls through the Message Batches API at half
price (``agentz.llm.batch``); rerunning the same command resumes a stopped run
without paying twice. Latency cannot be measured in batch mode; ``--live-sample
N`` runs exactly N cases live (spread over segments) to measure it.

A run with a judge writes the judge's calibration report as ``calibration.json``
next to its scorecard; ``--calibration <that file>`` reuses it in a later run
without paying to calibrate again. ``report --run-dir <dir> --out <dir>``
rebuilds a finished batch run's scorecard from disk without calling any model.

Human labels. The calibration set is ``data/calibration/v2`` by default (v1 is round 1's
set; pass ``--set-dir data/calibration/v1`` for it). ``label export`` writes a blind
labelling page for the set (``--only explainability --round 2``: that task alone);
``label import <file>`` stores the labels (``<set>/human_labels.jsonl``);
``--grounding-from <set>`` carries an earlier round's grounding labels over.
``--labels auto|human|synthetic`` (``run``, ``matrix``, ``calibrate``, ``bakeoff``,
``report``) chooses the labels a calibration compares the judge with; ``auto`` (the
default) means human when that file exists and validates. ``calibrate --reuse-from
<run-dir>`` measures the judge against those labels from the answers a finished batch
run stored, with no model call. If answers are missing it says how many and prints the
plan for asking exactly those (exit 3); with ``--mode batch --paid`` it asks them, under
the spend gate and cap, and stores every answer (reused and new) under ``--out``, so
``calibrate --reuse-from <out>`` later replays them all for free.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agentz.config import Settings, load_settings
from agentz.datasets import load_manifest
from agentz.decision import DecisionModel
from agentz.evals import heldout as heldout_guard
from agentz.evals.access import BatchModels, LiveModels, ModelAccess
from agentz.evals.broken import DEFECT_EXPECTATIONS, run_matrix
from agentz.evals.calibration import (
    CalibrationRefused,
    CalibrationReport,
    bakeoff,
    bakeoff_markdown,
    check_request_format,
    human_label_blocker,
    run_calibration,
)
from agentz.evals.calibration_data import (
    CALIBRATION_DIR,
    CalibrationItem,
    load_calibration_set,
    write_calibration_set,
)
from agentz.evals.calibration_v2 import SOURCE_FILE, write_calibration_set_v2
from agentz.evals.heldout import (
    HeldoutBudgetExceeded,
    HeldoutReasonMissing,
    HeldoutRunIdUsed,
    ledger_count,
    ledger_entry,
    open_heldout,
)
from agentz.evals.judge import ask_judge
from agentz.evals.labelling import (
    LabelError,
    LabelSource,
    export_page,
    import_labels,
    report_text,
    resolve_labels,
)
from agentz.evals.mutation import matrix_table, run_mutation_matrix
from agentz.evals.plan import (
    SpendPlan,
    format_plan,
    plan_paid_run,
    step_usage_from_records,
    step_usage_from_store,
    update_usage_profile,
)
from agentz.evals.registry import (
    agent_names,
    get_agent,
    get_judge,
    is_paid_agent,
    is_paid_judge,
    judge_identity,
    judge_names,
    judge_request_format,
    judge_request_formats,
)
from agentz.evals.runner import (
    AgentSpec,
    RunOutput,
    config_sha256,
    run_split,
    spread_sample,
    stratified_sample,
)
from agentz.evals.scorecard import (
    CALIBRATION_FILE,
    EXIT_FAIL,
    EXIT_HARNESS_ERROR,
    EXIT_PASS,
    Scorecard,
    apply_gate,
    evaluate,
    scorecard_markdown,
    with_reused,
    write_scorecard,
)
from agentz.evals.splits import GOLDEN_DIR, RUNS_ROOT, SplitData, load_split
from agentz.llm.batch import (
    BatchControl,
    BatchDriver,
    BatchError,
    BatchPending,
    BatchStore,
    MissingAnswer,
    PrefetchDecision,
    ReuseSource,
)
from agentz.models import CaseInput, ModelUsage

__all__ = ["main"]

EXIT_REFUSED = EXIT_HARNESS_ERROR


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agentz eval", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    def judged(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--judge", choices=judge_names(), default=None)
        sp.add_argument("--calibration", type=Path, default=None,
                        help="calibration report JSON for the judge")
        sp.add_argument("--calibrate-now", action="store_true",
                        help="calibrate the judge on the calibration set (data/calibration/v2) "
                             "before scoring")

    def labelled(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--labels", choices=["auto", "human", "synthetic"], default="auto",
                        help="labels to calibrate the judge against (auto: human labels when "
                             "the set's human_labels.jsonl exists and validates)")

    def money(sp: argparse.ArgumentParser, *, batch: bool = True) -> None:
        sp.add_argument("--paid", action="store_true",
                        help="allow paid model calls (without it a paid run prints its plan "
                             "and stops)")
        if batch:
            sp.add_argument("--mode", choices=["live", "batch"], default="live",
                            help="batch: Message Batches API, half price, resumable")

    run = sub.add_parser("run", help="run an agent on a split and gate the result")
    run.add_argument("--agent", choices=agent_names(), required=True)
    run.add_argument("--split-dir", type=Path, default=GOLDEN_DIR)
    run.add_argument("--limit", type=int, default=None)
    run.add_argument("--runs-dir", type=Path, default=RUNS_ROOT)
    run.add_argument("--run-id", default=None)
    run.add_argument("--live-sample", type=int, default=0,
                     help="batch mode: run exactly N cases live (spread over segments) to "
                          "measure latency")
    run.add_argument("--reuse-from", type=Path, default=None,
                     help="batch mode: an earlier batch run directory; its stored answers to "
                          "requests this run makes byte for byte are copied in, not paid again "
                          "(the source is only read)")
    judged(run)
    labelled(run)
    money(run)

    gate = sub.add_parser("gate", help="re-apply the gate to a stored scorecard")
    gate.add_argument("--run-dir", type=Path, required=True)

    cal = sub.add_parser("calibrate", help="calibrate a judge, or regenerate the set")
    cal.add_argument("--judge", choices=judge_names(), default=None)
    cal.add_argument("--set-dir", type=Path, default=CALIBRATION_DIR)
    cal.add_argument("--out", type=Path, default=None, help="where to write the report JSON")
    cal.add_argument("--runs-dir", type=Path, default=RUNS_ROOT)
    cal.add_argument("--generate", action="store_true",
                     help="regenerate the calibration set into --set-dir (v2 from its "
                          "source_rationales.jsonl; otherwise the v1 generator)")
    cal.add_argument("--reuse-from", type=Path, default=None,
                     help="a finished batch run directory: calibrate from the judge answers "
                          "it stored (no model call). Missing answers: prints their plan and "
                          "stops; with --mode batch --paid asks only those and stores all "
                          "answers under --out (a directory)")
    labelled(cal)
    money(cal)

    bo = sub.add_parser("bakeoff", help="compare judges on the calibration set")
    bo.add_argument("--judges", required=True, help="comma-separated judge names")
    bo.add_argument("--set-dir", type=Path, default=CALIBRATION_DIR)
    bo.add_argument("--out", type=Path, default=None, help="where to write the Markdown table")
    bo.add_argument("--runs-dir", type=Path, default=RUNS_ROOT)
    labelled(bo)
    money(bo)

    mx = sub.add_parser("matrix", help="run the mutation matrix over a baseline agent")
    mx.add_argument("--agent", choices=agent_names(), required=True)
    mx.add_argument("--split-dir", type=Path, default=GOLDEN_DIR)
    judged(mx)
    labelled(mx)
    money(mx, batch=False)

    # Aggregate-only: no per-case results, no case ids in the scorecard. A batch run keeps
    # its requests and answers on disk (to resume and to audit); its folder's README says
    # they must not be read during development, and 'report' refuses a held-out run.
    ho = sub.add_parser("heldout", help="run an agent on the held-out split (guarded, "
                                        "aggregate-only; one ledgered access per run id)")
    ho.add_argument("--agent", choices=agent_names(), required=True)
    ho.add_argument("--reason", required=True)
    ho.add_argument("--runs-dir", type=Path, default=RUNS_ROOT)
    ho.add_argument("--run-id", default=None,
                    help="batch mode: rerunning with the same run id resumes a stopped run "
                         "without consuming another held-out access")
    ho.add_argument("--live-sample", type=int, default=0,
                    help="batch mode: run exactly N cases live (spread over segments) to "
                         "measure latency")
    judged(ho)
    labelled(ho)
    money(ho)

    rp = sub.add_parser("report", help="rebuild a finished run's scorecard from disk only "
                                       "(no model call; exit 3 if an answer is missing)")
    rp.add_argument("--run-dir", type=Path, required=True)
    rp.add_argument("--out", type=Path, default=None,
                    help="where to write the rebuilt scorecard (required for a run under runs/)")
    rp.add_argument("--judge", choices=judge_names(), default=None,
                    help="default: the judge named in the run's scorecard.json")
    rp.add_argument("--calibration", type=Path, default=None,
                    help="use this calibration report instead of the run's own")
    rp.add_argument("--split-dir", type=Path, default=None)
    rp.add_argument("--set-dir", type=Path, default=CALIBRATION_DIR)
    rp.add_argument("--profile", type=Path, default=None,
                    help="also record the run's per-model usage in this usage profile")
    rp.add_argument("--labels", choices=["auto", "human", "synthetic"], default=None,
                    help="labels for a calibration rebuilt from the run's stored answers "
                         "(default: the labels the run's calibration.json recorded)")

    lb = sub.add_parser("label", help="human labels for the judge's calibration set")
    lsub = lb.add_subparsers(dest="label_command", required=True)
    ex = lsub.add_parser("export", help="write the blind labelling page (one HTML file)")
    ex.add_argument("--out", type=Path, default=Path("labelling"),
                    help="directory for the page (default: labelling/)")
    ex.add_argument("--set-dir", type=Path, default=CALIBRATION_DIR)
    ex.add_argument("--only", choices=["grounding", "explainability"], default=None,
                    help="one task's items only (a later labelling round)")
    ex.add_argument("--round", type=int, default=None, dest="round_no",
                    help="with --only: the round number shown in the page's title")
    im = lsub.add_parser("import", help="validate an exported labels file and store it")
    im.add_argument("file", type=Path)
    im.add_argument("--set-dir", type=Path, default=CALIBRATION_DIR)
    im.add_argument("--grounding-from", type=Path, default=None,
                    help="an earlier calibration set (data/calibration/v1) whose verified human "
                         "grounding labels are carried over (its grounding.jsonl must be "
                         "byte-identical, and its labeller the same)")
    im.add_argument("--allow-partial", action="store_true",
                    help="accept fewer than all items if each task still meets the "
                         "calibration minimum")
    im.add_argument("--replace", action="store_true",
                    help="overwrite an existing human_labels.jsonl")
    return p


# ---------------------------------------------------------------------- the plan


def _paid(args: argparse.Namespace) -> tuple[bool, list[str]]:
    """(paid agent, paid judges) named on the command line."""
    agent = getattr(args, "agent", None)
    paid_agent = bool(agent) and is_paid_agent(agent)
    if args.command == "bakeoff":
        judges = [n.strip() for n in args.judges.split(",") if n.strip()]
    else:
        judges = [args.judge] if getattr(args, "judge", None) else []
    return paid_agent, [j for j in judges if is_paid_judge(j)]


def _cases(split: SplitData, limit: int | None, settings: Settings) -> list[CaseInput]:
    return stratified_sample(split, limit, settings.evals.seed) if limit else list(split.inputs)


def _plan(args: argparse.Namespace, settings: Settings, paid_agent: bool,
          paid_judges: list[str]) -> SpendPlan:
    from agentz.pipeline import build_agent
    from agentz.pipeline.clock import VirtualClock

    cmd = args.command
    split: SplitData | None = None
    cases: list[CaseInput] = []
    if cmd in ("run", "matrix"):
        split = load_split(args.split_dir)
        cases = _cases(split, getattr(args, "limit", None), settings)
    elif cmd == "heldout":
        # Estimated on an equally sized stratified golden sample: planning must not open
        # (and spend an access of) the held-out split. Only its manifest is read, for the size.
        split = load_split(GOLDEN_DIR)
        size = int(load_manifest(heldout_guard.HELDOUT_DIR)["total_cases"])
        cases = _cases(split, size, settings)

    def agent_factory(world: Any, llm: Any, decision: DecisionModel) -> Any:
        clock = VirtualClock()
        return build_agent(settings, world, llm=llm, decision=decision, clock=clock.now,
                           sleep=clock.sleep)

    standin = (get_agent(args.agent, settings, None)
               if split is not None and not paid_agent else None)
    calibrating = cmd in ("calibrate", "bakeoff") or getattr(args, "calibrate_now", False)
    cal_items: dict[str, list[CalibrationItem]] | None = None
    if paid_judges and calibrating:
        _, cal_items = load_calibration_set(getattr(args, "set_dir", CALIBRATION_DIR))
    mode = getattr(args, "mode", "live")
    live_sample = len(_live_cases(args, split, settings)) if split is not None else 0
    reuse = _reuse(args)
    plans = [plan_paid_run(
        settings, split=split, cases=cases, agent_factory=agent_factory, standin=standin,
        judge=judge, calibration_items=cal_items, mode=mode,
        live_sample=live_sample, paid_agent=paid_agent and i == 0,
        paid_judge=judge is not None, profile_path=_profile_path(args),
        reuse=reuse if i == 0 else None,
    ) for i, judge in enumerate(paid_judges or [None])]
    plan = plans[0]
    for i, extra in enumerate(plans[1:], start=2):
        plan = plan.model_copy(update={
            "models": {**plan.models, f"judge {i}": extra.models.get("judge", "")},
            "calibration_items": plan.calibration_items + extra.calibration_items,
            "components": [*plan.components, *extra.components],
            "cost_usd": plan.cost_usd + extra.cost_usd,
        })
    if cmd == "matrix" and paid_agent:
        runs = 1 + 2 * len(DEFECT_EXPECTATIONS)
        agent_cost = sum(c.cost_usd for c in plan.components if c.name.startswith("agent"))
        plan = plan.model_copy(update={
            "cost_usd": plan.cost_usd + agent_cost * (runs - 1),
            "method": [*plan.method, (f"Matrix: the agent estimate is counted {runs} times "
                                      "(baseline, every defect, every defect with the guardrail "
                                      "off: an upper bound).")],
        })
    return plan


def _live_cases(args: argparse.Namespace, split: SplitData, settings: Settings
                ) -> list[CaseInput]:
    """The live latency sample: exactly --live-sample cases (batch runs of a paid agent)."""
    n = getattr(args, "live_sample", 0)
    paid_agent, _ = _paid(args)
    if n <= 0 or not paid_agent or getattr(args, "mode", "live") != "batch":
        return []
    return spread_sample(split, n, settings.evals.seed)


def _profile_path(args: argparse.Namespace) -> Path:
    return Path(getattr(args, "runs_dir", RUNS_ROOT)) / "usage-profile.json"


def _reuse(args: argparse.Namespace) -> ReuseSource | None:
    """The earlier batch run named by --reuse-from (read-only), or None."""
    source = getattr(args, "reuse_from", None)
    return ReuseSource(Path(source)) if source is not None else None


def _money_gate(args: argparse.Namespace, settings: Settings) -> int | None:
    """Print the plan of a paid run. Returns an exit code to stop with, or None to go on."""
    paid_agent, paid_judges = _paid(args)
    if getattr(args, "mode", "live") == "batch" and not (paid_agent or paid_judges):
        print("--mode batch is for paid agents or judges only", file=sys.stderr)
        return EXIT_REFUSED
    if getattr(args, "reuse_from", None) is not None and getattr(args, "mode", "live") != "batch":
        print("--reuse-from needs --mode batch (it reuses stored batch answers)", file=sys.stderr)
        return EXIT_REFUSED
    if not (paid_agent or paid_judges):
        return None
    plan = _plan(args, settings, paid_agent, paid_judges)
    print(format_plan(plan, paid=args.paid))
    for line in [*_heldout_plan_lines(args, settings), *_calibration_plan_lines(args, settings)]:
        print(f"  {line}")
    if not args.paid:
        print("Dry run: nothing was called. Pass --paid to make these paid calls.")
        return EXIT_REFUSED
    if not plan.within_cap:
        print(f"refusing to start: the estimate ${plan.cost_usd:.2f} exceeds the cap "
              f"${plan.cap_usd:.2f}; use --limit, or raise AGENTZ_MAX_RUN_COST_USD",
              file=sys.stderr)
        return EXIT_REFUSED
    return None


def _calibration_plan_lines(args: argparse.Namespace, settings: Settings) -> list[str]:
    """What the plan says about the judge's calibration: where it comes from, its label
    source, whether ``--calibration`` would be refused at ``--paid`` (an older judge request
    format), and whether the run can be release-valid."""
    judge = getattr(args, "judge", None)
    if args.command not in ("run", "heldout", "matrix"):
        return []
    lines: list[str] = []
    blockers: list[str] = []
    agent = getattr(args, "agent", None)
    if agent and not is_paid_agent(agent):
        blockers.append(f"the agent {agent!r} is a stand-in")
    limit = getattr(args, "limit", None)
    if limit:
        blockers.append(f"--limit {limit}: a partial run")
    if args.command == "matrix":
        blockers.append("a mutation matrix gates no release")
    if judge is None:
        lines.append("calibration: none (no --judge): judged metrics would be NOT_EVALUABLE")
        blockers.append("no judge (the judged SEVERE metrics would fail the gate)")
    elif not is_paid_judge(judge):
        blockers.append(f"the judge {judge!r} is a stub backend")
    request_format = judge_request_format(judge, settings) if judge else None
    request_formats = judge_request_formats(judge, settings) if judge else None
    path: Path | None = getattr(args, "calibration", None)
    if judge is not None and path is not None:
        try:
            report = CalibrationReport.model_validate_json(path.read_text())
        except (OSError, ValueError) as exc:
            lines.append(f"calibration: {path} cannot be read ({type(exc).__name__}); the run "
                         "would stop")
            blockers.append("the calibration report cannot be read")
            report = None
        if report is not None:
            source = report.label_source or "not recorded, treated as synthetic"
            lines.append(f"calibration: reused from {path} (made by run {report.run_id or 'unknown'}"
                         f"); label source: {source}"
                         + (f"; labeller {report.labeller}" if report.labeller else ""))
            try:
                check_request_format(report, judge, request_format, request_formats)
            except CalibrationRefused as exc:
                lines.append(f"calibration: WOULD BE REFUSED with --paid (exit 3): {exc}")
                blockers.append("the calibration report would be refused")
            else:
                blocker = human_label_blocker(report, settings, request_format, request_formats)
                if blocker is not None:
                    blockers.append(blocker)
    elif judge is not None and getattr(args, "calibrate_now", False):
        try:
            manifest, items = load_calibration_set(CALIBRATION_DIR)
            _, labels = resolve_labels(getattr(args, "labels", "synthetic"), CALIBRATION_DIR,
                                       manifest, items)
            lines.append(f"calibration: made in this run (--calibrate-now) on {labels.source} "
                         "labels" + (f" ({labels.note})" if labels.note else ""))
            if labels.source != "human":
                blockers.append("the judge would be calibrated on synthetic labels")
        except LabelError as exc:
            lines.append(f"calibration: the labels cannot be used ({exc}); the run would stop")
            blockers.append("the calibration labels cannot be used")
    elif judge is not None:
        lines.append("calibration: none (neither --calibration nor --calibrate-now): judged "
                     "metrics would be NOT_EVALUABLE")
        blockers.append("no calibration report")
    if blockers:
        lines.append("release-valid: NO, whatever the results: " + "; ".join(blockers))
    else:
        lines.append("release-valid: possible (if every case runs, the dataset manifest "
                     "verifies and the gate passes)")
    return lines


def _heldout_plan_lines(args: argparse.Namespace, settings: Settings) -> list[str]:
    """The held-out access a paid run would consume (the plan itself consumes none)."""
    if args.command != "heldout":
        return []
    budget = settings.evals.heldout_access_budget
    used = ledger_count(heldout_guard.LEDGER_PATH)
    run_id = _heldout_run_id(args, settings)
    previous = ledger_entry(run_id, heldout_guard.LEDGER_PATH) if run_id else None
    if previous is not None and _resumable(args, run_id):
        what = (f"resumes stopped batch run {run_id} (access #{previous.get('access_number')}); "
                "no new access")
    elif previous is not None:
        what = (f"REFUSED: run id {run_id} already used access "
                f"#{previous.get('access_number')}; pass a new --run-id")
    elif used >= budget:
        what = "REFUSED: the split is spent"
    else:
        what = f"would consume access #{used + 1}"
    line = f"held-out: {used} of {budget} accesses used; this run {what}. This plan consumed none."
    return [line]


# --------------------------------------------------------------------- execution


class _Context:
    """Model access for one command, built only after the money gate."""

    def __init__(self, args: argparse.Namespace, settings: Settings, run_dir: Path | None):
        self.settings = settings
        self.paid_agent, self.paid_judges = _paid(args)
        self.batch = getattr(args, "mode", "live") == "batch"
        self.driver: BatchDriver | None = None
        self.access: ModelAccess | None = None
        if self.paid_agent or self.paid_judges:
            if self.batch:
                assert run_dir is not None
                import anthropic

                llm = settings.pipeline.llm
                store = BatchStore(run_dir / "batch", input_usd_per_mtok=llm.input_usd_per_mtok,
                                   output_usd_per_mtok=llm.output_usd_per_mtok,
                                   reuse=_reuse(args))
                client = anthropic.Anthropic(timeout=llm.request_timeout_s,
                                             max_retries=llm.sdk_max_retries)
                self.driver = BatchDriver(
                    store, client, cap_usd=settings.budgets.per_run_max_cost_usd,
                    assumed_output_tokens=llm.assumed_output_tokens_per_call)
                self.access = BatchModels(settings, store)
            else:
                self.access = LiveModels(settings)

    def agent(self, name: str) -> AgentSpec:
        return get_agent(name, self.settings, self.access if is_paid_agent(name) else None)

    def judge(self, name: str) -> DecisionModel:
        return get_judge(name, self.settings, self.access if is_paid_judge(name) else None)

    def rounds[T](self, label: str, final: Callable[[], T],
                  prefetch: Callable[[], object] | None = None) -> T:
        """Batch: run ``prefetch`` (default ``final``) in rounds, then ``final`` once as the
        exact final replay. Live: just ``final``."""
        if self.driver is None:
            return final()
        self.driver.run(prefetch or final, label=label)
        self.driver.store.begin_round(final=True)
        try:
            return final()
        finally:
            self.driver.store.save()


def _labels(source: LabelSource, set_dir: Path
            ) -> tuple[dict[str, Any], dict[str, list[CalibrationItem]], Any]:
    """(manifest, items carrying the chosen labels, CalibrationLabels); prints why when
    ``auto`` did not pick human labels that exist, or the labels are partial."""
    manifest, items = load_calibration_set(set_dir)
    chosen, labels = resolve_labels(source, set_dir, manifest, items)
    if labels.note:
        print(f"labels: {labels.note}")
    return manifest, chosen, labels


def _calibrate_judge(ctx: _Context, judge: DecisionModel, set_dir: Path = CALIBRATION_DIR,
                     labels_source: LabelSource = "auto") -> CalibrationReport:
    manifest, items, labels = _labels(labels_source, set_dir)
    report = ctx.rounds(
        f"calibration of {judge.name}",
        lambda: run_calibration(judge, items, ctx.settings, manifest=manifest, labels=labels),
        lambda: run_calibration(PrefetchDecision(judge), items, ctx.settings, manifest=manifest,
                                labels=labels),
    )
    return report.model_copy(update=_formats(judge.name, ctx.settings))


def _formats(judge: str, settings: Settings) -> dict[str, Any]:
    """The judge request formats a calibration report records: both tasks together, and per
    task (a change to one task's rubric then leaves the other task's calibration valid)."""
    return {"request_format_sha256": judge_request_format(judge, settings),
            "request_formats": judge_request_formats(judge, settings) or {}}


def _judge_and_calibration(
    args: argparse.Namespace, ctx: _Context
) -> tuple[DecisionModel | None, CalibrationReport | None, str | None]:
    """(judge, calibration report, path it was reused from or None if made now)."""
    if args.judge is None:
        return None, None, None
    judge = ctx.judge(args.judge)
    if args.calibration is not None:
        report = CalibrationReport.model_validate_json(args.calibration.read_text())
        check_request_format(report, args.judge, judge_request_format(args.judge, ctx.settings),
                             judge_request_formats(args.judge, ctx.settings))
        return judge, report, str(args.calibration)
    if args.calibrate_now:
        return judge, _calibrate_judge(ctx, judge,
                                       labels_source=getattr(args, "labels", "synthetic")), None
    return judge, None, None


def _run_agent(args: argparse.Namespace, ctx: _Context, spec: AgentSpec, split: SplitData,
               run_id: str | None) -> RunOutput:
    limit = getattr(args, "limit", None)
    batch_agent = ctx.driver is not None and ctx.paid_agent

    def final() -> RunOutput:
        return run_split(spec, split, ctx.settings, runs_root=args.runs_dir, run_id=run_id,
                         limit=limit, mode="batch" if batch_agent else "live")

    if not batch_agent:
        return final()
    cases = _cases(split, limit, ctx.settings)
    done: set[str] = set()

    def round_() -> None:
        for case in cases:
            if case.case_id in done:
                continue
            try:
                spec.factory(split.world).run(case.model_copy(deep=True))
            except BatchPending:
                continue
            except Exception as exc:  # noqa: BLE001 - the final replay records the crash
                who = "a held-out case" if split.aggregate_only else case.case_id
                print(f"[batch] {who} crashed in a round: {type(exc).__name__}",
                      file=sys.stderr)
            done.add(case.case_id)

    return ctx.rounds("agent", final, round_)


def _batch_run_id(args: argparse.Namespace, split: SplitData, settings: Settings) -> str:
    """Stable by default, so rerunning the same command resumes the same batch run."""
    if args.run_id:
        return str(args.run_id)
    judge = args.judge or "nojudge"
    return (f"{split.name}-{args.agent}-{judge}-batch-{args.limit or 'all'}-"
            f"{config_sha256(settings)[:8]}-{split.manifest_sha256[:8]}")


def _score(args: argparse.Namespace, settings: Settings, split: SplitData) -> int:
    run_id = getattr(args, "run_id", None)
    batch = getattr(args, "mode", "live") == "batch"
    if batch:
        run_id = _batch_run_id(args, split, settings)
        print(f"batch run {run_id}: rerun the same command to resume it")
    if batch and split.aggregate_only:
        _write_heldout_readme(args.runs_dir / str(run_id))
    ctx = _Context(args, settings, args.runs_dir / run_id if run_id else None)
    spec = ctx.agent(args.agent)
    judge, calibration, reused_from = _judge_and_calibration(args, ctx)
    out = _run_agent(args, ctx, spec, split, run_id)
    if calibration is not None and reused_from is None:
        calibration = calibration.model_copy(update={"run_id": out.manifest.run_id})
    sample: RunOutput | None = None
    live_cases = _live_cases(args, split, settings) if batch else []
    if live_cases:
        # One cap for the whole run: the live sample may spend only what the batch rounds
        # left of it, and the judge's batch rounds afterwards count what the sample spent.
        cap = settings.budgets.per_run_max_cost_usd
        spent = ctx.driver.spent_usd if ctx.driver is not None else 0.0
        live = LiveModels(settings, cap_usd=max(0.0, cap - spent))
        sample = run_split(get_agent(args.agent, settings, live), split, settings,
                           runs_root=args.runs_dir, run_id=f"{out.manifest.run_id}-live-sample",
                           limit=len(live_cases), cases=live_cases, mode="live")
        if ctx.driver is not None:
            ctx.driver.other_spent_usd += sample.manifest.usage.cost_usd
        print(f"live latency sample: {sample.manifest.cases_run} case(s), "
              f"${sample.manifest.usage.cost_usd:.4f} (its cap: ${max(0.0, cap - spent):.2f}, "
              f"the per-run cap ${cap:.2f} less ${spent:.4f} spent in batch)")
    identity = judge_identity(args.judge, settings) if args.judge else None

    def score(j: DecisionModel | None) -> Scorecard:
        return evaluate(out, split, settings, judge=j, calibration=calibration,
                        latency_sample=sample, judge_identity=identity,
                        calibration_reused_from=reused_from)

    card = ctx.rounds("judge", lambda: score(judge),
                      lambda: score(PrefetchDecision(judge) if judge is not None else None))
    if ctx.paid_agent or ctx.paid_judges:
        usage: dict[str, ModelUsage] = {}
        steps: dict[str, dict[str, ModelUsage]] = {}
        if ctx.paid_agent:
            usage["agent"] = out.manifest.usage
            steps["agent"] = (step_usage_from_store(ctx.driver.store.root)
                              if ctx.driver is not None else step_usage_from_records(out.records))
        if ctx.paid_judges:
            usage["judge"] = card.judge.usage
            if calibration is not None and reused_from is None:
                usage["calibration"] = calibration.usage
        update_usage_profile(usage, run_id=out.manifest.run_id, path=_profile_path(args),
                             steps=steps)
    assert out.run_dir is not None
    store = ctx.driver.store if ctx.driver is not None else None
    if store is not None and card.usage is not None:
        from agentz.evals.rebuild import reused_usage_from_batch_store

        reused = reused_usage_from_batch_store(store.root, settings)
        if reused:
            card = card.model_copy(update={"usage": with_reused(card.usage, reused)})
    if store is not None and store.reuse is not None:
        summary = store.reuse.summary()
        store.log("reused", **summary)
        note = (f"Reused stored answers from {summary['source']} (requests identical byte for "
                f"byte; not paid again): {store.reused_answers} model answer(s) in this run's "
                f"store; imported by this invocation: model {summary['model_answers'] or {}}, "
                f"cached decisions {summary['decision_answers'] or {}}.")
        print(note)
        card = card.model_copy(update={"notes": [*card.notes, note]})
    if calibration is not None:
        (out.run_dir / CALIBRATION_FILE).write_text(calibration.model_dump_json(indent=2) + "\n")
    _, md = write_scorecard(card, out.run_dir)
    print(f"{card.gate.verdict.value}: scorecard at {md}")
    for line in card.gate.failures + card.gate.release_blockers:
        print(f"  - {line}")
    return card.gate.exit_code


HELDOUT_README = (
    "HELD-OUT RUN: aggregate-only. The batch/ folder keeps every request and answer of this "
    "run, case by case, only so that the run can be resumed and audited. Do not read it (nor "
    "anything per case in this folder) during development: that would spend the held-out "
    "split. The record is scorecard.md / scorecard.json; 'agentz eval report' refuses this "
    "run.\n")


def _write_heldout_readme(run_dir: Path) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    readme = run_dir / "README.txt"
    if not readme.is_file():
        readme.write_text(HELDOUT_README, encoding="utf-8")


def _heldout_run_id(args: argparse.Namespace, settings: Settings) -> str:
    """The run id a held-out access is recorded under (known before the split is opened).
    Batch: stable by default, so rerunning the same command resumes the same run."""
    if args.run_id:
        return str(args.run_id)
    if getattr(args, "mode", "live") == "batch":
        sha = hashlib.sha256((heldout_guard.HELDOUT_DIR / "MANIFEST.json").read_bytes()
                             ).hexdigest()
        return (f"heldout-{args.agent}-{args.judge or 'nojudge'}-batch-all-"
                f"{config_sha256(settings)[:8]}-{sha[:8]}")
    return f"heldout-{args.agent}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"


def _resumable(args: argparse.Namespace, run_id: str) -> bool:
    """A batch run under this id that has not finished (no scorecard yet)."""
    return (getattr(args, "mode", "live") == "batch"
            and not (args.runs_dir / run_id / "scorecard.json").is_file())


def _heldout(args: argparse.Namespace, settings: Settings) -> int:
    """Open the held-out split for one run (one ledgered access per run id; resuming a
    stopped batch run consumes none), then score it like ``run``."""
    run_id = _heldout_run_id(args, settings)
    _precheck_judge(args, settings)  # a refusal here must not cost a held-out access
    split = open_heldout(args.reason, settings, ledger=heldout_guard.LEDGER_PATH,
                         directory=heldout_guard.HELDOUT_DIR, run_id=run_id, mode=args.mode,
                         resumable=_resumable(args, run_id))
    a = split.access
    assert a is not None
    if a.resumed:
        print(f"held-out: resuming run {run_id} under access #{a.access_number} of {a.budget}; "
              "no new access consumed")
    else:
        print(f"held-out: access #{a.access_number} of {a.budget} consumed for run {run_id}")
    args.run_id = run_id
    return _score(args, settings, split)


def _precheck_judge(args: argparse.Namespace, settings: Settings) -> None:
    """Raise now what ``_judge_and_calibration`` would raise later: a ``--calibration``
    report with another judge request format (``CalibrationRefused``), or calibration
    labels that cannot be used (``LabelError``). Reads files only."""
    if args.judge is None:
        return
    if args.calibration is not None:
        report = CalibrationReport.model_validate_json(args.calibration.read_text())
        check_request_format(report, args.judge, judge_request_format(args.judge, settings),
                             judge_request_formats(args.judge, settings))
    elif args.calibrate_now:
        manifest, items = load_calibration_set(CALIBRATION_DIR)
        resolve_labels(getattr(args, "labels", "synthetic"), CALIBRATION_DIR, manifest, items)


_HELDOUT_CASE_ID = re.compile(r"\bH-\d{5}\b")


def _say(args: argparse.Namespace, message: str) -> None:
    """An error line on stderr; a held-out command never prints a case id."""
    if getattr(args, "command", None) == "heldout":
        message = _HELDOUT_CASE_ID.sub("H-?????", message)
    print(message, file=sys.stderr)


def _gate(args: argparse.Namespace, settings: Settings) -> int:
    card = Scorecard.model_validate_json((args.run_dir / "scorecard.json").read_text())
    gate = apply_gate(card.metrics, release_blockers=card.gate.release_blockers,
                      waivers=dict(settings.evals.waivers))
    print(scorecard_markdown(card.model_copy(update={"gate": gate})))
    return gate.exit_code


def _calibrate(args: argparse.Namespace, settings: Settings) -> int:
    if args.generate:
        if (args.set_dir / SOURCE_FILE).is_file():
            manifest = write_calibration_set_v2(args.set_dir)
        else:
            manifest = write_calibration_set(args.set_dir)
        composition = {task: {k: v for k, v in c.items() if k != "recipes"}
                       for task, c in manifest["composition"].items()}
        print(f"wrote calibration set to {args.set_dir}: {composition}")
        return EXIT_PASS
    if args.judge is None:
        print("calibrate needs --judge (or --generate)", file=sys.stderr)
        return EXIT_HARNESS_ERROR
    ctx = _Context(args, settings, args.runs_dir / f"calibration-{args.judge}-batch")
    judge = ctx.judge(args.judge)
    report = _calibrate_judge(ctx, judge, args.set_dir, args.labels)
    report = report.model_copy(update={"run_id": f"calibration-{args.judge}"})
    if ctx.paid_judges:
        update_usage_profile({"calibration": report.usage}, run_id=f"calibration-{args.judge}",
                             path=_profile_path(args))
    out = args.out or args.runs_dir / f"calibration-{args.judge}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.model_dump_json(indent=2) + "\n")
    _print_calibration(report, out)
    return EXIT_PASS if report.usable else EXIT_FAIL


def _print_calibration(report: CalibrationReport, out: Path) -> None:
    for purpose, r in report.purposes.items():
        print(f"{purpose}: n {r.n} kappa {r.kappa} CI {r.kappa_interval} usable={r.usable} "
              f"{' '.join(r.reasons)}")
    if report.purposes and not report.usable:
        usable = [p for p, r in report.purposes.items() if r.usable]
        print("per-task usability: the judge may be used for "
              + (", ".join(usable) if usable else "no task")
              + " (each judged metric depends only on its own task's calibration); exit 1")
    if report.label_source == "human":
        print(f"labels: human ({report.label_provenance}), labeller {report.labeller}, "
              f"human_labels.jsonl sha256 {report.human_labels_sha256}")
    print(f"WARNING: {report.warning}" if report.warning else "human-labelled set")
    print(f"report at {out}")


def _calibration_out(args: argparse.Namespace, source: Path, label_source: str) -> Path:
    """--out as a file, or (an existing directory, or a path without a suffix) a directory
    that gets ``calibration.json``."""
    out: Path | None = args.out
    if out is None:
        return args.runs_dir / f"calibration-{args.judge}-{label_source}-from-{source.name}.json"
    if out.is_dir() or (not out.exists() and not out.suffix):
        return out / CALIBRATION_FILE
    return out


def _calibrate_from_stored(args: argparse.Namespace, settings: Settings) -> int:
    """``calibrate --reuse-from <run>``: the calibration report from the judge answers a
    finished batch run stored, replayed read-only (``ReplayModels``): no vendor client, no
    model call, nothing written under the run. Every request must match a stored one byte
    for byte; if any answer is missing it says how many and writes nothing (exit 3)."""
    from agentz.evals.access import ReplayModels

    source: Path = args.reuse_from
    if args.generate or args.judge is None:
        print("calibrate --reuse-from needs --judge (and no --generate)", file=sys.stderr)
        return EXIT_HARNESS_ERROR
    if not is_paid_judge(args.judge):
        print(f"calibrate --reuse-from replays a paid judge's stored answers; judge "
              f"{args.judge!r} makes no paid calls: calibrate it without --reuse-from",
              file=sys.stderr)
        return EXIT_HARNESS_ERROR
    root = source / "batch" if (source / "batch").is_dir() else source
    if not (root / "results").is_dir() or not (root / "requests").is_dir():
        print(f"calibrate: {source} has no batch store (results/ and requests/)",
              file=sys.stderr)
        return EXIT_HARNESS_ERROR
    manifest, items, labels = _labels(args.labels, args.set_dir)
    out = _calibration_out(args, source, labels.source)
    if _within(out, source):
        print("calibrate: --out must be outside the run directory it reuses", file=sys.stderr)
        return EXIT_HARNESS_ERROR
    llm = settings.pipeline.llm
    store = BatchStore(root, input_usd_per_mtok=llm.input_usd_per_mtok,
                       output_usd_per_mtok=llm.output_usd_per_mtok, read_only=True)
    access = ReplayModels(settings, store)

    store.begin_round(final=True)
    probe = get_judge(args.judge, settings, access)
    missing: list[str] = []
    for purpose, group in items.items():
        for item in group:
            try:
                ask_judge(probe, purpose, item.item_id, item.state, settings)  # type: ignore[arg-type]
            except MissingAnswer:
                missing.append(item.item_id)
    total = sum(len(g) for g in items.values())
    if missing:
        return _calibrate_missing(args, settings, source, items, missing)

    store.begin_round(final=True)
    judge = get_judge(args.judge, settings, access)
    report = run_calibration(judge, items, settings, manifest=manifest, labels=labels)
    run_manifest = source / "manifest.json"
    run_id = (json.loads(run_manifest.read_text()).get("run_id") if run_manifest.is_file()
              else None) or source.name
    report = report.model_copy(update={"run_id": run_id, **_formats(args.judge, settings)})
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report.model_dump_json(indent=2) + "\n")
    print(f"calibrated from {total} stored answers of run {run_id} ({source}); no model was "
          f"called (the answers cost {report.usage.cost_usd:.4f} USD when that run made them)")
    _print_calibration(report, out)
    return EXIT_PASS if report.usable else EXIT_FAIL


def _missing_out_dir(args: argparse.Namespace, source: Path) -> Path | None:
    """The directory a calibration that asks the missing answers writes to (its batch store
    and calibration.json); ``None`` when --out names a file."""
    out: Path | None = args.out
    if out is None:
        return args.runs_dir / f"calibration-{args.judge}-{args.set_dir.name}-from-{source.name}"
    if out.is_dir() or (not out.exists() and not out.suffix):
        return out
    return None


def _calibrate_missing(args: argparse.Namespace, settings: Settings, source: Path,
                       items: dict[str, list[CalibrationItem]], missing: list[str]) -> int:
    """``calibrate --reuse-from`` when some answers are not stored in the source: plan the
    calls for exactly those (stop without --paid, exit 3); with --mode batch --paid ask
    them under the spend gate and cap, in a batch store under --out that imports every
    stored answer it can reuse (cost 0 here), then calibrate on all of them."""
    total = sum(len(g) for g in items.values())
    wanted = set(missing)
    missing_items = {p: [i for i in g if i.item_id in wanted] for p, g in items.items()}
    missing_items = {p: g for p, g in missing_items.items() if g}
    per_task = ", ".join(f"{p} {len(g)}" for p, g in missing_items.items())
    print(f"calibrate: {len(missing)} of {total} calibration answers are not stored in {source} "
          f"({per_task}); the other {total - len(missing)} are reused from it, not paid again.")
    out_dir = _missing_out_dir(args, source)
    if out_dir is None:
        print("calibrate: --out must be a directory when answers are missing (it keeps the "
              "batch store and calibration.json)", file=sys.stderr)
        return EXIT_REFUSED
    if _within(out_dir, source):
        print("calibrate: --out must be outside the run directory it reuses", file=sys.stderr)
        return EXIT_REFUSED
    mode = getattr(args, "mode", "live")
    plan = plan_paid_run(settings, split=None, cases=[], agent_factory=None,
                         judge=args.judge, calibration_items=missing_items, mode="batch",
                         paid_agent=False, paid_judge=True, profile_path=_profile_path(args))
    print(format_plan(plan, paid=args.paid))
    print(f"  answers: every answer (reused and new) is stored under {out_dir / 'batch'}; "
          f"'calibrate --reuse-from {out_dir}' replays them all later with no model call.")
    if not args.paid:
        print("Dry run: nothing was called. Pass --mode batch --paid to make these paid calls.")
        return EXIT_REFUSED
    if mode != "batch":
        print("calibrate: asking the missing answers needs --mode batch (the answers must be "
              "stored to be replayed); nothing was called.", file=sys.stderr)
        return EXIT_REFUSED
    if not plan.within_cap:
        print(f"refusing to start: the estimate ${plan.cost_usd:.2f} exceeds the cap "
              f"${plan.cap_usd:.2f}; raise AGENTZ_MAX_RUN_COST_USD", file=sys.stderr)
        return EXIT_REFUSED
    ctx = _Context(args, settings, out_dir)  # batch store with reuse=ReuseSource(source)
    judge = ctx.judge(args.judge)
    report = _calibrate_judge(ctx, judge, args.set_dir, args.labels)
    report = report.model_copy(update={"run_id": out_dir.name})
    assert ctx.driver is not None
    store = ctx.driver.store
    if store.reuse is not None:
        summary = store.reuse.summary()
        store.log("reused", **summary)
        print(f"reused {store.reused_answers} stored answer(s) from {source} (not paid again); "
              f"paid in this run: ${store.spent_usd:.4f}")
    out = out_dir / CALIBRATION_FILE
    out_dir.mkdir(parents=True, exist_ok=True)
    out.write_text(report.model_dump_json(indent=2) + "\n")
    _print_calibration(report, out)
    return EXIT_PASS if report.usable else EXIT_FAIL


def _bakeoff(args: argparse.Namespace, settings: Settings) -> int:
    names = [n.strip() for n in args.judges.split(",") if n.strip()]
    if len(names) < 2:
        raise ValueError("a bake-off needs at least two judges")
    ctx = _Context(args, settings, args.runs_dir / f"bakeoff-{'-'.join(names)}-batch")
    manifest, items, labels = _labels(args.labels, args.set_dir)
    judges = {n: ctx.judge(n) for n in names}
    rows, _ = ctx.rounds(
        "bake-off",
        lambda: bakeoff(judges, items, settings, manifest=manifest, labels=labels),
        lambda: bakeoff({n: PrefetchDecision(j) for n, j in judges.items()}, items, settings,
                        manifest=manifest, labels=labels),
    )
    table = bakeoff_markdown(rows, labels)
    if args.out:
        args.out.write_text(table)
    print(table)
    return EXIT_PASS


def _matrix(args: argparse.Namespace, settings: Settings) -> int:
    split = load_split(args.split_dir)
    ctx = _Context(args, settings, None)
    judge, calibration, _ = _judge_and_calibration(args, ctx)
    spec = ctx.agent(args.agent)
    if spec.mutant is None:  # result-editing wrappers (the reference fixture agent)
        base, rows = run_matrix(spec, split, settings, judge=judge, calibration=calibration)
        print(f"baseline gate: {base.gate.verdict.value}")
        for r in rows:
            print(f"{'ok ' if r.ok else 'BAD'} {r.defect}: {r.metric} {r.baseline_status.value} "
                  f"-> {r.variant_status.value}; gate {r.variant_gate.value}")
        return EXIT_PASS if all(r.ok for r in rows) else EXIT_FAIL
    base, mrows = run_mutation_matrix(spec, split, settings, judge=judge,
                                      calibration=calibration)
    print(f"baseline gate: {base.gate.verdict.value}")
    print(matrix_table(mrows), end="")
    return EXIT_PASS if all(r.ok for r in mrows) else EXIT_FAIL


def _within(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


def _is_heldout_run(run_dir: Path) -> bool:
    for name in ("manifest.json", "scorecard.json"):
        path = run_dir / name
        try:
            data = json.loads(path.read_text()) if path.is_file() else {}
        except (OSError, ValueError):
            continue
        run = data.get("run", data) if isinstance(data, dict) else {}
        if isinstance(run, dict) and (run.get("aggregate_only") or run.get("split") == "heldout"):
            return True
    return (run_dir / "README.txt").is_file() and "HELD-OUT RUN" in (
        run_dir / "README.txt").read_text(encoding="utf-8")


def _report(args: argparse.Namespace, settings: Settings) -> int:
    from agentz.evals.rebuild import rebuild_scorecard

    run_dir: Path = args.run_dir
    out_dir: Path | None = args.out
    if _is_heldout_run(run_dir):
        print(f"report: {run_dir} is a held-out run, which is aggregate-only. 'report' rebuilds "
              "a scorecard case by case from stored answers, so it refuses a held-out run and "
              "prints nothing per case; its scorecard.md is the record ('agentz eval gate "
              "--run-dir' re-applies the gate to it).", file=sys.stderr)
        return EXIT_HARNESS_ERROR
    if _within(run_dir, RUNS_ROOT):
        if out_dir is None:
            print(f"report: {run_dir} is under {RUNS_ROOT}; pass --out <dir> so its files are "
                  "never overwritten", file=sys.stderr)
            return EXIT_HARNESS_ERROR
        if _within(out_dir, run_dir):
            print("report: --out must be outside the run directory", file=sys.stderr)
            return EXIT_HARNESS_ERROR
    out_dir = out_dir or run_dir
    if not (run_dir / "manifest.json").is_file() or not (run_dir / "results.jsonl").is_file():
        print(f"report: {run_dir} has no manifest.json and results.jsonl", file=sys.stderr)
        return EXIT_HARNESS_ERROR
    try:
        rebuilt = rebuild_scorecard(run_dir, settings, judge_name=args.judge,
                                    calibration_path=args.calibration,
                                    split_dir=args.split_dir, set_dir=args.set_dir,
                                    labels=args.labels)
    except MissingAnswer as exc:
        print(f"report: an answer the scorecard needs is not on disk, so nothing was rebuilt "
              f"and no model was called: {exc}", file=sys.stderr)
        return EXIT_HARNESS_ERROR
    except ValidationError as exc:
        print(f"report: the stored results of {run_dir} do not load as today's case results "
              "(a run recorded before reasons were typed on 2026-12-19 has reasons without a "
              "kind); nothing was rebuilt, and its stored scorecard stays the record: "
              f"{exc.errors()[0]['loc']} {exc.errors()[0]['msg']}", file=sys.stderr)
        return EXIT_HARNESS_ERROR
    card = rebuilt.card
    out_dir.mkdir(parents=True, exist_ok=True)
    if rebuilt.calibration is not None:
        (out_dir / CALIBRATION_FILE).write_text(
            rebuilt.calibration.model_dump_json(indent=2) + "\n")
    _, md = write_scorecard(card, out_dir)
    if args.profile is not None:
        usage = {"agent": card.run.usage, "judge": card.judge.usage}
        if rebuilt.calibrated_in_run and rebuilt.calibration is not None:
            usage["calibration"] = rebuilt.calibration.usage
        steps = ({"agent": step_usage_from_store(run_dir / "batch")}
                 if (run_dir / "batch").is_dir() else {})
        update_usage_profile(usage, run_id=card.run.run_id, path=args.profile, steps=steps)
        print(f"usage profile updated: {args.profile}")
    print(f"{card.gate.verdict.value}: rebuilt scorecard at {md}")
    return card.gate.exit_code


def _label(args: argparse.Namespace, settings: Settings) -> int:
    if args.label_command == "export":
        if args.round_no is not None and args.only is None:
            print("label export: --round goes with --only", file=sys.stderr)
            return EXIT_HARNESS_ERROR
        path = export_page(args.out, set_dir=args.set_dir, seed=settings.evals.seed,
                           only=args.only, round_no=args.round_no)
        print(f"labelling page at {path}")
        then = (" --grounding-from <the earlier set>" if args.only == "explainability" else "")
        print("Open it in a browser (no network needed), label every item, then export the "
              f"labels and run: agentz eval label import <exported file>{then}")
        return EXIT_PASS
    ev = settings.evals
    result = import_labels(
        args.file, set_dir=args.set_dir, allow_partial=args.allow_partial, replace=args.replace,
        grounding_from=args.grounding_from,
        min_items={"grounding": ev.calibration_min_grounding_items,
                   "explainability": ev.calibration_min_explainability_items})
    print(report_text(result.report))
    print(f"labels at {result.labels_path}; summary at {result.report_path}")
    print(f"MANIFEST.json records human_labels.jsonl sha256 "
          f"{hashlib.sha256(result.labels_path.read_bytes()).hexdigest()}")
    return EXIT_PASS


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        settings = load_settings()
        if args.command == "report":  # reads disk only: no plan, no money gate
            return _report(args, settings)
        if args.command == "label":  # no model at all
            return _label(args, settings)
        if args.command == "calibrate" and args.reuse_from is not None:
            return _calibrate_from_stored(args, settings)  # stored answers only
        stop = _money_gate(args, settings)
        if stop is not None:
            return stop
        if args.command == "run":
            return _score(args, settings, load_split(args.split_dir))
        if args.command == "heldout":
            return _heldout(args, settings)
        if args.command == "gate":
            return _gate(args, settings)
        if args.command == "calibrate":
            return _calibrate(args, settings)
        if args.command == "bakeoff":
            return _bakeoff(args, settings)
        return _matrix(args, settings)
    except BatchControl as exc:
        _say(args, f"batch replay stopped: {type(exc).__name__}: {exc}")
        return EXIT_HARNESS_ERROR
    except CalibrationRefused as exc:
        _say(args, f"--calibration refused: {exc}")
        return EXIT_HARNESS_ERROR
    except LabelError as exc:
        _say(args, f"labels: {exc}")
        return EXIT_HARNESS_ERROR
    except (HeldoutReasonMissing, HeldoutBudgetExceeded, HeldoutRunIdUsed) as exc:
        _say(args, f"held-out: {exc}")
        return EXIT_HARNESS_ERROR
    except BatchError as exc:
        _say(args, f"batch run stopped: {exc}")
        return EXIT_HARNESS_ERROR
    except Exception as exc:  # noqa: BLE001 - any harness failure maps to exit code 3
        _say(args, f"harness error: {type(exc).__name__}: {exc}")
        return EXIT_HARNESS_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
