"""Unit tests for v2 OpenEvolve pipeline & prompt fixes."""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest

from openevolve.config import Config, DatabaseConfig, EvaluatorConfig, PromptConfig, load_config
from openevolve.database import Program, ProgramDatabase
from openevolve.evaluation_result import EvaluationResult
from openevolve.evaluator import Evaluator
from openevolve.prompt.sampler import PromptSampler
from openevolve.utils.code_utils import (
    apply_diff,
    extract_diffs,
    parse_full_rewrite,
    strip_thinking_blocks,
)


def test_strip_thinking_blocks_variants():
    # 1. Closed <think>...</think> containing a draft SEARCH/REPLACE block
    raw = (
        "<think>\nLet me draft an idea:\n"
        "<<<<<<< SEARCH\nreturn a;\n=======\nreturn WRONG_DRAFT;\n>>>>>>> REPLACE\n"
        "Wait, better idea below.\n</think>\n\n"
        "Here is the real change:\n"
        "<<<<<<< SEARCH\nreturn a;\n=======\nreturn b;\n>>>>>>> REPLACE\n"
    )
    diffs = extract_diffs(raw)
    assert diffs == [("return a;", "return b;")]
    assert apply_diff("int f() {\nreturn a;\n}", raw) == "int f() {\nreturn b;\n}"

    # 2. Chat-template prefilled '<think>' (response starts mid-thought without opening tag)
    prefilled = (
        "Drafting inside prefilled think:\n"
        "<<<<<<< SEARCH\nreturn a;\n=======\nreturn BAD;\n>>>>>>> REPLACE\n"
        "</think>\n"
        "<<<<<<< SEARCH\nreturn a;\n=======\nreturn good;\n>>>>>>> REPLACE"
    )
    assert extract_diffs(prefilled) == [("return a;", "return good;")]

    # 3. Truncated unclosed <think> (hit max_tokens before </think>)
    truncated = (
        "<think>\nStill thinking when max_tokens hit...\n"
        "<<<<<<< SEARCH\nreturn a;\n=======\nreturn partial;\n>>>>>>> REPLACE"
    )
    assert strip_thinking_blocks(truncated) == ""
    assert extract_diffs(truncated) == []
    assert parse_full_rewrite(truncated, language="c") is None


def test_per_iteration_seed_formula():
    base_seed = 42
    seeds = [
        int(hashlib.md5(f"{base_seed}:iter:{it}".encode()).hexdigest()[:8], 16) % (2**31)
        for it in range(1, 10)
    ]
    assert all(isinstance(s, int) and 0 <= s < 2**31 for s in seeds)
    assert len(set(seeds)) == len(seeds)
    # Deterministic across calls
    again = int(hashlib.md5(f"{base_seed}:iter:1".encode()).hexdigest()[:8], 16) % (2**31)
    assert seeds[0] == again


def test_stationary_feature_bounds_resist_outliers():
    cfg = DatabaseConfig(
        population_size=50,
        num_islands=2,
        feature_dimensions=["avg_p95_latency_ratio", "avg_all_dl_p90_prb_ratio"],
        feature_bounds={
            "avg_p95_latency_ratio": [0.0, 1.6],
            "avg_all_dl_p90_prb_ratio": [0.0, 1.0],
        },
        feature_bins=16,
    )
    db = ProgramDatabase(cfg)
    p_seed = Program(
        id="seed",
        code="int x = 1;",
        metrics={
            "combined_score": 0.73,
            "avg_p95_latency_ratio": 0.45,
            "avg_all_dl_p90_prb_ratio": 0.52,
        },
    )
    coords_before = db._calculate_feature_coords(p_seed)
    db.add(p_seed, iteration=0)

    # Inject extreme congestion outlier (ratio = 280.0)
    p_outlier = Program(
        id="outlier",
        code="int x = 2;",
        metrics={
            "combined_score": 0.01,
            "avg_p95_latency_ratio": 280.0,
            "avg_all_dl_p90_prb_ratio": 1.0,
        },
    )
    outlier_coords = db._calculate_feature_coords(p_outlier)
    db.add(p_outlier, iteration=1)

    # Healthy program's bin coordinates remain completely unchanged
    coords_after = db._calculate_feature_coords(p_seed)
    assert coords_before == coords_after
    assert coords_before == [4, 8]
    assert outlier_coords == [15, 15]


def test_yaml_loads_feature_bounds_and_migration():
    repo_root = Path(__file__).resolve().parents[2]
    sched_yaml = (
        repo_root
        / "evolve_scheduler"
        / "configs_nov_2026_row2b"
        / "openevolve_config_unweighted.yaml"
    )
    cfg = load_config(sched_yaml)
    assert cfg.llm.primary_model == "qwen3.5-27b"
    assert cfg.database.migration_interval == 5
    assert cfg.prompt.suggest_simplification_after_chars == 7000
    assert cfg.database.feature_bounds == {
        "avg_p95_latency_ratio": [0.0, 1.6],
        "avg_all_dl_p90_prb_ratio": [0.0, 1.0],
    }

    # Verify both Scheduler and ECN weighted + unweighted templates render cleanly via PromptSampler
    for cfg_rel, seed_rel in [
        ("evolve_scheduler/configs_nov_2026_row2b/openevolve_config_unweighted.yaml", "evolve_scheduler/initial_programs/ltti.c"),
        ("evolve_scheduler/configs_nov_2026_row2b/openevolve_config_weighted.yaml", "evolve_scheduler/initial_programs/ltti.c"),
        ("evolve_ecn_marking/configs_nov_2026_row1b/openevolve_config_unweighted.yaml", "evolve_ecn_marking/initial_programs/evolved_drb_ecn.c"),
        ("evolve_ecn_marking/configs_nov_2026_row1b/openevolve_config_weighted.yaml", "evolve_ecn_marking/initial_programs/evolved_drb_ecn.c"),
    ]:
        c = load_config(repo_root / cfg_rel)
        sampler = PromptSampler(c.prompt)
        code = (repo_root / seed_rel).read_text(encoding="utf-8")
        rendered = sampler.build_prompt(
            current_program=code,
            parent_program=code,
            program_metrics={"combined_score": 0.70, "sla_pass_fraction": 1.0},
            previous_programs=[],
            top_programs=[],
            inspirations=[],
            language="c",
            evolution_round=1,
            diff_based_evolution=True,
            program_artifacts={"scenario_summary": "ok"},
            feature_dimensions=c.database.feature_dimensions,
        )
        assert "EVOLVE-BLOCK" in rendered["system"]
        assert "EVOLVE-BLOCK" in rendered["user"]
        assert "Consider simplifying" not in rendered["user"]


def test_prompt_sampler_outcome_and_neutral_summaries():
    sampler = PromptSampler(PromptConfig(num_top_programs=2, num_diverse_programs=1))
    feature_dims = ["avg_p95_latency_ratio", "avg_all_dl_p90_prb_ratio"]
    prev = [
        {
            "id": "p1",
            "code": "/* c code */\nfor (int i=0; i<4; i++) { while (0) {} }",
            "metrics": {
                "combined_score": 0.7800,
                "sla_pass_fraction": 1.0,
                "avg_p95_latency_ratio": 0.35,
                "avg_all_dl_p90_prb_ratio": 0.44,
                "worst_all_dl_p90_prb_ratio": 1.0,
                "compile_success": 1.0,
            },
            "metadata": {
                "changes": "Reduced PRB burst cap",
                "parent_metrics": {
                    "combined_score": 0.7300,
                    "avg_p95_latency_ratio": 0.42,
                    "avg_all_dl_p90_prb_ratio": 0.54,
                },
            },
        }
    ]
    history = sampler._format_evolution_history(
        previous_programs=prev,
        top_programs=prev,
        inspirations=prev,
        language="c",
        feature_dimensions=feature_dims,
    )
    assert "Improved combined_score 0.7300 -> 0.7800 (+0.0500)" in history
    assert "Excellent worst_all_dl_p90_prb_ratio" not in history
    assert "Excellent compile_success" not in history
    assert "Performs well on worst_all_dl_p90_prb_ratio" not in history
    assert "combined_score=0.7800" in history


def test_cascade_stage3_exception_and_partial_recovery(tmp_path: Path):
    # 1. Stage 3 exception must zero combined_score (never leak stage2's 0.75)
    eval_exc = tmp_path / "eval_exc.py"
    eval_exc.write_text(
        "def evaluate(p):\n"
        "    return evaluate_stage1(p)\n"
        "def evaluate_stage1(p):\n"
        "    return {'combined_score': 0.5, 'compile_success': 1.0}\n"
        "def evaluate_stage2(p):\n"
        "    return {'combined_score': 0.75, 'smoke_passed': 1.0}\n"
        "def evaluate_stage3(p):\n"
        "    raise RuntimeError('boom in stage3')\n",
        encoding="utf-8",
    )
    ev = Evaluator(
        EvaluatorConfig(cascade_evaluation=True, cascade_thresholds=[0.4, 0.4], timeout=10),
        str(eval_exc),
        suffix=".c",
    )
    metrics = asyncio.run(ev.evaluate_program("int main() { return 0; }", "prog-exc"))
    assert metrics["combined_score"] == 0.0
    assert metrics["run_failed"] == 1.0
    assert metrics["stage3_passed"] == 0.0

    # 2. Stage 3 timeout calls get_partial_stage3_result with file stem (no NameError)
    seen_file = tmp_path / "seen_stem.txt"
    eval_to = tmp_path / "eval_timeout.py"
    eval_to.write_text(
        "import time\n"
        f"SEEN = {str(seen_file)!r}\n"
        "def evaluate(p):\n"
        "    return evaluate_stage1(p)\n"
        "def evaluate_stage1(p):\n"
        "    return {'combined_score': 0.5, 'compile_success': 1.0}\n"
        "def evaluate_stage2(p):\n"
        "    return {'combined_score': 0.80, 'smoke_passed': 1.0}\n"
        "def get_stage3_timeout():\n"
        "    return 0.2\n"
        "def evaluate_stage3(p):\n"
        "    time.sleep(1.5)\n"
        "    return {'combined_score': 0.90}\n"
        "def get_partial_stage3_result(stem):\n"
        "    open(SEEN, 'w').write(stem)\n"
        "    return {'combined_score': 0.0, 'stage3_timeout_partial': 1.0, 'run_failed': 1.0}\n",
        encoding="utf-8",
    )
    ev_to = Evaluator(
        EvaluatorConfig(cascade_evaluation=True, cascade_thresholds=[0.4, 0.4], timeout=5),
        str(eval_to),
        suffix=".c",
    )
    m_to = asyncio.run(ev_to.evaluate_program("int main() { return 0; }", "abc-123"))
    assert seen_file.is_file()
    assert seen_file.read_text() != ""
    assert m_to["combined_score"] == 0.0
    assert m_to.get("stage3_timeout_partial") == 1.0
