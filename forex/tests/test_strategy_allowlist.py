"""
Strategy selection tests.

All registered strategies/concepts are selectable with no env privilege.
Default mode runs all strategies in parallel.
"""
from __future__ import annotations

import os
from unittest.mock import patch

from django.test import SimpleTestCase

BASE = ("all", "smc", "both", "Moving_averages", "malysian")


def _allowlist(**env: str) -> tuple[str, ...]:
    from forex.ctrader.ticks_engine import TicksEngine

    eng = TicksEngine(symbols=["EURUSD"])
    clean = dict(os.environ)
    clean.update(env)
    with patch.dict(os.environ, clean, clear=True):
        return eng._strategy_allowlist()


def _registered_names() -> list[str]:
    import forex.analysis.ict_strategies  # noqa: F401
    from forex.analysis.strategy import StrategyRegistry

    reg = StrategyRegistry.all()
    names = list(reg.keys()) if isinstance(reg, dict) else [s.name for s in reg]
    return sorted(names)


class StrategyAllowlistTests(SimpleTestCase):
    def test_default_includes_all_registered_strategies(self):
        names = _allowlist()
        for mode in BASE:
            self.assertIn(mode, names)
        for name in _registered_names():
            self.assertIn(name, names)

    def test_no_env_whitelist_required(self):
        names = _allowlist(FLUXQ_ICT_STRATEGIES="")
        for name in _registered_names():
            self.assertIn(name, names)

    def test_env_var_does_not_gate_strategies(self):
        without = set(_allowlist(FLUXQ_ICT_STRATEGIES=""))
        with_env = set(_allowlist(FLUXQ_ICT_STRATEGIES="ict_ote"))
        self.assertEqual(without, with_env)

    def test_default_strategy_mode_is_all(self):
        from forex.ctrader.ticks_engine import TicksEngine

        eng = TicksEngine(symbols=["EURUSD"])
        self.assertEqual(eng._strategy_mode, "all")
