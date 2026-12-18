"""Fase 19 cierre B — Parte IV: defaults operativos seguros (sin schedulers)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_config_probe(extra_env=None):
    env = dict(os.environ)
    for key in ("AUTO_REFRESH", "ENABLE_AUTO_SETTLEMENT", "ENABLE_CLOSING_SCHEDULER"):
        env.pop(key, None)
    env.update(extra_env or {})
    code = (
        "import json, config\n"
        "from utils.model_identity import model_fingerprint, effective_config_sha256, effective_config_values\n"
        "print(json.dumps({\n"
        "  'auto_refresh': config.AUTO_REFRESH,\n"
        "  'enable_auto_settlement': config.ENABLE_AUTO_SETTLEMENT,\n"
        "  'enable_closing_scheduler': config.ENABLE_CLOSING_SCHEDULER,\n"
        "  'fingerprint': model_fingerprint(),\n"
        "  'effective_config_sha256': effective_config_sha256(),\n"
        "  'covered_keys': sorted(effective_config_values().keys()),\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=str(ROOT), env=env,
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_operational_scheduler_defaults_are_false_without_env():
    data = _run_config_probe()
    assert data["auto_refresh"] is False
    assert data["enable_auto_settlement"] is False
    assert data["enable_closing_scheduler"] is False


def test_operational_scheduler_defaults_keep_fingerprint_and_config_hash():
    default = _run_config_probe()
    explicit_true = _run_config_probe({
        "AUTO_REFRESH": "true",
        "ENABLE_AUTO_SETTLEMENT": "true",
        "ENABLE_CLOSING_SCHEDULER": "true",
    })
    assert explicit_true["auto_refresh"] is True
    assert explicit_true["enable_auto_settlement"] is True
    assert explicit_true["enable_closing_scheduler"] is True
    assert default["fingerprint"] == explicit_true["fingerprint"]
    assert default["effective_config_sha256"] == explicit_true["effective_config_sha256"]
    for key in ("AUTO_REFRESH", "ENABLE_AUTO_SETTLEMENT", "ENABLE_CLOSING_SCHEDULER"):
        assert key not in default["covered_keys"]


def test_env_example_documents_false_scheduler_values():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "\nAUTO_REFRESH=false\n" in text
    assert "\nENABLE_AUTO_SETTLEMENT=false\n" in text
    assert "\nENABLE_CLOSING_SCHEDULER=false\n" in text
