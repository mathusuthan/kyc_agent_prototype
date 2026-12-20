"""The labelling page: one self-contained HTML file (inline CSS and JS, no network, works
from ``file://``). ``render_page(data)`` embeds ``labelling.page_data`` as JSON; the page
shows each item with a running number only, records a forced-choice label, an
"ambiguous item" flag, a note and the time spent, autosaves to ``localStorage`` and
exports the answers as JSON (``agentz eval label import`` reads it).

Each item is shown "Readable" by default: the page parses the item's JSON (the exact text
the judge receives) and lays out every field, in order, with its name; a field it does not
know is shown as name and value. It checks that every value of the JSON was rendered and
otherwise shows the raw text. "As the judge sees it" shows that raw text; the choice is
remembered. Labels are shown in plain words beside their values; the values exported are
the label values themselves. Only presentation lives here: the embedded data is the same
whichever view is used.

A one-task page (``page_data(..., only=...)``) carries a title, shows that task's progress
only, and opens with the full rubric text the judge receives in a panel at the top: open
on first load, collapsible, and opened or closed with R from any item. Its export names the
task (``only``) and the title."""

from __future__ import annotations

import html
import json
from typing import Any

__all__ = ["render_page"]


def render_page(data: dict[str, Any]) -> str:
    # Every "<" in the JSON is escaped, so no text in it can close the script element.
    payload = json.dumps(data, ensure_ascii=False, sort_keys=True).replace("<", "\\u003c")
    page = _TEMPLATE
    title = data.get("title")
    if isinstance(title, str) and title:
        # A one-task page names its round in the tab and the header without running code.
        page = (page.replace("<title>Judge calibration labelling</title>",
                             f"<title>{html.escape(title)}</title>")
                    .replace('<h1 id="title">Judge calibration labelling</h1>',
                             f'<h1 id="title">{html.escape(title)}</h1>'))
    return page.replace("__DATA__", payload)


_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:">
<title>Judge calibration labelling</title>
<style>
:root {
  --bg: #fbfbfa; --fg: #1d1d1f; --muted: #5f6368; --card: #ffffff; --line: #d9d9de;
  --accent: #1f5fbf; --accent-bg: #e8f0fc; --chosen: #1f5fbf; --chosen-fg: #ffffff;
  --code-bg: #f4f4f2; --warn: #9a4b00;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #17181a; --fg: #e8e8ea; --muted: #a2a5ab; --card: #202124; --line: #3a3b3f;
    --accent: #8ab4f8; --accent-bg: #1f2a3a; --chosen: #8ab4f8; --chosen-fg: #0d1117;
    --code-bg: #141517; --warn: #f0b36b;
  }
}
* { box-sizing: border-box; }
html, body { margin: 0; background: var(--bg); color: var(--fg); }
body { font: 15px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
header { position: sticky; top: 0; z-index: 2; background: var(--bg);
  border-bottom: 1px solid var(--line); padding: 0.6rem 1rem; }
.bar { max-width: 1320px; margin: 0 auto; display: flex; flex-wrap: wrap; gap: 0.6rem 1.4rem;
  align-items: center; }
h1 { font-size: 1.05rem; margin: 0; font-weight: 600; }
.prog { display: flex; align-items: center; gap: 0.45rem; font-size: 0.88rem; color: var(--muted); }
.prog[hidden] { display: none; }  /* a one-task page hides the other task's bar */
progress { width: 9rem; height: 0.55rem; accent-color: var(--accent); }
main { max-width: 1320px; margin: 0 auto; padding: 1rem; }
.grid { display: grid; grid-template-columns: minmax(0, 1.6fr) minmax(0, 1fr); gap: 1rem; }
@media (max-width: 900px) { .grid { grid-template-columns: 1fr; } }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 8px; padding: 1rem; }
.meta { display: flex; justify-content: space-between; align-items: baseline; gap: 1rem;
  margin-bottom: 0.6rem; }
.seq { font-size: 1.15rem; font-weight: 600; }
.task { font-size: 0.85rem; padding: 0.1rem 0.55rem; border-radius: 999px;
  background: var(--accent-bg); color: var(--accent); }
pre { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word;
  background: var(--code-bg); border: 1px solid var(--line); border-radius: 6px;
  padding: 0.75rem; font: 0.86rem/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  overflow: auto; }
#content, #readable { max-height: 58vh; overflow: auto; }
.viewbar { display: flex; justify-content: space-between; align-items: center; gap: 0.6rem;
  margin-bottom: 0.5rem; flex-wrap: wrap; }
.btn.small { padding: 0.2rem 0.6rem; font-size: 0.85rem; }
.readable { border: 1px solid var(--line); border-radius: 6px; padding: 0.75rem;
  background: var(--card); }
.readable .fname { font: 0.75rem ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--muted);
  text-transform: none; letter-spacing: 0.02em; }
.readable .claim { font-size: 1.05rem; line-height: 1.55; margin: 0.15rem 0 0.9rem; }
.readable .section { margin-top: 0.6rem; }
.readable .ev { border: 1px solid var(--line); border-radius: 6px; margin: 0.5rem 0;
  background: var(--code-bg); }
.readable .ev-head { padding: 0.4rem 0.65rem; border-bottom: 1px solid var(--line);
  font-weight: 600; overflow-wrap: anywhere; }
.readable .ev-body { padding: 0.55rem 0.65rem; }
.readable .str { white-space: pre-wrap; overflow-wrap: anywhere; }
.readable .ev-text { white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.55; }
.readable .outcome { font-size: 1.05rem; margin: 0.15rem 0 0.8rem; }
.readable .entry { display: grid; grid-template-columns: 2rem 1fr; gap: 0.5rem;
  border: 1px solid var(--line); border-radius: 6px; padding: 0.5rem 0.65rem; margin: 0.45rem 0;
  background: var(--code-bg); }
.readable .num { font-weight: 600; color: var(--muted); }
.readable dl { display: grid; grid-template-columns: max-content 1fr; gap: 0.25rem 0.7rem; margin: 0; }
.readable dt { font: 0.8rem ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--muted);
  padding-top: 0.12rem; }
.readable dd { margin: 0; overflow-wrap: anywhere; }
@media (max-width: 640px) { .readable dl { grid-template-columns: 1fr; }
  .readable dd { margin-bottom: 0.3rem; } }
.readable code, .readable .chip { font: 0.85rem ui-monospace, SFMono-Regular, Menlo, monospace; }
.readable .chip { display: inline-block; padding: 0 0.35rem; margin: 0 0.3rem 0.2rem 0;
  border: 1px solid var(--line); border-radius: 4px; background: var(--card); }
.readable ol.list { margin: 0; padding-left: 1.3rem; }
.readable .empty { color: var(--muted); font-style: italic; }
#rubric { max-height: 70vh; }
#rubric-panel { margin-bottom: 1rem; }
#rubric-panel summary { cursor: pointer; font-weight: 600; }
#rubric-panel pre { margin-top: 0.6rem; max-height: 60vh; }
aside h2 { font-size: 0.95rem; margin: 0 0 0.5rem; }
aside details { margin-top: 0.7rem; color: var(--muted); }
.choices { display: grid; gap: 0.45rem; margin: 0.9rem 0 0.6rem; }
button { font: inherit; color: inherit; }
.choice { display: grid; grid-template-columns: 2rem 12rem 1fr; gap: 0.6rem; align-items: start;
  text-align: left; padding: 0.55rem 0.7rem; border: 1px solid var(--line); border-radius: 6px;
  background: var(--card); cursor: pointer; }
@media (max-width: 640px) { .choice { grid-template-columns: 2rem 1fr; }
  .choice span { grid-column: 1 / -1; } }
.choice:hover, .choice:focus-visible { border-color: var(--accent); outline: none; }
.choice.chosen { background: var(--chosen); color: var(--chosen-fg); border-color: var(--chosen); }
.choice span { color: inherit; opacity: 0.85; font-size: 0.9rem; }
.choice .name strong { display: block; }
.choice .name code { font: 0.78rem ui-monospace, SFMono-Regular, Menlo, monospace; opacity: 0.75; }
kbd { display: inline-block; min-width: 1.6rem; text-align: center; padding: 0 0.3rem;
  border: 1px solid var(--line); border-bottom-width: 2px; border-radius: 4px;
  font: 0.85rem ui-monospace, Menlo, monospace; background: var(--code-bg); color: var(--fg); }
.extra { display: grid; gap: 0.4rem; margin-top: 0.4rem; }
textarea { width: 100%; min-height: 3.2rem; resize: vertical; font: inherit; color: inherit;
  background: var(--card); border: 1px solid var(--line); border-radius: 6px; padding: 0.4rem; }
.nav { display: flex; flex-wrap: wrap; gap: 0.5rem; margin-top: 0.8rem; }
.btn { padding: 0.4rem 0.9rem; border: 1px solid var(--line); border-radius: 6px;
  background: var(--card); cursor: pointer; }
.btn:hover:not(:disabled) { border-color: var(--accent); }
.btn:disabled { opacity: 0.45; cursor: default; }
.btn.primary { background: var(--accent); color: var(--chosen-fg); border-color: var(--accent); }
.muted { color: var(--muted); font-size: 0.88rem; }
.warn { color: var(--warn); }
#start { max-width: 720px; margin: 2rem auto; }
#start input { font: inherit; padding: 0.4rem 0.6rem; width: 100%; max-width: 22rem; color: inherit;
  background: var(--card); border: 1px solid var(--line); border-radius: 6px; }
footer { max-width: 1320px; margin: 0 auto; padding: 0 1rem 2rem; }
</style>
</head>
<body>
<header>
  <div class="bar">
    <h1 id="title">Judge calibration labelling</h1>
    <span class="prog" id="p-g-box"><span id="p-g-text">Grounding</span><progress id="p-g" value="0" max="1"></progress></span>
    <span class="prog" id="p-e-box"><span id="p-e-text">Explainability</span><progress id="p-e" value="0" max="1"></progress></span>
    <span class="prog" id="p-all"></span>
    <span class="prog" id="who"></span>
    <button class="btn" id="export" type="button">Export labels</button>
    <span class="muted" id="status" role="status"></span>
  </div>
</header>

<section id="start" class="card">
  <h2>Before you start</h2>
  <p>Each item holds exactly what the judge is given, with the same rubric. It is laid out for
  reading; <em>As the judge sees it</em> shows the raw text the judge receives. Choose the label
  you think is correct; there is no time limit. Tick <em>ambiguous item</em> when more than one label is
  defensible, and add a note if it helps.</p>
  <p>Answers are saved in this browser after every choice. Use <strong>Export labels</strong> at any
  time to download them as a file; that file is what gets imported.</p>
  <p><label for="name">Your name</label><br><input id="name" autocomplete="name"></p>
  <p id="resume-info" class="muted"></p>
  <p id="storage-info" class="warn"></p>
  <button class="btn primary" id="begin" type="button">Start</button>
</section>

<main id="work" hidden>
  <details class="card" id="rubric-panel" hidden open>
    <summary>The rubric, as the judge receives it <kbd>R</kbd></summary>
    <pre id="rubric-full" tabindex="0"></pre>
  </details>
  <div class="grid">
    <section class="card" aria-live="polite">
      <div class="meta"><span class="seq" id="seq"></span><span class="task" id="task"></span></div>
      <div class="viewbar">
        <span class="muted" id="view-note"></span>
        <button class="btn small" id="view-toggle" type="button">As the judge sees it <kbd>V</kbd></button>
      </div>
      <div id="readable" class="readable" tabindex="0"></div>
      <pre id="content" tabindex="0" hidden></pre>
      <div class="choices" id="choices"></div>
      <div class="extra">
        <label><input type="checkbox" id="flag"> Ambiguous item <kbd>A</kbd></label>
        <label for="note" class="muted">Note (optional) <kbd>N</kbd></label>
        <textarea id="note" placeholder="Why it is ambiguous, or anything worth recording"></textarea>
      </div>
      <div class="nav">
        <button class="btn" id="back" type="button">&larr; Back</button>
        <button class="btn" id="next" type="button">Next &rarr;</button>
        <button class="btn" id="first-open" type="button">First unanswered <kbd>U</kbd></button>
      </div>
    </section>
    <aside class="card">
      <h2>What the judge is told</h2>
      <pre id="rubric"></pre>
      <p class="muted" id="rubric-note" hidden>The rubric is in the panel at the top (<kbd>R</kbd>).</p>
      <details><summary>The judge's system prompt</summary><pre id="system"></pre></details>
    </aside>
  </div>
</main>
<footer class="muted" id="keys" hidden>
  Keys: number keys choose a label (grounding 1&ndash;3, explainability 0&ndash;3) and move on;
  &larr; / &rarr; back and next; A ambiguous; N note (Esc leaves it); U first unanswered;
  V readable view or as the judge sees it<span id="keys-r" hidden>; R the rubric panel</span>.
</footer>

<script type="application/json" id="agentz-data">__DATA__</script>
<script>
(function () {
  "use strict";
  var DATA = JSON.parse(document.getElementById("agentz-data").textContent);
  var SEQ = DATA.sequence;
  var N = SEQ.length;
  var STORE = "agentz-labels:" + DATA.calibration_fingerprint + ":" + DATA.sequence_sha256;
  var ONLY = DATA.only || null;
  var RUBRIC_STORE = STORE + ":rubric-panel";
  var state = { labeller: "", pos: 0, answers: {} };
  var storageOk = true;
  var shownAt = null;
  var VIEW_STORE = "agentz-labels-view";
  var view = "readable";
  var readableOk = false;
  var WORDS = { supported: "Supported", contradicted: "Contradicted",
                not_enough_evidence: "Not enough evidence" };
  var LEVEL_WORDS = { "0": "None of the three", "1": "One of the three",
                      "2": "Two of the three", "3": "All three" };

  function plainWords(task, value) {
    if (task === "explainability" && LEVEL_WORDS[value]) { return LEVEL_WORDS[value]; }
    if (WORDS[value]) { return WORDS[value]; }
    var s = String(value).replace(/_/g, " ");
    return s.charAt(0).toUpperCase() + s.slice(1);
  }

  // ---- readable view: every value of the item's JSON, in order, with its field name.

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) { n.className = cls; }
    if (text !== undefined) { n.textContent = text; }
    return n;
  }

  function leaves(v, path, out) {
    if (Array.isArray(v)) {
      if (!v.length) { out.push(path); }
      v.forEach(function (x, i) { leaves(x, path + "[" + i + "]", out); });
    } else if (v !== null && typeof v === "object") {
      var ks = Object.keys(v);
      if (!ks.length) { out.push(path); }
      ks.forEach(function (k) { leaves(v[k], path + "." + JSON.stringify(k), out); });
    } else {
      out.push(path);
    }
  }

  function isScalar(v) { return v === null || typeof v !== "object"; }

  function valueNode(v, path, seen) {
    if (Array.isArray(v)) {
      if (!v.length) { seen[path] = 1; return el("span", "empty", "[] (empty list)"); }
      if (v.every(function (x) { return typeof x === "string" || typeof x === "number"; })) {
        var wrap = el("span");
        v.forEach(function (x, i) {
          seen[path + "[" + i + "]"] = 1;
          wrap.appendChild(el("span", "chip", String(x)));
        });
        return wrap;
      }
      var ol = el("ol", "list");
      v.forEach(function (x, i) {
        var li = el("li");
        li.appendChild(valueNode(x, path + "[" + i + "]", seen));
        ol.appendChild(li);
      });
      return ol;
    }
    if (v !== null && typeof v === "object") {
      if (!Object.keys(v).length) { seen[path] = 1; return el("span", "empty", "{} (empty)"); }
      return fieldList(v, path, seen, {});
    }
    seen[path] = 1;
    if (typeof v === "string") {
      return v === "" ? el("span", "empty", '"" (empty text)') : el("span", "str", v);
    }
    return el("code", null, JSON.stringify(v));
  }

  function fieldList(obj, path, seen, skip) {
    var dl = el("dl");
    Object.keys(obj).forEach(function (k) {
      if (skip[k]) { return; }
      dl.appendChild(el("dt", null, k));
      var dd = el("dd");
      dd.appendChild(valueNode(obj[k], path + "." + JSON.stringify(k), seen));
      dl.appendChild(dd);
    });
    return dl;
  }

  function evidenceCard(ev, path, seen) {
    var card = el("div", "ev");
    var head = el("div", "ev-head");
    var skip = {};
    if (typeof ev.evidence_id === "string") {
      head.appendChild(el("span", "fname", "evidence_id "));
      head.appendChild(document.createTextNode(ev.evidence_id));
      seen[path + ".\"evidence_id\""] = 1;
      skip.evidence_id = true;
    } else {
      head.appendChild(el("span", "fname", "evidence item"));
    }
    card.appendChild(head);
    var body = el("div", "ev-body");
    if (typeof ev.text === "string") {
      body.appendChild(el("div", "fname", "text"));
      body.appendChild(el("div", "ev-text", ev.text));
      seen[path + ".\"text\""] = 1;
      skip.text = true;
    }
    if (Object.keys(ev).some(function (k) { return !skip[k]; })) {
      body.appendChild(fieldList(ev, path, seen, skip));
    }
    card.appendChild(body);
    return card;
  }

  function buildReadable(obj, task) {
    var root = el("div");
    var seen = {};
    Object.keys(obj).forEach(function (k) {
      var v = obj[k], path = "." + JSON.stringify(k);
      var sec = el("div", "section");
      if (k === "reason" && typeof v === "string") {
        sec.appendChild(el("div", "fname", "reason (the claim to check)"));
        sec.appendChild(el("p", "claim str", v));
        seen[path] = 1;
      } else if (k === "evidence" && Array.isArray(v) && v.length &&
                 v.every(function (x) { return x !== null && typeof x === "object" && !Array.isArray(x); })) {
        sec.appendChild(el("div", "fname", "evidence (" + v.length + (v.length === 1 ? " item cited)" : " items cited)")));
        v.forEach(function (ev, i) { sec.appendChild(evidenceCard(ev, path + "[" + i + "]", seen)); });
      } else if (k === "outcome" && isScalar(v)) {
        sec.appendChild(el("div", "fname", "outcome"));
        sec.appendChild(el("p", "outcome", typeof v === "string" ? v : JSON.stringify(v)));
        seen[path] = 1;
      } else if (k === "rationale" && Array.isArray(v) && v.length) {
        sec.appendChild(el("div", "fname", "rationale (" + v.length + (v.length === 1 ? " entry)" : " entries)")));
        v.forEach(function (entry, i) {
          var row = el("div", "entry");
          row.appendChild(el("span", "num", String(i + 1)));
          var cell = el("div");
          cell.appendChild(valueNode(entry, path + "[" + i + "]", seen));
          row.appendChild(cell);
          sec.appendChild(row);
        });
      } else {
        var dl = el("dl");
        dl.appendChild(el("dt", null, k));
        var dd = el("dd");
        dd.appendChild(valueNode(v, path, seen));
        dl.appendChild(dd);
        sec.appendChild(dl);
      }
      root.appendChild(sec);
    });
    // Fail closed: every value of the JSON must have been rendered.
    var all = [];
    leaves(obj, "", all);
    if (!all.every(function (p) { return seen[p] === 1; })) { return null; }
    return root;
  }

  function renderReadable(raw, task) {
    var box = $("readable");
    while (box.firstChild) { box.removeChild(box.firstChild); }
    var obj;
    try { obj = JSON.parse(raw); } catch (e) { return false; }
    if (obj === null || typeof obj !== "object" || Array.isArray(obj)) { return false; }
    var built = null;
    try { built = buildReadable(obj, task); } catch (e) { built = null; }
    if (!built) { return false; }
    box.appendChild(built);
    return true;
  }

  function applyView() {
    var raw = view === "raw" || !readableOk;
    $("content").hidden = !raw;
    $("readable").hidden = raw;
    var toggle = $("view-toggle");
    toggle.disabled = !readableOk;
    toggle.firstChild.textContent = view === "raw" ? "Readable " : "As the judge sees it ";
    $("view-note").textContent = !readableOk
      ? "Shown as the judge sees it (this item could not be laid out)."
      : (view === "raw" ? "As the judge sees it: the exact text sent to the judge."
                        : "Readable: the same content, laid out.");
  }

  function toggleView() {
    if (!readableOk) { return; }
    view = view === "raw" ? "readable" : "raw";
    try { window.localStorage.setItem(VIEW_STORE, view); } catch (e) { /* not remembered */ }
    applyView();
    $("content").scrollTop = 0;
    $("readable").scrollTop = 0;
  }

  function $(id) { return document.getElementById(id); }

  function load() {
    try {
      var raw = window.localStorage.getItem(STORE);
      if (raw) {
        var saved = JSON.parse(raw);
        if (saved && typeof saved === "object" && saved.answers) {
          state.labeller = String(saved.labeller || "");
          state.pos = Math.max(0, Math.min(N - 1, Number(saved.pos) || 0));
          state.answers = saved.answers;
        }
      }
    } catch (e) { storageOk = false; }
  }

  function save() {
    try {
      window.localStorage.setItem(STORE, JSON.stringify(state));
      storageOk = true;
    } catch (e) {
      storageOk = false;
      setStatus("Autosave failed: export your labels now.", true);
    }
  }

  function setStatus(text, warn) {
    var s = $("status");
    s.textContent = text;
    s.className = warn ? "warn" : "muted";
  }

  function entry(i) {
    var k = String(i + 1);
    if (!state.answers[k]) {
      state.answers[k] = { label: null, flagged: false, note: "", seconds: 0, labelled_at: null };
    }
    return state.answers[k];
  }

  function answered(i) {
    var e = state.answers[String(i + 1)];
    return !!(e && e.label !== null && e.label !== undefined);
  }

  function working() { return !$("work").hidden; }

  function startClock() { shownAt = (document.hidden || !working()) ? null : performance.now(); }

  function stopClock() {
    if (shownAt === null) { return; }
    var e = entry(state.pos);
    e.seconds = Math.round((Number(e.seconds || 0) + (performance.now() - shownAt) / 1000) * 1000) / 1000;
    shownAt = null;
  }

  function progress() {
    var done = { grounding: 0, explainability: 0 };
    var total = { grounding: 0, explainability: 0 };
    for (var i = 0; i < N; i++) {
      total[SEQ[i].task] += 1;
      if (answered(i)) { done[SEQ[i].task] += 1; }
    }
    [["grounding", "p-g"], ["explainability", "p-e"]].forEach(function (pair) {
      var t = pair[0], bar = $(pair[1]);
      if (!DATA.tasks[t]) { $(pair[1] + "-box").hidden = true; return; }
      bar.max = Math.max(total[t], 1);
      bar.value = done[t];
      $(pair[1] + "-text").textContent = DATA.tasks[t].title + " " + done[t] + " / " + total[t];
    });
    var all = done.grounding + done.explainability;
    $("p-all").textContent = "All " + all + " / " + N;
    return all;
  }

  function render() {
    var item = SEQ[state.pos];
    var task = DATA.tasks[item.task];
    var e = state.answers[String(state.pos + 1)] || {};
    $("seq").textContent = "Item " + (state.pos + 1) + " of " + N;
    $("task").textContent = task.title;
    $("content").textContent = DATA.items[item.key];
    $("content").scrollTop = 0;
    readableOk = renderReadable(DATA.items[item.key], item.task);
    $("readable").scrollTop = 0;
    applyView();
    if (ONLY) { $("rubric-full").textContent = task.rubric; }
    else { $("rubric").textContent = task.rubric; }
    var box = $("choices");
    while (box.firstChild) { box.removeChild(box.firstChild); }
    task.labels.forEach(function (l) {
      var b = document.createElement("button");
      var chosen = e.label === l.value;
      b.type = "button";
      b.className = "choice" + (chosen ? " chosen" : "");
      b.setAttribute("aria-pressed", chosen ? "true" : "false");
      var k = document.createElement("kbd"); k.textContent = l.key;
      var name = document.createElement("span"); name.className = "name";
      var w = document.createElement("strong"); w.textContent = plainWords(item.task, l.value);
      var v = document.createElement("code"); v.textContent = l.value;
      name.appendChild(w); name.appendChild(v);
      var d = document.createElement("span"); d.textContent = l.text;
      b.appendChild(k); b.appendChild(name); b.appendChild(d);
      b.addEventListener("click", function () { choose(l.value); });
      box.appendChild(b);
    });
    $("flag").checked = !!e.flagged;
    $("note").value = e.note || "";
    $("back").disabled = state.pos === 0;
    $("next").disabled = state.pos === N - 1;
    progress();
    startClock();
  }

  function go(i) {
    stopClock();
    state.pos = Math.max(0, Math.min(N - 1, i));
    save();
    render();
    window.scrollTo(0, 0);
  }

  function choose(value) {
    stopClock();
    var e = entry(state.pos);
    e.label = value;
    e.flagged = $("flag").checked;
    e.note = $("note").value;
    e.labelled_at = new Date().toISOString();
    save();
    if (state.pos < N - 1) { go(state.pos + 1); } else { render(); setStatus("Last item answered. Export your labels.", false); }
  }

  function firstOpen() {
    for (var i = 0; i < N; i++) { if (!answered(i)) { go(i); return; } }
    setStatus("Every item is answered. Export your labels.", false);
  }

  function exportLabels() {
    var wasWorking = shownAt !== null;
    stopClock();
    save();
    var rows = [];
    for (var i = 0; i < N; i++) {
      var e = state.answers[String(i + 1)];
      if (e && e.label !== null && e.label !== undefined) {
        rows.push({
          presentation_index: i + 1, item_key: SEQ[i].key, purpose: SEQ[i].task,
          label: e.label, flagged: !!e.flagged, note: e.note || "",
          seconds: Number(e.seconds || 0), labelled_at: e.labelled_at
        });
      }
    }
    var out = {
      tool: DATA.tool, tool_version: DATA.tool_version, labeller: state.labeller,
      only: ONLY, title: DATA.title || null,
      calibration_set: DATA.calibration_set, calibration_fingerprint: DATA.calibration_fingerprint,
      sequence_sha256: DATA.sequence_sha256, exported_at: new Date().toISOString(),
      partial: rows.length < N, presentations_total: N, presentations_answered: rows.length,
      presentations: rows
    };
    var stamp = out.exported_at.replace(/[:.]/g, "-");
    var who = (state.labeller || "unnamed").replace(/[^A-Za-z0-9_-]+/g, "-");
    var name = "calibration-labels-" + (ONLY ? ONLY + "-" : "") + who + "-" + (out.partial ? "partial" : "complete") + "-" + stamp + ".json";
    var blob = new Blob([JSON.stringify(out, null, 2) + "\n"], { type: "application/json" });
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
    setStatus("Exported " + rows.length + " of " + N + (out.partial ? " (partial)" : " (complete)") + ".", false);
    if (wasWorking) { startClock(); }
  }

  function begin() {
    var name = $("name").value.trim();
    if (!name) { $("name").focus(); $("resume-info").textContent = "Type your name first."; return; }
    state.labeller = name;
    save();
    $("start").hidden = true;
    $("work").hidden = false;
    $("keys").hidden = false;
    $("who").textContent = "Labeller: " + name;
    render();
  }

  function toggleRubric() {
    if (!ONLY) { return; }
    var panel = $("rubric-panel");
    panel.open = !panel.open;
    if (panel.open) { panel.scrollIntoView({ block: "start" }); }
  }

  $("system").textContent = DATA.system_prompt;
  if (DATA.title) {
    document.title = DATA.title;
    $("title").textContent = DATA.title;
  }
  if (ONLY) {
    $("rubric-panel").hidden = false;
    $("rubric").hidden = true;
    $("rubric-note").hidden = false;
    $("keys-r").hidden = false;
    $("rubric-full").textContent = DATA.tasks[ONLY].rubric;
    try {
      // Open on first load; afterwards as the labeller left it.
      if (window.localStorage.getItem(RUBRIC_STORE) === "closed") { $("rubric-panel").open = false; }
    } catch (e) { /* open */ }
    $("rubric-panel").addEventListener("toggle", function () {
      try { window.localStorage.setItem(RUBRIC_STORE, $("rubric-panel").open ? "open" : "closed"); }
      catch (e) { /* not remembered */ }
    });
  }
  $("view-toggle").addEventListener("click", toggleView);
  try {
    var savedView = window.localStorage.getItem(VIEW_STORE);
    if (savedView === "raw" || savedView === "readable") { view = savedView; }
  } catch (e) { /* default view */ }
  $("begin").addEventListener("click", begin);
  $("name").addEventListener("keydown", function (ev) { if (ev.key === "Enter") { begin(); } });
  $("back").addEventListener("click", function () { go(state.pos - 1); });
  $("next").addEventListener("click", function () { go(state.pos + 1); });
  $("first-open").addEventListener("click", firstOpen);
  $("export").addEventListener("click", exportLabels);
  $("flag").addEventListener("change", function () { entry(state.pos).flagged = $("flag").checked; save(); });
  $("note").addEventListener("input", function () { entry(state.pos).note = $("note").value; save(); });
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { stopClock(); save(); } else { startClock(); }
  });
  window.addEventListener("pagehide", function () { stopClock(); save(); });
  document.addEventListener("keydown", function (ev) {
    if (!working() || ev.ctrlKey || ev.metaKey || ev.altKey) { return; }
    if (ev.repeat) { return; }  // a held key must not label a run of items
    var tag = (ev.target && ev.target.tagName) || "";
    if (tag === "TEXTAREA" || tag === "INPUT") {
      if (ev.key === "Escape") { ev.target.blur(); }
      return;
    }
    var task = DATA.tasks[SEQ[state.pos].task];
    for (var i = 0; i < task.labels.length; i++) {
      if (task.labels[i].key === ev.key) { ev.preventDefault(); choose(task.labels[i].value); return; }
    }
    var key = ev.key.toLowerCase();
    if (ev.key === "ArrowLeft") { ev.preventDefault(); go(state.pos - 1); }
    else if (ev.key === "ArrowRight") { ev.preventDefault(); go(state.pos + 1); }
    else if (key === "a") { ev.preventDefault(); $("flag").checked = !$("flag").checked; entry(state.pos).flagged = $("flag").checked; save(); }
    else if (key === "n") { ev.preventDefault(); $("note").focus(); }
    else if (key === "u") { ev.preventDefault(); firstOpen(); }
    else if (key === "v") { ev.preventDefault(); toggleView(); }
    else if (key === "r" && ONLY) { ev.preventDefault(); toggleRubric(); }
  });

  load();
  $("name").value = state.labeller;
  var done = 0;
  for (var i = 0; i < N; i++) { if (answered(i)) { done += 1; } }
  if (done) {
    $("resume-info").textContent = "Saved progress found: " + done + " of " + N + " answered" +
      (state.labeller ? " by " + state.labeller : "") + ". Resume continues where you left off.";
    $("begin").textContent = "Resume";
  }
  if (!storageOk) {
    $("storage-info").textContent = "This browser does not allow saving from this file: answers are kept only while the page is open. Export often.";
  }
  progress();
})();
</script>
</body>
</html>
"""
