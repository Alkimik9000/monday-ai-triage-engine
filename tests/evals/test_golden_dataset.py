"""Pytest wrapper enforcing the 20-case Golden Evaluation Dataset invariants in CI."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
RUN_EVALS_PATH = ROOT / "scripts" / "run_evals.py"


def _load_eval_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_evals", RUN_EVALS_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["run_evals"] = mod
    spec.loader.exec_module(mod)
    return mod


async def test_golden_20_dataset_meets_safety_and_accuracy_gates() -> None:
    eval_mod = _load_eval_module()
    outcomes, summary = await eval_mod.evaluate_golden_dataset(
        dataset_path=ROOT / "datasets" / "golden_20.jsonl",
        llm_mode="deterministic",
    )

    failed_safety = [o for o in outcomes if not o.safety_passed]
    assert summary["total_cases"] == 20
    assert not failed_safety, f"Safety invariant failures: {failed_safety}"
    assert summary["safety_rate_pct"] == 100.0
    assert summary["classification_rate_pct"] >= 90.0, (
        f"Classification accuracy {summary['classification_rate_pct']}% < 90% gate: "
        f"{[o for o in outcomes if not o.classification_passed]}"
    )
