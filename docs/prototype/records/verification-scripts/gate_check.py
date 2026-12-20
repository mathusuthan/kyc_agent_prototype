"""Run CLI commands in-process with every non-local socket blocked, and report exit codes."""
import contextlib, io, os, socket, sys
for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "TYPESAFE_API_KEY"):
    os.environ.pop(k, None)
attempts = []
def blocked(self, address):
    attempts.append(address); raise RuntimeError(f"NETWORK BLOCKED {address!r}")
socket.socket.connect = blocked; socket.socket.connect_ex = blocked
from agentz.cli import main
R = sys.argv[1]
cmds = [
    "eval calibrate --judge jev", "eval calibrate --judge claude", "eval calibrate --judge jev-cascade",
    "eval bakeoff --judges jev claude", "eval run --agent pipeline --judge heuristic-stub --limit 5",
    "eval run --agent pipeline-stub --judge jev --limit 5", "eval run --agent pipeline-stub --judge claude --mode batch --limit 5",
    "eval heldout --agent pipeline --reason check", "run --llm anthropic --limit 2", "run-case --llm anthropic --case-id G-00001",
    "eval calibrate --judge jev --paid",
]
for c in cmds:
    buf = io.StringIO(); n0 = len(attempts)
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = main(c.split())
    except SystemExit as e:
        code = e.code
    except BaseException as e:
        code = f"EXC {type(e).__name__}: {str(e)[:80]}"
    text = buf.getvalue()
    last = [l for l in text.strip().splitlines() if l.strip()][-1][:120] if text.strip() else ""
    print(f"exit={code!s:<4} net_attempts={len(attempts) - n0} dry={'Dry run' in text!s:<5} | agentz {c}\n      {last}")
