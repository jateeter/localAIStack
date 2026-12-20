"""Contract tests for .claude/agents/reality-engine-tester.md (localAIStack#134)."""

from __future__ import annotations

import re
from pathlib import Path

AGENT_DOC = Path(__file__).resolve().parents[3] / ".claude" / "agents" / "reality-engine-tester.md"


def test_tester_agent_has_no_hardcoded_engine_ports_or_plaintext_urls() -> None:
    text = AGENT_DOC.read_text(encoding="utf-8")
    assert "ht" + "tp://" not in text, (
        "tester agent must resolve endpoints from the registry, not plaintext URLs"
    )
    assert not re.search(r"\b(?:5000|5001|5100|5101|5300|5301|5600|5601)\b", text), (
        "tester agent must not hardcode static engine ports"
    )


def test_tester_agent_enforces_registry_provenance_five_voters_and_five_layers() -> None:
    text = AGENT_DOC.read_text(encoding="utf-8")
    for required in (
        "RE_REGISTRY_URL",
        "registry-url.sh",
        "--free-ports",
        "verify-build-provenance.py",
        "RealityEngine_CPP",
        "RealityEngine_LSP",
        "RealityEngine_Scala",
        "RealityEngine_Rust",
        "RealityEngine_GO",
        "localAssetStorageStack",
        "localLangChainStack",
        "CLAUDE.md",
        "Service Availability",
        "Instance Registry Alignment",
        "Contract Parity",
        "Byte Equivalence",
        "Integration Success",
    ):
        assert required in text, f"missing required contract element in tester agent: {required}"
