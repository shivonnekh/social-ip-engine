"""Copy what each video says from its Studio card into data/ips/ria/content_notes.json.

    python3 scripts/sync_content_notes.py <cards folder> d68 d64 ...

The comment drafts (src/channels/comment_drafts.py) answer only from these notes. Run it again
after a card's caption or script changes.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "data" / "ips" / "ria" / "content_notes.json"
SCRIPTS = {
    "en": "Script — English", "yue": "劇本 — 粵語", "es": "Script — Español",
    "zh": "劇本 — 普通话 · 简体", "tw": "劇本 — 普通話 · 繁體",
}
CAPTIONS = {
    "en": "EN:", "yue": "粵:", "es": "ES:", "zh": "普通话 · 简体：", "tw": "普通話 · 繁體：",
}


def _section(card: str, heading: str) -> str:
    found = re.search(rf"^## {re.escape(heading)}[^\n]*\n(.*?)(?=^## |\Z)", card, re.M | re.S)
    if not found:
        raise ValueError(f"no section '{heading}'")
    return found[1].strip()


def _spoken(table: str) -> str:
    rows = re.findall(r"^\|\s*\d+\s*\|\s*(.*?)\s*\|", table, re.M)
    if not rows:
        raise ValueError("no spoken lines")
    return "\n".join(rows)


def _caption(captions: str, label: str) -> str:
    found = re.search(rf"^\*\*{re.escape(label)}\*\*(.*?)(?=^\*\*|\Z)", captions, re.M | re.S)
    if not found or not found[1].strip():
        raise ValueError(f"no caption '{label}'")
    return found[1].strip()


def read_card(path: Path, card_id: str) -> dict:
    card = path.read_text(encoding="utf-8")
    captions = _section(card, "文案")
    return {
        "id": card_id,
        "title": card.splitlines()[0].removeprefix("# ").strip(),
        "sources": _section(card, "来源"),
        "languages": {
            lang: {
                "caption": _caption(captions, CAPTIONS[lang]),
                "script": _spoken(_section(card, heading)),
            }
            for lang, heading in SCRIPTS.items() if f"## {heading}" in card
        },
    }


def main(folder: str, card_ids: list[str]) -> None:
    notes = []
    for card_id in card_ids:
        paths = list(Path(folder).glob(f"*-{card_id}-*.md"))
        if len(paths) != 1:
            raise SystemExit(f"{card_id}: expected one card, found {len(paths)}")
        notes.append(read_card(paths[0], card_id))
    OUT.write_text(json.dumps(notes, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(notes)} cards -> {OUT}")


if __name__ == "__main__":
    if len(sys.argv) < 3:
        raise SystemExit(__doc__)
    main(sys.argv[1], sys.argv[2:])
