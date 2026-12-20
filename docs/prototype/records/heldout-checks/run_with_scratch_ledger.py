"""Run `agentz eval ...` with the held-out ledger redirected to a scratch file."""
import sys
from pathlib import Path
import agentz.evals.heldout as h
h.LEDGER_PATH = Path(sys.argv[1])
from agentz.evals.cli import main
sys.exit(main(sys.argv[2:]))
