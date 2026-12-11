"""Ria (@riapersonalai) — third IP: persona loads and its account maps to the persona path."""

from __future__ import annotations

from src.channels.chloe_agent import _load_persona
from src.ips import registry

RIA_IG_ID = "17841450970892002"
BANNED = ("jackie", "chloe", "jessica", "tcm", "chatdaddy")


def test_ria_account_maps_to_its_persona_path():
    ip = registry.for_account(RIA_IG_ID)
    assert ip is not None and ip.id == "ria"
    assert ip.persona_path.name == "persona.json" and ip.persona_path.parent.name == "ria"


def test_ria_persona_loads_with_greeting_and_link_policy():
    ip = registry.get("ria")
    persona = _load_persona(str(ip.persona_path), ip.persona_path.stat().st_mtime)
    assert 2 <= len(persona.greeting_bubbles) <= 3
    assert "ria.com.ai" in persona.system_prompt
    assert persona.max_bubbles == 3


def test_ria_persona_never_names_other_ips():
    text = registry.get("ria").persona_path.read_text(encoding="utf-8")
    greeting = " ".join(__import__("json").loads(text)["greeting_bubbles"]).lower()
    assert not any(b in greeting for b in BANNED)


def test_ria_keyword_rules_scoped_to_ria_only():
    from src.channels import comment_rules

    comment_rules._load_raw.cache_clear()
    rule = comment_rules.match("INVITE me please", account_id=RIA_IG_ID)
    assert rule is not None and "https://ria.com.ai" in rule.dm_text
    other = comment_rules.match("INVITE me", account_id="27252162571115149")
    assert other is None or "ria.com.ai" not in other.dm_text


def test_gpt6_models_use_max_completion_tokens():
    from src.llm import _uses_max_completion_tokens
    assert _uses_max_completion_tokens("gpt-6-luna")
    assert not _uses_max_completion_tokens("gpt-4o-mini")


def test_ria_persona_runs_on_gpt6_luna_with_reasoning_headroom():
    import json
    persona = json.loads(registry.get("ria").persona_path.read_text(encoding="utf-8"))
    assert persona["model"] == "gpt-6-luna"
    assert persona["max_tokens"] >= 1000
