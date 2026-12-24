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
    assert "https://riabiz.ai/welcome" in persona.system_prompt
    assert persona.max_bubbles == 3


def test_ria_persona_never_names_other_ips():
    text = registry.get("ria").persona_path.read_text(encoding="utf-8")
    greeting = " ".join(__import__("json").loads(text)["greeting_bubbles"]).lower()
    assert not any(b in greeting for b in BANNED)


def test_ria_keyword_rules_scoped_to_ria_only():
    from src.channels import comment_rules

    comment_rules._load_raw.cache_clear()
    rule = comment_rules.match("INVITE me please", account_id=RIA_IG_ID)
    assert rule is not None and "https://riabiz.ai/welcome" in rule.dm_text
    other = comment_rules.match("INVITE me", account_id="27252162571115149")
    assert other is None or "riabiz.ai" not in other.dm_text


def test_gpt6_models_use_max_completion_tokens():
    from src.llm import _uses_max_completion_tokens
    assert _uses_max_completion_tokens("gpt-6-luna")
    assert not _uses_max_completion_tokens("gpt-4o-mini")


def test_ria_persona_runs_on_gpt6_luna_with_reasoning_headroom():
    import json
    persona = json.loads(registry.get("ria").persona_path.read_text(encoding="utf-8"))
    assert persona["model"] == "gpt-6-luna"
    assert persona["max_tokens"] >= 1000


# ── RiaBiz: the account serves business owners first (2026-12-23) ─────────────

def _persona_json() -> dict:
    import json
    return json.loads(registry.get("ria").persona_path.read_text(encoding="utf-8"))


def test_ria_greeting_speaks_to_business_owners_first():
    first = _persona_json()["greeting_bubbles"][0].lower()
    assert "riabiz" in first and "business" in first
    assert "https://riabiz.ai" in " ".join(_persona_json()["greeting_bubbles"])


def test_ria_account_exposes_only_riabiz():
    """Shivonne, 2026-12-23: nothing about the personal assistant or AirHub on this account."""
    from src.channels import comment_rules
    comment_rules._load_raw.cache_clear()
    j = _persona_json()
    texts = [j["system_prompt"], j["brand_policy"], *j["greeting_bubbles"], j["comment_ack"]]
    for rule in comment_rules.load_rules():
        if RIA_IG_ID in rule.accounts:
            texts += [rule.dm_text, rule.public_ack]
    for text in texts:
        low = text.lower()
        for leak in ("ria.com.ai", "airhub", "gmail", "personal ai assistant", "front desk for ria "):
            assert leak not in low, leak


def test_ria_feedback_asks_for_whatsapp_and_promises_a_person():
    prompt = _persona_json()["system_prompt"]
    assert "WhatsApp number" in prompt and "a person from our team" in prompt


def test_ria_prompt_never_asks_for_the_email_code():
    assert "Never ask for, accept or repeat a verification code" in _persona_json()["system_prompt"]


def test_riabiz_comment_keywords_send_the_listing_link():
    from src.channels import comment_rules
    comment_rules._load_raw.cache_clear()
    for text in ("RiaBiz", "try riabiz pls", "Get listed!", "想上架"):
        rule = comment_rules.match(text, account_id=RIA_IG_ID)
        assert rule is not None and "https://riabiz.ai/welcome" in rule.dm_text, text


def test_riabiz_keywords_do_not_fire_on_ordinary_words_or_other_accounts():
    from src.channels import comment_rules
    comment_rules._load_raw.cache_clear()
    assert comment_rules.match("Maria loves this material", account_id=RIA_IG_ID) is None
    assert comment_rules.match("listen to this playlist", account_id=RIA_IG_ID) is None
    other = comment_rules.match("riabiz", account_id="27252162571115149")
    assert other is None or "riabiz.ai" not in other.dm_text


def test_ria_never_interviews_and_invites_listing_or_feedback():
    """Shivonne, 2026-12-23: no "What kind of business do you run?"; invite them to list or leave a comment."""
    j = _persona_json()
    assert "Do not ask questions back" in j["system_prompt"]
    assert "then ask about their business" not in j["system_prompt"]
    assert "feedback or comment" in j["greeting_bubbles"][-1]
    assert "?" not in j["greeting_bubbles"][-1]


def test_ria_quotes_the_pro_price_and_only_its_real_benefits():
    """Shivonne, 2026-12-23: RiaBiz Pro is US$1 a month, US$12 a year. Benefits match what the plan unlocks (plan.py)."""
    prompt = _persona_json()["system_prompt"]
    assert "only US$1 a month, billed as US$12 for a full year" in prompt
    # 2026-12-24: Pro has no limit on leads or AI bookings (riabiz.ai/pricing)
    assert "unlimited leads" in prompt and "unlimited bookings" in prompt
    assert "100" not in prompt
    assert "https://riabiz.ai/pricing" in prompt
    assert "don't have the exact price" not in prompt
    for not_in_pro in ("rival suggestions", "priority onboarding", "own photos"):
        assert not_in_pro not in prompt


def test_ria_never_sends_people_to_the_hidden_directory():
    """Shivonne, 2026-12-24: the list of experts and merchants is hidden from the public."""
    whole = str(_persona_json())
    assert "riabiz.ai/experts" not in whole and "riabiz.ai/find" not in whole and "riabiz.ai/hk" not in whole


def test_ria_says_the_ai_assistant_is_a_beta_that_has_not_opened():
    """Shivonne, 2026-12-24: the AI assistant is not built yet; say Beta, coming soon, so owners do not expect it now."""
    j = _persona_json()
    assert "NOT available yet" in j["system_prompt"] and "coming soon as a beta" in j["system_prompt"]
    assert "with an AI twin" not in j["system_prompt"] + " ".join(j["greeting_bubbles"])
