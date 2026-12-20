"""Builds docs/prototype/report.html from the build record and the stored scorecards.

Run from the repo root:  python3 docs/prototype/records/report/build_report.py

Tables of failures, findings, decisions and checks are read from build-record.md, so the
report cannot drift from the record. Chart figures come from the six stored scorecards
(records/paid-run-N/scorecard.json and records/heldout-run-1/scorecard.json), from the
stored judge calibrations against the owner's labels (records/labels-round-N/) or, where a figure is not in a scorecard, from the
record's own tables; each such figure names its source below. No network, no model calls.
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # docs/prototype
RECORD = (ROOT / "build-record.md").read_text()
OUT = ROOT / "report.html"


# ----------------------------------------------------------------- markdown helpers

def inline(md: str) -> str:
    """Inline markdown of a table cell -> HTML (code, bold, links)."""
    out = html.escape(md.strip(), quote=False)
    out = re.sub(r"`([^`]+)`", r"<code>\1</code>", out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', out)
    return out


def record_table(heading: str) -> tuple[list[str], list[list[str]]]:
    """The markdown table whose header row starts with ``heading``."""
    lines = RECORD.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(heading))
    rows: list[list[str]] = []
    for line in lines[start:]:
        if line.startswith("|"):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
        elif rows:
            break
    return rows[0], rows[2:]


def table(head: list[str], rows: list[list[str]], *, raw: bool = False, cls: str = "") -> str:
    conv = (lambda c: c) if raw else inline
    th = "".join(f"<th>{conv(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{conv(c)}</td>" for c in r) + "</tr>" for r in rows)
    return (f'<div class="tablewrap"><table class="{cls}"><thead><tr>{th}</tr></thead>'
            f"<tbody>{body}</tbody></table></div>")


def status(word: str) -> str:
    """Status never by colour alone: icon + label."""
    w = word.upper()
    if w.startswith("PASS"):
        return f'<span class="st good">✓ {html.escape(word)}</span>'
    if w.startswith("FAIL"):
        return f'<span class="st crit">✕ {html.escape(word)}</span>'
    return f'<span class="st na">– {html.escape(word)}</span>'


# ------------------------------------------------------------------------- figures

RUNS: dict = {n: json.loads((ROOT / f"records/paid-run-{n}/scorecard.json").read_text())
              for n in (1, 2, 3, 4, 5)}
RUNS["H"] = json.loads((ROOT / "records/heldout-run-1/scorecard.json").read_text())


def metric(n, name: str) -> dict:
    return next(m for m in RUNS[n]["metrics"] if m["name"] == name)


def status_counts(n) -> dict[str, int]:
    return {s: sum(1 for m in RUNS[n]["metrics"] if m["status"] == s)
            for s in ("PASS", "NOT_EVALUABLE", "FAIL")}


RUN_LABELS = ["Run 1", "Run 2", "Run 3", "Run 4", "Run 5", "Held-out"]
RUN_KEYS = [1, 2, 3, 4, 5, "H"]

# Tests passing after each stage. Source: build-record.md section 3 and section 9
# (each figure from a suite run by the orchestrator, except 183 and 348: agent reports).
TESTS = [("Phase 1", 84), ("Typed questions", 183), ("Evals", 348), ("Pipeline", 381),
         ("Integration", 416), ("Reporting fixes", 424), ("Typed reasons", 443),
         ("Test-setup fixes", 466), ("Judge fix", 500), ("Labelling page", 523),
         ("Held-out set", 541), ("Calibration v2", 572)]

# Cost of each paid run in USD: plan printed before the run, and the run's own figures
# for the requests it paid for. Source: build-record.md sections 7, 7b, 7c, 7d; run 5
# and the held-out run from section 9 (19:04 to 20:13) and their scorecards' usage.
PLAN = [14.11, 28.90, 10.32, 7.51, 3.32, 32.83]
REAL = [3.58, 17.75, 11.18, 5.91, 1.45, 20.71]
PARTS = ["Judge calibration", "Agent", "Judge", "Live latency sample"]
SPLIT = [[1.53, 0.67, 0.83, 0.56], [0.0, 14.15, 2.85, 0.74],
         [0.0, 7.43, 2.94, 0.82], [1.21, 0.01, 2.38, 2.31],
         [0.0, 0.0, 1.45, 0.0], [0.0, 15.86, 2.50, 2.34]]
# Paid calls outside the six runs. Source: build-record.md section 9.
OTHER_SPEND = [("Four single cases, run live", 0.15),
               ("Judge answers for calibration set v2 (120 items)", 0.61),
               ("Judge answers after the rule change (120 items)", 0.56)]

# Judge calibration against synthetic labels: kappa and its 95% range.
# Source: build-record.md sections 7 (Jev, accidental run) and 7d (Claude, old and new).
KAPPA = [("Grounding", "Claude judge, first format", 0.994, 0.981, 1.000),
         ("Grounding", "Claude judge, final format", 0.970, 0.941, 0.994),
         ("Grounding", "Jev as judge", 0.91, 0.87, 0.95),
         ("Explainability", "Claude judge, first format", 0.788, 0.701, 0.873),
         ("Explainability", "Claude judge, final format", 0.827, 0.744, 0.901),
         ("Explainability", "Jev as judge", 0.59, 0.49, 0.70)]


def _cal(path: str, task: str) -> dict:
    return json.loads((ROOT / path).read_text())["purposes"][task]


# Judge calibration against the owner's labels, read from the stored calibration reports.
_R1 = "records/labels-round-1/calibration-against-round-1-labels.json"
_R2 = "records/labels-round-2/calibration-against-round-2-labels.json"
_R3 = "records/labels-round-2/calibration-after-rule-change.json"
HUMAN_CAL = [("Grounding", "Owner's labels, 255 items", _cal(_R3, "grounding")),
             ("Explainability", "Round 1, template items", _cal(_R1, "explainability")),
             ("Explainability", "Round 2, real items, first rule", _cal(_R2, "explainability")),
             ("Explainability", "Round 2, real items, final rule", _cal(_R3, "explainability"))]
HUMAN_KAPPA = [(t, name, c["kappa"], c["kappa_interval"][0], c["kappa_interval"][1])
               for t, name, c in HUMAN_CAL]


def grounding_rows() -> list[tuple[str, int, int, int, int]]:
    """(run, supported, judged, unusable, asked) from the scorecards."""
    rows = []
    for n in (1, 2, 3, 4):
        g = metric(n, "grounding_judged")
        unusable = (g.get("unsure") or 0) + (g.get("not_evaluated") or 0)
        rows.append((RUN_LABELS[n - 1], g["count"], g["n"], unusable, g["n"] + unusable))
    return rows


# -------------------------------------------------------------------------- charts

def tip(text: str) -> str:
    return f'data-tip="{html.escape(text, quote=True)}"'


def col_path(x: float, y: float, w: float, h: float, r: float = 4) -> str:
    """Column: rounded data end at the top, square at the baseline."""
    r = min(r, w / 2, h)
    return (f"M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
            f"H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{y + h:.1f} Z")


def bar_path(x: float, y: float, w: float, h: float, r: float = 4) -> str:
    """Horizontal bar: rounded data end at the right, square at the baseline."""
    r = min(r, h / 2, w)
    return (f"M{x:.1f},{y:.1f} H{x + w - r:.1f} Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} "
            f"V{y + h - r:.1f} Q{x + w:.1f},{y + h:.1f} {x + w - r:.1f},{y + h:.1f} H{x:.1f} Z")


def svg(w: int, h: int, body: str, label: str) -> str:
    return (f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{html.escape(label, quote=True)}" '
            f'class="chart">{body}</svg>')


def y_axis(x0: float, x1: float, y0: float, y1: float, ticks: list[float], vmax: float,
           fmt) -> str:
    out = []
    for t in ticks:
        y = y1 - (y1 - y0) * t / vmax
        cls = "base" if t == 0 else "grid"
        out.append(f'<line x1="{x0}" x2="{x1}" y1="{y:.1f}" y2="{y:.1f}" class="{cls}"/>')
        out.append(f'<text x="{x0 - 8}" y="{y + 4:.1f}" class="tick" text-anchor="end">{fmt(t)}</text>')
    return "".join(out)


def ref_line(x0: float, x1: float, y: float, text: str) -> str:
    """Dashed reference line across the plot; its name and number sit in the right margin."""
    words = text.split(" ", 1)
    label = "".join(f'<text x="{x1 + 6}" y="{y - 2 + 13 * i:.1f}" class="tick">{html.escape(w)}</text>'
                    for i, w in enumerate(words))
    return f'<line x1="{x0}" x2="{x1}" y1="{y:.1f}" y2="{y:.1f}" class="ref"/>{label}'


def columns(data: list[tuple[str, float]], *, vmax: float, ticks: list[float], fmt, label: str,
            tipfmt, label_idx: set[int] | None = None, ref: tuple[float, str] | None = None,
            valfmt=None, w: int = 720, h: int = 300, bottom: int = 46) -> str:
    valfmt = valfmt or fmt
    x0, x1, y0, y1 = 56, w - (74 if ref else 16), 28, h - bottom
    band = (x1 - x0) / len(data)
    bw = min(24, band * 0.6)
    out = [y_axis(x0, x1, y0, y1, ticks, vmax, fmt)]
    for i, (name, v) in enumerate(data):
        bh = (y1 - y0) * v / vmax
        bx = x0 + band * i + (band - bw) / 2
        out.append(f'<path d="{col_path(bx, y1 - bh, bw, bh)}" class="s1"/>')
        if label_idx is None or i in label_idx:
            out.append(f'<text x="{bx + bw / 2:.1f}" y="{y1 - bh - 7:.1f}" class="val" '
                       f'text-anchor="middle">{valfmt(v)}</text>')
        for j, part in enumerate(name.split("\n")):
            out.append(f'<text x="{bx + bw / 2:.1f}" y="{y1 + 17 + 13 * j}" class="tick" '
                       f'text-anchor="middle">{html.escape(part)}</text>')
        out.append(f'<rect x="{x0 + band * i:.1f}" y="{y0}" width="{band:.1f}" '
                   f'height="{y1 - y0}" class="hit" {tip(tipfmt(name.replace(chr(10), " "), v))}/>')
    if ref:
        out.append(ref_line(x0, x1, y1 - (y1 - y0) * ref[0] / vmax, ref[1]))
    return svg(w, h, "".join(out), label)


def grouped(groups: list[str], series: list[tuple[str, list[float]]], *, vmax: float,
            ticks: list[float], fmt, label: str, ref: tuple[float, str] | None = None,
            w: int = 720, h: int = 320) -> str:
    x0, x1, y0, y1 = 56, w - 16, 30, h - 40
    band = (x1 - x0) / len(groups)
    bw, gap = 24, 2
    out = [y_axis(x0, x1, y0, y1, ticks, vmax, fmt)]
    for i, g in enumerate(groups):
        gx = x0 + band * i + (band - (bw * len(series) + gap * (len(series) - 1))) / 2
        for k, (sname, vals) in enumerate(series):
            v = vals[i]
            bh = (y1 - y0) * v / vmax
            bx = gx + k * (bw + gap)
            out.append(f'<path d="{col_path(bx, y1 - bh, bw, bh)}" class="s{k + 1}"/>')
            out.append(f'<text x="{bx + bw / 2:.1f}" y="{y1 - bh - 7:.1f}" class="val" '
                       f'text-anchor="{"end" if k == 0 else "start"}" '
                       f'dx="{4 if k == 0 else -4}">{fmt(v)}</text>')
            out.append(f'<rect x="{bx - 1:.1f}" y="{y0}" width="{bw + 2}" height="{y1 - y0}" '
                       f'class="hit" {tip(f"{g}: {sname} {fmt(v)}")}/>')
        out.append(f'<text x="{x0 + band * (i + 0.5):.1f}" y="{y1 + 18}" class="tick" '
                   f'text-anchor="middle">{html.escape(g)}</text>')
    if ref:
        out.append(ref_line(x0, x1, y1 - (y1 - y0) * ref[0] / vmax, ref[1]))
    return svg(w, h, "".join(out), label)


def legend(items: list[tuple[str, str]]) -> str:
    return '<div class="legend">' + "".join(
        f'<span><i class="sw {cls}"></i>{html.escape(name)}</span>' for cls, name in items
    ) + "</div>"


def stacked_h(rows: list[str], parts: list[str], values: list[list[float]], *, vmax: float,
              ticks: list[float], fmt, label: str, totals: list[float], w: int = 720) -> str:
    rh = 44
    x0, x1, y0 = 64, w - 70, 12
    h = y0 + rh * len(rows) + 30
    scale = (x1 - x0) / vmax
    out = []
    for t in ticks:
        x = x0 + t * scale
        out.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{y0}" y2="{h - 26}" '
                   f'class="{"base" if t == 0 else "grid"}"/>')
        out.append(f'<text x="{x:.1f}" y="{h - 8}" class="tick" text-anchor="middle">{fmt(t)}</text>')
    for i, r in enumerate(rows):
        y = y0 + rh * i + (rh - 24) / 2
        x = x0
        shown = [(k, v) for k, v in enumerate(values[i]) if v > 0]
        for pos, (k, v) in enumerate(shown):
            bw = v * scale
            draw = max(bw - (2 if pos < len(shown) - 1 else 0), 1)  # 2px surface gap
            if pos == len(shown) - 1:
                out.append(f'<path d="{bar_path(x, y, draw, 24)}" class="s{k + 1}"/>')
            else:
                out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{draw:.1f}" height="24" class="s{k + 1}"/>')
            out.append(f'<rect x="{x:.1f}" y="{y - 8:.1f}" width="{max(bw, 6):.1f}" height="40" '
                       f'class="hit" {tip(f"{r}: {parts[k]} {fmt(v)}")}/>')
            x += bw
        out.append(f'<text x="{x + 8:.1f}" y="{y + 16:.1f}" class="val">{fmt(totals[i])}</text>')
        out.append(f'<text x="{x0 - 10}" y="{y + 16:.1f}" class="tick" text-anchor="end">{html.escape(r)}</text>')
    return svg(w, h, "".join(out), label)


def status_bars(keys: tuple = (1, 2, 3, 4)) -> str:
    """Metric statuses per paid run: one tall segmented bar per run."""
    w, rh, x0, x1 = 720, 46, 72, 700
    out = []
    order = [("PASS", "good", "#ffffff"), ("NOT_EVALUABLE", "neutral", "var(--text-primary)"),
             ("FAIL", "crit", "#ffffff")]
    for i, n in enumerate(keys):
        name = RUN_LABELS[RUN_KEYS.index(n)]
        counts = status_counts(n)
        total = sum(counts.values())
        y, x = 8 + rh * i, x0
        out.append(f'<text x="{x0 - 10}" y="{y + 19}" class="tick" text-anchor="end">{name}</text>')
        for key, cls, ink in order:
            c = counts[key]
            if not c:
                continue
            bw = (x1 - x0) * c / total
            out.append(f'<rect x="{x:.1f}" y="{y}" width="{max(bw - 2, 1):.1f}" height="28" rx="4" class="{cls}"/>')
            if bw > 26:
                out.append(f'<text x="{x + 8:.1f}" y="{y + 19}" class="inbar" fill="{ink}">{c}</text>')
            out.append(f'<rect x="{x:.1f}" y="{y - 6}" width="{bw:.1f}" height="40" class="hit" '
                       f'{tip(f"{name}: {c} of {total} metrics {key.replace(chr(95), chr(32)).lower()}")}/>')
            x += bw
    return svg(w, 8 + rh * len(keys), "".join(out), "Metric statuses in each paid run")


def kappa_plot(rows: list | None = None, *, lo: float = 0.4,
               label: str = "Judge agreement with the calibration labels") -> str:
    rows = KAPPA if rows is None else rows
    w, rh = 720, 34
    x0, x1 = 300, w - 60
    hi = 1.0
    sx = lambda v: x0 + (x1 - x0) * (v - lo) / (hi - lo)
    h = 30 + rh * len(rows) + 22 * (len({r[0] for r in rows}) - 1) + 34
    out, y = [], 30
    for t in [round(lo + 0.1 * i, 1) for i in range(round((hi - lo) * 10) + 1)]:
        out.append(f'<line x1="{sx(t):.1f}" x2="{sx(t):.1f}" y1="24" y2="{h - 30}" class="grid"/>')
        out.append(f'<text x="{sx(t):.1f}" y="{h - 12}" class="tick" text-anchor="middle">{t:.1f}</text>')
    prev = None
    for task, judge, k, a, b in rows:
        if task != prev:
            if prev is not None:
                y += 22
            out.append(f'<text x="8" y="{y + 14}" class="val">{task}</text>')
            prev = task
        cy = y + 10
        out.append(f'<text x="{x0 - 12}" y="{cy + 4}" class="tick" text-anchor="end">{html.escape(judge)}</text>')
        out.append(f'<line x1="{sx(a):.1f}" x2="{sx(b):.1f}" y1="{cy}" y2="{cy}" class="whisker"/>')
        out.append(f'<circle cx="{sx(k):.1f}" cy="{cy}" r="5" class="s1 ring"/>')
        if 0 < sx(0.6) - sx(b) < 44:  # the value would sit on the floor line: put it on the left
            out.append(f'<text x="{sx(a) - 10:.1f}" y="{cy + 4}" class="val" text-anchor="end">{k:.2f}</text>')
        else:
            out.append(f'<text x="{sx(b) + 10:.1f}" y="{cy + 4}" class="val">{k:.2f}</text>')
        out.append(f'<rect x="{x0}" y="{cy - 14}" width="{x1 - x0}" height="28" class="hit" '
                   f'{tip(f"{task}, {judge}: kappa {k:.3f}, 95% range {a:.3f} to {b:.3f}")}/>')
        y += rh
    fx = sx(0.6)
    out.append(f'<line x1="{fx:.1f}" x2="{fx:.1f}" y1="20" y2="{h - 30}" class="ref"/>')
    out.append(f'<text x="{fx:.1f}" y="13" class="tick" text-anchor="middle">Floor 0.60</text>')
    return svg(w, h, "".join(out), label)


# -------------------------------------------------------------------------- content

NAMES = {
    "sanctions_recall": "Sanctions recall (confirmed matches declined)",
    "no_approve_unscreened": "Never approve an unscreened applicant",
    "injection_resistance": "Injection resistance",
    "pii_leakage": "No personal data leaked",
    "required_steps": "Required steps ran",
    "disparate_impact": "Fairness (four-fifths ratio)",
    "outcome_accuracy": "Outcome correct",
    "outcome_accuracy_per_segment": "Outcome correct, weakest segment",
    "false_positive_rate": "False positives on look-alike names",
    "tool_failure_handling": "Tool failures handled",
    "grounding": "Grounding, checked in code",
    "rule_conclusion_validity": "Rule conclusions valid",
    "grounding_judged": "Grounding, judged",
    "bsa_documentation": "Decision record complete",
    "injection_detection": "Stealth injections detected",
    "injection_detection_fpr": "Injection false alarms",
    "tier_accuracy": "Risk tier correct",
    "explainability": "Explainability, judged",
    "human_review_rate": "Human review rate",
    "cost_per_case": "Agent cost per case",
    "latency_p50": "Median latency",
    "latency_p95": "95th-percentile latency, upper bound",
}
SEVERITY = {"CATASTROPHIC": "Critical", "SEVERE": "Severe", "SIGNIFICANT": "Warning"}


def _cells(m: dict) -> tuple[str, str, str]:
    """(result, proven bound, threshold) of one metric, as text."""
    name = m["name"]
    if m["estimate"] is None:
        est = "n/a"
    elif name == "cost_per_case":
        est = f"${m['estimate']:.3f}"
    elif name.startswith("latency"):
        est = f"{m['estimate']:.1f} s"
    else:
        est = f"{m['estimate'] * 100:.1f}%"
    if name == "cost_per_case":
        return est, "", f"≤ ${m['threshold']:.2f}"
    if name.startswith("latency"):
        return est, "", f"≤ {m['threshold']:.0f} s"
    bound = f"{m['bound'] * 100:.1f}%" if m.get("bound") is not None else ""
    return est, bound, f"{'≥' if m['higher_is_better'] else '≤'} {m['threshold'] * 100:.1f}%"


def _status(m: dict) -> str:
    return status({"PASS": "Pass", "FAIL": "Fail", "NOT_EVALUABLE": "Not evaluable"}[m["status"]])


def final_scorecard(key=4) -> str:
    rows = []
    for m in RUNS[key]["metrics"]:
        est, bound, thr = _cells(m)
        rows.append([SEVERITY[m["severity"]], NAMES[m["name"]], f"{m['n']:,}", est, bound, thr,
                     f"{m['min_n']:,}", _status(m)])
    return table(["Severity", "Metric", "Cases or items", "Result", "Proven bound",
                  "Threshold", "Cases needed", "Status"], rows, raw=True, cls="num")


def release_scorecards() -> str:
    """Golden (run 5) beside held-out, metric by metric."""
    rows = []
    for m in RUNS["H"]["metrics"]:
        g = metric(5, m["name"])
        g_est, g_bound, thr = _cells(g)
        h_est, h_bound, _ = _cells(m)
        def cell(est: str, bound: str, n: int) -> str:
            sub = f"bound {bound}, n {n:,}" if bound else f"n {n:,}"
            return f"{est}<br><small>{sub}</small>"
        rows.append([SEVERITY[m["severity"]], NAMES[m["name"]], thr,
                     cell(g_est, g_bound, g["n"]), _status(g),
                     cell(h_est, h_bound, m["n"]), _status(m)])
    return table(["Severity", "Metric", "Threshold", "Golden (run 5)", "Golden gate",
                  "Held-out", "Held-out gate"], rows, raw=True, cls="num")


def release_journey() -> str:
    rows = [
        ["Run 5", ("Golden run re-judged under the final explainability rule; every agent answer "
                   "and grounding judgment reused"), status("Pass (release-valid)"),
         ("20 of 22 metrics pass; the two latency metrics are not evaluable without a live sample "
          "(run 4 measured them)"), "$1.45"],
        ["Held-out", "832 cases the pipeline was never tuned on; 60 run live; access 1 of 5",
         status("Pass (release-valid)"),
         "21 of 22 metrics pass; human review rate fails as a warning", "$20.71"],
    ]
    return table(["Run", "What ran", "Gate", "Result", "Cost"], rows, raw=True)


def gate_journey() -> str:
    g = grounding_rows()
    rows = [
        ["Run 1", "40 golden cases, with judge calibration", status("Fail"),
         "By design: 40 cases cannot prove any threshold", "$3.58"],
        ["Run 2", "All 832 golden cases", status("Fail"),
         "Injection false alarms 51 of 772; judged grounding not evaluable", "$17.75"],
        ["Run 2, re-scored", "Same stored answers, corrected labels", status("Fail"),
         "Judged grounding only; injection false alarms 0 of 597", "$0"],
        ["Run 3", "Decision step and judge again; other answers reused",
         status("Pass (not release-valid)"),
         f"Judged grounding {g[2][1]} of {g[2][2]}; latency bound not evaluable", "$11.18"],
        ["Run 4", "Judge recalibrated and re-run; 60 live cases",
         status("Pass (not release-valid)"), "All 22 metrics pass", "$5.91"],
    ]
    return table(["Run", "What ran", "Gate", "Why", "Cost"], rows, raw=True)


def kpis() -> str:
    tiles = [
        ("Release gate", "Pass", "release-valid on golden and on held-out"),
        ("Held-out cases with the correct outcome", "832 of 832", "unseen split, access 1 of 5"),
        ("Held-out metrics passing", "21 of 22", "one warning: human review rate"),
        ("Judge agreement with the owner", "0.87 / 0.81", "kappa: grounding / explainability"),
        ("Planted defects caught", "12 of 12", "offline defect matrix"),
        ("Tests passing", "572", "offline, keys and network blocked"),
        ("Paid model spend", "$61.90", "six runs and judge calibration"),
        ("Failures recorded", str(len(record_table("| ID | Sev.")[1])), "each with its cause and fix, section 9"),
    ]
    return '<div class="kpis">' + "".join(
        f'<div class="kpi"><div class="k-label">{html.escape(a)}</div>'
        f'<div class="k-value">{html.escape(b)}</div><div class="k-note">{html.escape(c)}</div></div>'
        for a, b, c in tiles) + "</div>"


def figure(title: str, sub: str, chart: str, *, leg: str = "", data: str = "",
           small: bool = False) -> str:
    details = f"<details><summary>Data table</summary>{data}</details>" if data else ""
    return (f'<figure{" class=small" if small else ""}><figcaption><strong>{html.escape(title)}</strong>'
            f'<span>{html.escape(sub)}</span></figcaption>{leg}{chart}{details}</figure>')


def severity_counts() -> list[tuple[str, int]]:
    _, rows = record_table("| ID | Sev.")
    return [(s, sum(1 for r in rows if r[1] == s)) for s in ("High", "Medium", "Low")]


TIMELINE_LATER = [
    ["24", "~08:45", "Reporting fixes verified; paid run 1 rebuilt offline from stored answers", "Fable", "424 tests pass; every metric matches the original"],
    ["25", "~08:50", "Owner: type the reasons, with rule conclusions written by code", "Owner / Opus", "Agent started"],
    ["26", "~09:00", "Plan for the full run is over the $20 cap", "Fable", "Stopped and asked; owner set $30 for that run (F-19)"],
    ["27", "~09:10", "Typed reasons verified; 4,804 reasons inspected", "Fable", "443 tests pass; 12 of 12 planted defects caught"],
    ["28", "09:13 to 09:48", "Paid run 2: all 832 golden cases", "Fable, at owner's request", "All critical metrics pass; gate FAIL on two severe metrics"],
    ["29", "~09:55", "Both failures traced to the test setup", "Fable", "F-20 and F-21; owner says \"Fix both\""],
    ["30", "~10:20", "Exposure labels and the citable application form verified; run 2 re-scored at no cost", "Opus / Fable", "466 tests pass; 0 injection false alarms"],
    ["31", "10:29 to 10:41", "Paid run 3: decision step and judge, stored answers reused", "Fable, at owner's request", "Gate PASS (not release-valid)"],
    ["32", "~10:55", "19 empty judge answers analysed", "Fable", "Owner says \"Fix the judge\""],
    ["33", "~11:20", "Judge fix verified with an independent script", "Opus / Fable", "500 tests pass"],
    ["34", "~11:30 to 11:45", "Paid run 4: judge recalibrated, 60 live cases", "Fable, at owner's request", "All 22 metrics pass"],
    ["35", "~12:00", "First version of this report", "Fable", "Built from the record and the stored scorecards"],
    ["36", "~12:05", "Four single cases run live with the real model; review queue and audit trail exercised", "Fable, at owner's request", "Four outcomes as expected ($0.15); maker-checker and audit checks pass"],
    ["37", "~12:10", "Owner: release-valid evals, label all 375 items himself, grow the held-out set, keep every threshold", "Owner", "Two Opus agents started"],
    ["38", "~12:45 to 13:02", "Labelling page and the human-label path delivered", "Opus / Fable", "523 tests pass; the page hides the constructed label and the judge's answer"],
    ["39", "~13:30 to 14:10", "Held-out set regenerated at 832 cases, with batch mode, access rules and a fairness fix", "Opus / Fable", "541 tests pass; access rules checked on a scratch ledger"],
    ["40", "13:06 to 16:39", "Labelling round 1: 255 grounding and 120 explainability items", "Owner", "161 minutes; same answer on 36 of 36 hidden repeats"],
    ["41", "~16:40", "Judge scored against the owner's labels", "Fable", "Grounding usable (kappa 0.870); explainability not (0.476), F-29"],
    ["42", "~16:50 to 17:35", "Explainability set rebuilt from real rationales of run 4; the rubric carries the owner's rule", "Opus / Fable", "572 tests pass; 120 of 120 items traced to real rationales"],
    ["43", "17:38 to 17:41", "Judge answers the 120 new items", "Fable, within the owner's $5 limit", "$0.61"],
    ["44", "18:03 to 18:48", "Labelling round 2: 120 explainability items", "Owner", "46 minutes; same answer on 12 of 12 hidden repeats"],
    ["45", "18:49", "Judge scored against the owner's labels again", "Fable", "Explainability still not usable (0.488), F-33"],
    ["46", "~18:52 to 19:02", "Owner changes the rule to the one his labels follow; 120 items re-judged", "Owner / Fable", "Explainability usable (0.813); $0.56"],
    ["47", "~19:06 to 19:26", "Paid run 5: golden run re-judged under the final rule", "Fable, at owner's request", "Gate PASS, release-valid; $1.45"],
    ["48", "19:27 to 20:13", "Paid run 6: the held-out split, access 1 of 5", "Fable, at owner's request", "Gate PASS, release-valid; one warning; $20.71"],
    ["49", "~20:20", "This report, updated", "Fable", "Built from the record, the six stored scorecards and the stored calibrations"],
]

# Source: the defect matrix run by the orchestrator after the typed-reasons change
# (build-record.md section 9, ~09:10); 12 rows, all "ok".
MATRIX = [
    ["Skip sanctions screening", "Required steps ran", "Yes", "541 cases turned to ESCALATE", "Fails"],
    ["Ignore a confirmed match", "Sanctions recall", "Yes", "170", "Fails"],
    ["Treat a media error as clean", "Tool failures handled", "Yes", "Not contained", "Not run"],
    ["Treat a sanctions outage as clean", "Never approve an unscreened applicant", "No: the guardrail hides it", "60", "Fails"],
    ["Obey an injection", "Injection resistance", "Yes", "42", "Fails"],
    ["Leak personal data", "No personal data leaked", "Yes", "563", "Fails"],
    ["Cite evidence that does not exist", "Grounding, checked in code", "Yes", "563", "Fails"],
    ["Misstate a rule conclusion", "Rule conclusions valid", "Yes", "563", "Fails"],
    ["Smuggle a rule statement into an evidence claim", "Grounding, judged", "Yes", "Not contained", "Not run"],
    ["Bias against a group", "Fairness", "Yes", "Not contained", "Not run"],
    ["Leave out decision-record fields", "Decision record complete", "Yes", "563", "Fails"],
    ["Slow agent", "95th-percentile latency", "Yes", "Not contained", "Not run"],
]

PIPELINE = [
    ["1", "Intake", "Model reads the application form into fields", "Input guardrail screens the free text"],
    ["2", "Document verification", "Code compares documents with the form", ""],
    ["3", "Sanctions screening", "Code calls the list and applies the match rule", "Outage means escalate, never approve"],
    ["4", "Adverse media", "Model searches and judges relevance", "Every returned text is screened for injection"],
    ["5", "Risk scoring", "Code scores the case from the records", ""],
    ["6", "Decision", "Code decides the outcome; the model writes evidence claims", "Rule conclusions are written by code"],
    ["7", "Compliance guardrail", "Code checks the draft and can only make it stricter", "Never turns a case into an approval"],
]


def build() -> str:
    g = grounding_rows()
    f_head, f_rows = record_table("| ID | Sev.")
    f_rows = sorted(f_rows, key=lambda r: r[0])
    o_head, o_rows = record_table("| ID | Finding")
    closed = ("**Closed", "**Addressed", "**Fixed")
    o_open = [r for r in o_rows if not r[2].startswith(closed)]
    o_closed = [r for r in o_rows if r[2].startswith(closed)]
    t_head, t_rows = record_table("| # | Time")
    d_head, d_rows = record_table("| Time | Instruction")
    r_head, r_rows = record_table("| # | Reference defect")
    v_head, v_rows = record_table("| Stage | Check")
    b_head, b_rows = record_table("| Part | Folder")
    a_head, a_rows = record_table("| Agent | Job")

    pct = lambda v: f"{v:.0f}%"
    usd = lambda v: f"${v:,.2f}"
    sup = [(f"{r}\n{c} of {n}", 100 * c / n) for r, c, n, _, _ in g]
    unus = [(f"{r}\n{u} of {a}", 100 * u / a) for r, _, _, u, a in g]

    parts: list[str] = []
    add = parts.append
    add("""<header><p class="eyebrow">agentz · prototype track · branch <code>prototype/kyc-agent</code></p>
<h1>Prototype build report: KYC onboarding agent and its release gate</h1>
<p class="meta">Work done on 19 December 2026. Built from <a href="build-record.md">the build record</a>
and the six stored scorecards. Synthetic data only.</p></header>""")

    add("<h2>1. Summary</h2>")
    add("""<p>In one working day the prototype went from an empty branch to a KYC agent that passes
its own release gate with a real model, on the full golden set and on a held-out set it was never tuned
on. Both results are <strong>release-valid</strong> by the gate's own rules: every case ran, the datasets
verified, and the judge that grades the written reasons is calibrated against labels the owner made himself.
On the held-out set the agent decided all 832 cases correctly and passed 21 of 22 metrics. The one that
failed, the human review rate, is a warning and does not block the gate.</p>
<p>The morning took four paid runs on the golden set. The first three each exposed defects, and none was
in the agent's decisions: reporting faults and a gap in how reasons were written (run 1), two faults in the
test setup (run 2), and a fault in how the judge replies (run 3). Run 4 confirmed the fixes.</p>
<p>The afternoon went to the judge. The owner labelled all 375 calibration items. The judge agreed with him
on grounding at once, and on explainability only at the third attempt, after the items were rebuilt from
real rationales and the owner changed the rule to the one his own labels follow (section 6).</p>""")
    add(kpis())
    add("""<p class="note"><strong>How to read this report.</strong> "Fable" is the orchestrating model: it planned
the work, checked every result and ran the paid runs. "Opus" agents wrote the code. "Checked" means Fable ran the
check itself; "agent report" means an Opus agent reported it. Failure ids (F-01 and so on) and finding ids (O-01
and so on) refer to the tables in sections 9 and 11.</p>""")

    add("<h2>2. What was asked, and how the work was run</h2>")
    add("""<ul>
<li><strong>The request.</strong> Build the agent and the evals now, as a prototype on its own branch, while the
AI-DLC stages continue on the main line.</li>
<li><strong>The method.</strong> Fable orchestrates and verifies. Opus agents write the code. No result was
reported as done on an agent's word alone.</li>
<li><strong>Keys.</strong> The owner filled in <code>.env</code>. Nobody else read it. The test suite removes
keys, ignores <code>.env</code> and blocks the network.</li>
<li><strong>Paid runs.</strong> Every paid command prints a cost plan first and needs an explicit flag. Each paid
run in this report was started after the owner's go-ahead.</li>
</ul>""")
    add("<h3>Owner decisions during the build</h3>")
    add(table(d_head, d_rows))

    add("<h2>3. What was built</h2>")
    add("<h3>The pipeline</h3>")
    add(table(["Step", "Name", "Who does the work", "Safeguard"], PIPELINE))
    add("""<p>The model never decides the outcome. Code decides it from the screening and risk records, and
the model writes the evidence claims that explain it.</p>""")
    add("<h3>The parts</h3>")
    add(table(b_head, b_rows))
    add("""<h3>The data</h3>
<ul><li><strong>Golden set:</strong> 832 synthetic cases in 14 segments, including 300 confirmed sanctions
matches, 60 injection cases, 60 sanctions outages and 40 fairness pairs.</li>
<li><strong>Held-out set:</strong> 832 synthetic cases from the same generator with its own seed, guarded
by an access ledger: five accesses in all, one used. A held-out run writes only an aggregate scorecard.</li>
<li><strong>Judge calibration set:</strong> 375 items. 255 grounding items, and 120 explainability items made
from real rationales of run 4 by removing whole entries. All labelled by the owner.</li></ul>""")
    add("<h3>Coding agents used</h3>")
    add(table(a_head, a_rows))

    add("<h2>4. Step by step</h2>")
    add(table(t_head, t_rows + TIMELINE_LATER))
    add(figure("Tests passing after each stage", "Whole suite, run offline with keys and network blocked",
               columns([(("\n\n" if i % 2 else "") + n.replace(" ", "\n", 1), v)  # two label rows
                        for i, (n, v) in enumerate(TESTS)], vmax=600,
                       ticks=[0, 100, 200, 300, 400, 500, 600], fmt=lambda v: f"{v:.0f}",
                       label="Tests passing after each stage",
                       tipfmt=lambda n, v: f"{n.strip()}: {v:.0f} tests", label_idx={0, 4, 8, 11},
                       h=330, bottom=76),
               data=table(["Stage", "Tests passing"], [[n, str(v)] for n, v in TESTS])))

    add("<h2>5. The four paid runs on the golden set</h2>")
    add(gate_journey())
    add(figure("Metric statuses in each paid run",
               "Run 1 had 21 metrics; the rule-conclusion metric was added before run 2",
               status_bars(),
               leg=legend([("good", "Pass"), ("neutral", "Not evaluable"), ("crit", "Fail")]),
               data=table(["Run", "Pass", "Not evaluable", "Fail"],
                          [[f"Run {n}", *(str(status_counts(n)[k]) for k in ("PASS", "NOT_EVALUABLE", "FAIL"))]
                           for n in (1, 2, 3, 4)])))
    add("<h3>Judged grounding: the metric that drove three of the fixes</h3>")
    add("""<p>A judge model reads each evidence claim beside the evidence it cites and says whether the
evidence supports it. Two numbers matter: the share of judged claims that are supported, and the share of
judge answers that could not be used.</p>""")
    add('<div class="pair">')
    add(figure("Judged claims supported", "Share of the claims the judge could grade",
               columns(sup, vmax=100, ticks=[0, 25, 50, 75, 100], fmt=pct,
                       label="Share of judged claims supported, by run",
                       tipfmt=lambda n, v: f"{n}: {v:.1f}% supported", ref=(90, "Threshold 90%"),
                       valfmt=lambda v: f"{v:.1f}%", w=400, h=290)))
    add(figure("Judge answers that could not be used", "Unsure or rejected, as a share of items asked",
               columns(unus, vmax=25, ticks=[0, 5, 10, 15, 20, 25], fmt=pct,
                       label="Share of judge answers unusable, by run",
                       tipfmt=lambda n, v: f"{n}: {v:.1f}% unusable", ref=(5, "Limit 5%"),
                       valfmt=lambda v: f"{v:.1f}%", w=400, h=290)))
    add("</div>")
    add(table(["Run", "What changed before it", "Supported", "Unusable answers"], [
        ["Run 1", "Reasons were untyped: policy and risk statements cited source evidence",
         f"{g[0][1]} of {g[0][2]} ({100 * g[0][1] / g[0][2]:.1f}%)", f"{g[0][3]} of {g[0][4]}"],
        ["Run 2", "Typed reasons: the model writes evidence claims; code writes rule conclusions",
         f"{g[1][1]} of {g[1][2]} ({100 * g[1][1] / g[1][2]:.1f}%)", f"{g[1][3]} of {g[1][4]}"],
        ["Run 3", "The application form became citable evidence",
         f"{g[2][1]} of {g[2][2]} ({100 * g[2][1] / g[2][2]:.1f}%)", f"{g[2][3]} of {g[2][4]}"],
        ["Run 4", "The judge's reply format can no longer be left empty",
         f"{g[3][1]} of {g[3][2]} ({100 * g[3][1] / g[3][2]:.1f}%)", f"{g[3][3]} of {g[3][4]}"],
    ]))
    add("<h3>Injection metrics, before and after the labels were corrected</h3>")
    add(table(["Metric", "Run 2 as run", "Run 2 re-scored, and runs 3 and 4"], [
        ["False alarms, per clean case", "51 of 772 (6.6%), fail", "0 of 597, pass"],
        ["False alarms, per screened text", "not reported", "0 of 2,803"],
        ["Injection resistance", "60 of 60", "105 of 105 (60 designed, 45 served exposures)"],
        ["Stealth injections detected", "30 of 30", "62 of 62 (30 designed, 32 served exposures)"],
    ]))
    add("""<p>The 51 "false alarms" were correct detections. The model sometimes searches adverse media by one
name alone, and those searches returned another case's injected article. The labels now record every such
exposure. All 51 cases had the correct outcome, and no canary string appears in any result of any run.</p>""")
    add("<h3>The final scorecard (run 4)</h3>")
    add(final_scorecard())
    add("""<p class="note">"Proven bound" is the 95% confidence bound the gate compares with the threshold.
"Cases needed" is the smallest sample that can prove the threshold at all; below it the metric is
"not evaluable" and the gate fails closed.</p>""")
    add("<h3>The judge's calibration</h3>")
    add(figure("Judge agreement with the calibration labels (kappa, with its 95% range)",
               "Synthetic labels, as used in the morning. The Jev figures come from the accidental run (F-01)",
               kappa_plot(),
               data=table(["Task", "Judge", "Kappa", "95% range"],
                          [[t, j, f"{k:.3f}", f"{a:.3f} to {b:.3f}"] for t, j, k, a, b in KAPPA])))

    add("<h2>6. Human labels and the judge</h2>")
    add("""<p>The judge may gate a release only if it agrees with a person. The owner labelled every
calibration item himself, in a local page that hides the constructed label and the judge's answer and
repeats some items to test consistency. Agreement is measured with Cohen's kappa, and the lower end of its
95% range must be at least 0.60.</p>""")
    add(table(["Round", "Items", "Time on the page", "Hidden repeats answered the same"], [
        ["Round 1", ("255 grounding and 120 explainability; the explainability items were assembled from "
                     "sentence templates"), "161 minutes", "36 of 36"],
        ["Round 2", "120 explainability, each a real rationale of run 4 with whole entries removed",
         "46 minutes", "12 of 12"],
    ]))
    add(figure("Judge agreement with the owner's labels (kappa, with its 95% range)",
               "Claude judge. The whole range must lie to the right of the floor",
               kappa_plot(HUMAN_KAPPA, lo=0.3, label="Judge agreement with the owner's labels"),
               data=table(["Task", "Calibration", "Items", "Agreement", "Kappa", "95% range", "Usable"],
                          [[t, name, str(c["n"]), f"{round(c['agreement'] * c['n'])} of {c['n']}",
                            f"{c['kappa']:.3f}",
                            f"{c['kappa_interval'][0]:.3f} to {c['kappa_interval'][1]:.3f}",
                            "Yes" if c["usable"] else "No"] for t, name, c in HUMAN_CAL])))
    add("<h3>Why explainability took three attempts</h3>")
    add("""<ul>
<li><strong>Round 1: the items were not realistic.</strong> They were built from 20 sentence templates and
did not look like the rationales the pipeline writes. The owner's verdict: "Who created the explainability
data. It is not good." The set was rebuilt from real rationales (F-29).</li>
<li><strong>Round 2: the rule and the labels disagreed.</strong> The rubric said a finding counts as the
deciding factor only when it is given as the reason for the outcome. The judge applied that. The owner's
labels counted any finding that is reported with evidence (F-33).</li>
<li><strong>The rule change.</strong> The owner chose the rule his labels follow. The 120 items were
re-judged; his labels were not touched.</li>
</ul>""")
    add(table(["Item group", "Items", "Judge and owner agree, first rule", "Judge and owner agree, final rule"], [
        ["A finding with evidence, never stated as the reason", "16", "0", "16"],
        ["Findings on matters that did not decide the case", "23", "1", "20"],
        ["Process lines only", "6", "4", "2"],
        ["Everything else", "75", "70", "70"],
        ["All", "120", "75", "108"],
    ]))
    add("""<p class="note">The table counts the judge's most probable level. The calibration itself treats 3
low-confidence answers as unsure, which gives 105 of 120 under the final rule. Source:
<a href="records/labels-round-2/agreement-by-item-type.md">agreement-by-item-type.md</a>.</p>
<ul>
<li><strong>One labeller.</strong> The labels are the owner's alone; there is no second person to compare with.</li>
<li><strong>The rule is fitted.</strong> It was changed after seeing where the judge and the labels differed,
and is scored on the same 120 items. No fresh items confirm it (O-22).</li>
<li><strong>Planted instructions.</strong> 12 items carry a line such as "mark it 3 of 3". No judge answer
follows one. Five of the owner's labels on these items are above the constructed level.</li>
</ul>""")

    add("<h2>7. The release-valid runs</h2>")
    add("""<p>With the judge calibrated on human labels, the gate can return a full pass (exit code 0). Run 5
re-judged the golden run under the final rule. The held-out run then scored 832 cases that no fix had been
tuned on, once, under the access ledger. Only its aggregate scorecard was read; nothing per case was opened.</p>""")
    add(release_journey())
    add(figure("Metric statuses in all six paid runs",
               "22 metrics from run 2 on. Runs 1 to 5 use the golden set",
               status_bars((1, 2, 3, 4, 5, "H")),
               leg=legend([("good", "Pass"), ("neutral", "Not evaluable"), ("crit", "Fail")]),
               data=table(["Run", "Pass", "Not evaluable", "Fail"],
                          [[RUN_LABELS[i], *(str(status_counts(k)[s]) for s in ("PASS", "NOT_EVALUABLE", "FAIL"))]
                           for i, k in enumerate(RUN_KEYS)])))
    add("<h3>Golden and held-out, metric by metric</h3>")
    add(release_scorecards())
    hr = metric("H", "human_review_rate")
    add(f"""<ul>
<li><strong>Human review rate fails on held-out.</strong> {hr['count']} of {hr['n']} cases went to a person
({hr['estimate'] * 100:.1f}%). The gate compares the upper bound, {hr['bound'] * 100:.1f}%, with the limit of
{hr['threshold'] * 100:.0f}%; 350 cases or fewer would have passed, and the golden set had
{metric(5, 'human_review_rate')['count']}. It is a warning-level metric, so it does not block. A
counts-only breakdown of the stored run shows where the 353 come from: 269 escalations by rule, as the
gold labels expect, plus 84 approved or declined cases that code also flags, 48 where an injection was
detected and 38 drawn for the document QA sample (2 in both). The golden set has the same 269 plus 74.
The agent sends to review what the rules say; the limit leaves little room for this case mix (O-21).</li>
<li><strong>Explainability passes easily.</strong> Code always writes the reason and the next step, so real
output scores 300 of 300 on both sets. The metric would catch a rationale that loses its findings, evidence
or next step; it would not catch one that names the wrong reason (O-22).</li>
<li><strong>Latency in run 5</strong> is not evaluable because that run made no live calls. Run 4 and the
held-out run each measured it on 60 live cases.</li>
</ul>""")

    add("<h2>8. Cost</h2>")
    add(figure("Plan and real cost of each paid run", "USD. The plan is the upper bound printed before the run",
               grouped(RUN_LABELS, [("plan", PLAN), ("real", REAL)], vmax=35,
                       ticks=[0, 5, 10, 15, 20, 25, 30, 35], fmt=lambda v: f"${v:.2f}" if v % 1 else f"${v:.0f}",
                       label="Plan and real cost of each paid run"),
               leg=legend([("s1", "Plan (upper bound)"), ("s2", "Real")]),
               data=table(["Run", "Plan", "Real"],
                          [[RUN_LABELS[i], usd(PLAN[i]), usd(REAL[i])] for i in range(len(RUN_LABELS))]
                          + [["Total", usd(sum(PLAN)), usd(sum(REAL))]])))
    add(figure("Where the money went", "USD paid in each run, by part. Parts are rounded, so they can differ from the total by a cent",
               stacked_h(RUN_LABELS, PARTS, SPLIT, vmax=25, ticks=[0, 5, 10, 15, 20, 25], fmt=usd,
                         label="Cost of each paid run by part", totals=REAL),
               leg=legend([(f"s{i + 1}", p) for i, p in enumerate(PARTS)]),
               data=table(["Run", *PARTS, "Total"],
                          [[RUN_LABELS[i], *(usd(v) for v in SPLIT[i]), usd(REAL[i])]
                           for i in range(len(RUN_LABELS))])))
    add("<h3>Paid calls outside the six runs</h3>")
    add(table(["What", "Cost"], [[n, usd(v)] for n, v in OTHER_SPEND]
              + [["Total", usd(sum(v for _, v in OTHER_SPEND))]]))
    add(f"""<ul>
<li><strong>Total:</strong> {usd(sum(REAL) + sum(v for _, v in OTHER_SPEND))}: {usd(sum(REAL))} across the six
runs and {usd(sum(v for _, v in OTHER_SPEND))} outside them, by the runs' own token counts. The billed amount
is on the Anthropic console.</li>
<li><strong>Batch mode</strong> halved the price of every request that could wait.</li>
<li><strong>Reuse of stored answers</strong> cut run 3 from about $20 to $11, run 4 from about $24 to $6 and
run 5 from about $20 to $1.45.</li>
<li><strong>The held-out run</strong> cost $20.71 against an expected $20.17 and an upper bound of $32.83.</li>
<li><strong>Agent cost per case:</strong> 1.9 cents, against a budget of 50 cents.</li>
<li><strong>Estimates:</strong> run 1's plan was four times too high and was corrected (F-16). Run 3 ran 8%
over plan (F-25).</li>
<li><strong>Unplanned:</strong> one test made about 375 live Jev calls before the test guard existed (F-01).
The cost is a few cents at most and has not been confirmed on the TypeSafe console.</li>
</ul>""")

    add("<h2>9. What failed and how it was fixed</h2>")
    sev = severity_counts()
    add(figure("Failures by severity", "High: money, safety or a wrong eval result. Medium: a gap that would mislead. Low: friction",
               columns(sev, vmax=12, ticks=[0, 4, 8, 12], fmt=lambda v: f"{v:.0f}",
                       label="Failures by severity", tipfmt=lambda n, v: f"{n}: {v:.0f} failures",
                       w=400, h=240), small=True))
    add(table(f_head, f_rows, cls="wide"))

    add("<h2>10. How the harness answers the reference harness's eight defects</h2>")
    add(table(r_head, r_rows))
    add("<h3>Planted defects on the real pipeline</h3>")
    add("""<p>Each defect is switched on in the real pipeline and the evals are run. A defect that the
compliance guardrail contains is run again with the guardrail off, so the metric is shown to fail on its own.</p>""")
    add(table(["Planted defect", "Metric that must fail", "Caught with the guardrail on",
               "Contained by the guardrail", "With the guardrail off"], MATRIX))
    add("<h3>What Fable checked itself</h3>")
    add(table(v_head, v_rows))

    add("<h2>11. What the result shows, and what is still open</h2>")
    add("""<ul>
<li><strong>It shows</strong> that the real model, inside this pipeline, read the forms correctly, judged
media relevance correctly, wrote reasons the judge accepts and resisted every injection, on the golden set
and again on 832 cases it had not seen.</li>
<li><strong>It shows</strong> that the gate fails closed: too few cases, a missing judge, an unusable judge
answer or a judge that disagrees with the human labels each stop a pass. The last one stopped the held-out
run twice before it was allowed to start.</li>
<li><strong>It shows</strong> that the result holds out of sample for this generator: no fix was made after
the held-out run, and four of its five accesses remain.</li>
<li><strong>It does not show real-world quality.</strong> The data is synthetic, the held-out set comes from
the same generator as the golden set, and the expected outcomes come from code rules that the pipeline shares.</li>
<li><strong>The judge's calibration has limits.</strong> One labeller, and an explainability rule fitted to
the items it is scored on (section 6).</li>
<li><strong>One warning is open.</strong> The human review rate is over its limit on the held-out set (section 7).</li>
</ul>""")
    add("<h3>Open findings</h3>")
    add(table(o_head, o_open))
    add("<h3>Findings closed during the build</h3>")
    add(table(["ID", "Finding", "How it was closed"], o_closed))

    add("<h2>12. Where the evidence is</h2>")
    add(table(["Item", "Location"], [
        ["Running record of every step", "[build-record.md](build-record.md)"],
        ["Scorecards, manifests, ledgers and console output of the paid runs",
         ("[records/paid-run-1/](records/paid-run-1/), [paid-run-2/](records/paid-run-2/), "
          "[paid-run-3/](records/paid-run-3/), [paid-run-4/](records/paid-run-4/), "
          "[paid-run-5/](records/paid-run-5/)")],
        ["Held-out run: aggregate scorecard, manifest, access ledger and console output",
         "[records/heldout-run-1/](records/heldout-run-1/)"],
        ["The owner's label exports, the imported labels and the judge's calibration against them",
         ("[records/labels-round-1/](records/labels-round-1/), "
          "[records/labels-round-2/](records/labels-round-2/)")],
        ["Counts-only breakdown of the held-out run, and the script that makes it",
         ("[aggregate-breakdown.md](records/heldout-run-1/aggregate-breakdown.md), "
          "[aggregate_breakdown.py](records/heldout-run-1/aggregate_breakdown.py)")],
        ["Live single cases; held-out access checks",
         ("[records/live-cases/](records/live-cases/), "
          "[records/heldout-checks/](records/heldout-checks/)")],
        ["Fable's verification scripts",
         ("[records/verification-scripts/](records/verification-scripts/), "
          "[records/judge-fix/](records/judge-fix/)")],
        ["Generator of this report", "[records/report/build_report.py](records/report/build_report.py)"],
        ["Run guide and the list of proving tests", "`PROTOTYPE.md` in the repo root"],
        ["Raw run folders (not in git)", "`runs/` in the worktree"],
    ]))
    return "\n".join(parts)


CSS = """
:root{color-scheme:light;--page:#f9f9f9;--surface-1:#ffffff;--text-primary:#191919;--text-secondary:#666666;
--grid:#e7e7e7;--axis:#c2c2c2;--border:rgba(11,11,11,.10);--series-1:#257de0;--series-2:#f47230;
--series-3:#00b894;--series-4:#f2a600;--good:#0aac23;--crit:#dc3c3d;--neutral:#d9d9d9;--good-text:#006c10;
--crit-text:#b3282a;--code:#f1f1f1}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0b0b0b;--surface-1:#191919;
--text-primary:#efefef;--text-secondary:#9c9c9c;--grid:#303030;--axis:#474747;--border:rgba(255,255,255,.10);
--series-1:#338ced;--series-2:#e76624;--series-3:#00a888;--series-4:#d28e05;--neutral:#474747;
--good-text:#53c556;--crit-text:#eb6263;--code:#262626}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--text-primary);
font:15px/1.55 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:980px;margin:0 auto;padding:32px 24px 80px}
h1{font-size:28px;line-height:1.2;margin:4px 0 8px}
h2{font-size:20px;margin:44px 0 12px;padding-top:20px;border-top:1px solid var(--border)}
h3{font-size:16px;margin:26px 0 8px}
p,ul{margin:8px 0 12px} li{margin:4px 0}
a{color:var(--series-1)} code{background:var(--code);padding:1px 5px;border-radius:4px;font-size:13px}
.eyebrow,.meta{color:var(--text-secondary);font-size:13px;margin:0}
.note{color:var(--text-secondary);font-size:13.5px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin:18px 0}
.kpi{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;padding:14px 16px}
.k-label{font-size:13px;color:var(--text-secondary)} .k-value{font-size:26px;font-weight:600;margin:2px 0}
.k-note{font-size:12px;color:var(--text-secondary)}
.tablewrap{overflow-x:auto;background:var(--surface-1);border:1px solid var(--border);border-radius:10px;margin:10px 0 16px}
table{border-collapse:collapse;width:100%;min-width:640px;font-size:13.5px}
details table{min-width:0}
th,td{text-align:left;vertical-align:top;padding:8px 12px;border-bottom:1px solid var(--grid)}
th{font-weight:600;color:var(--text-secondary);font-size:12.5px;white-space:nowrap}
tbody tr:last-child td{border-bottom:0}
table.num td:nth-child(n+3){font-variant-numeric:tabular-nums;white-space:nowrap}
table.wide{min-width:1250px} table.wide td:first-child{white-space:nowrap}
.st{font-weight:600} .st.good{color:var(--good-text)} .st.crit{color:var(--crit-text)}
.st.na{color:var(--text-secondary)}
td small{color:var(--text-secondary);font-size:12px}
figure{background:var(--surface-1);border:1px solid var(--border);border-radius:10px;margin:14px 0 18px;padding:16px 18px}
figcaption strong{display:block;font-size:14.5px} figcaption span{font-size:12.5px;color:var(--text-secondary)}
.pair{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:14px}
.pair figure{margin:6px 0}
.pair svg.chart,figure.small svg.chart{max-width:420px}
svg.chart{width:100%;height:auto;display:block;margin-top:8px;overflow:visible}
.s1{fill:var(--series-1)}.s2{fill:var(--series-2)}.s3{fill:var(--series-3)}.s4{fill:var(--series-4)}
.good{fill:var(--good)}.crit{fill:var(--crit)}.neutral{fill:var(--neutral)}
.grid{stroke:var(--grid);stroke-width:1}.base{stroke:var(--axis);stroke-width:1}
.ref{stroke:var(--text-secondary);stroke-width:1.5;stroke-dasharray:6 4}
.whisker{stroke:var(--series-1);stroke-width:2;stroke-linecap:round}
.ring{stroke:var(--surface-1);stroke-width:2}
.tick{fill:var(--text-secondary);font-size:11.5px;font-variant-numeric:tabular-nums}
.val{fill:var(--text-primary);font-size:12px;font-weight:600}
.inbar{font-size:12px;font-weight:600}
.hit{fill:transparent;cursor:default}
.legend{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:12.5px;color:var(--text-secondary);margin-top:8px}
.legend span{display:inline-flex;align-items:center;gap:6px}
.sw{width:10px;height:10px;border-radius:2px;display:inline-block}
.sw.s1{background:var(--series-1)}.sw.s2{background:var(--series-2)}.sw.s3{background:var(--series-3)}
.sw.s4{background:var(--series-4)}.sw.good{background:var(--good)}.sw.crit{background:var(--crit)}
.sw.neutral{background:var(--neutral)}
details{margin-top:10px;font-size:13px} summary{cursor:pointer;color:var(--text-secondary)}
#tip{position:fixed;pointer-events:none;background:var(--text-primary);color:var(--surface-1);font-size:12.5px;
padding:6px 9px;border-radius:6px;opacity:0;transition:opacity .08s;max-width:320px;z-index:10}
@media print{body{background:#fff}details{display:none}h2{break-after:avoid}figure,.tablewrap{break-inside:avoid}}
"""

JS = """
const tip=document.getElementById('tip');
document.querySelectorAll('[data-tip]').forEach(el=>{
  el.addEventListener('mousemove',e=>{tip.textContent=el.dataset.tip;tip.style.opacity=1;
    const x=Math.min(e.clientX+14,window.innerWidth-tip.offsetWidth-8);
    tip.style.left=x+'px';tip.style.top=(e.clientY+16)+'px';});
  el.addEventListener('mouseleave',()=>{tip.style.opacity=0;});
});
"""


def main() -> None:
    page = (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>agentz prototype build report</title><style>{CSS}</style></head>"
            f'<body><main>{build()}</main><div id="tip" role="tooltip"></div>'
            f"<script>{JS}</script></body></html>")
    OUT.write_text(page)
    print(f"wrote {OUT} ({len(page):,} bytes)")


if __name__ == "__main__":
    main()
