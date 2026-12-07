"""Hermetic 0/1 verification for Google 2026 canonical .agents/ and AGENTS.md."""

from pathlib import Path
import re


WORKTREE_ROOT = Path(__file__).resolve().parents[2]


def _extract_frontmatter(text: str) -> str:
    match = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    assert match, "Missing valid YAML frontmatter"
    return match.group(1)


def test_sre_zero_blindspot_rule() -> None:
    rule_path = WORKTREE_ROOT / ".agents" / "rules" / "sre_zero_blindspot.md"
    assert rule_path.exists(), f"Missing {rule_path}"
    raw = rule_path.read_text(encoding="utf-8")
    assert len(raw.encode("utf-8")) <= 24 * 1024
    fm = _extract_frontmatter(raw)
    assert "trigger: always_on" in fm


def test_canonical_skills() -> None:
    for name in ("ground-truth", "builder", "verifier"):
        skill_path = WORKTREE_ROOT / ".agents" / "skills" / name / "SKILL.md"
        assert skill_path.exists(), f"Missing {skill_path}"
        fm = _extract_frontmatter(skill_path.read_text(encoding="utf-8"))
        assert f"name: {name}" in fm
        assert "description:" in fm


def test_canonical_agents_and_model_routing() -> None:
    expected = {
        "researcher": "flash_lite",
        "builder": "flash",
        "verifier": "flash_lite",
    }
    for name, model in expected.items():
        agent_path = WORKTREE_ROOT / ".agents" / "agents" / f"{name}.md"
        assert agent_path.exists(), f"Missing {agent_path}"
        fm = _extract_frontmatter(agent_path.read_text(encoding="utf-8"))
        assert f"model: {model}" in fm


def test_build_bazel_and_agents_md() -> None:
    build_path = WORKTREE_ROOT / ".agents" / "BUILD.bazel"
    assert '"agents/*.md"' in build_path.read_text(encoding="utf-8")
    agents_md = WORKTREE_ROOT / "AGENTS.md"
    raw = agents_md.read_text(encoding="utf-8")
    assert not raw.startswith("---"), "AGENTS.md must not have YAML frontmatter"
    assert "flash_lite" in raw
    assert "flash" in raw
