"""Release-gating eval harness for KYC agents.

Modules: ``runner`` (run any ``KycAgent`` over a split), ``metrics``,
``fairness`` and ``judge`` (scoring), ``stats``, ``calibration`` and
``calibration_data`` (judge calibration and bake-off), ``scorecard`` (the gate),
``heldout`` (the only door to the held-out split), ``broken`` (broken-agent
matrix), ``registry`` and ``cli``.
"""
