"""IP registry — single source of truth for per-IP configuration.

WHY THIS EXISTS
---------------
Per-IP config (IG account id, language, credential env var names, legacy
name aliases, voice/brand content settings) used to be duplicated across
four hardcoded dicts:

  * src/channels/comment_rules.py  ``_ACCOUNT_LANGUAGE``
  * src/notion_sync.py             ``_IP_ACCOUNT``
  * src/channels/meta_client.py    ``_ACCOUNT_CREDS_ENV``
  * src/web.py                     inline account id + persona wiring

Adding an IP meant touching all four (and forgetting one silently broke
routing — see the language-gate incident class in comment_rules). Now each
IP is ONE directory::

    data/ips/<id>/ip.json        # this registry's schema
    data/ips/<id>/persona.json   # DM persona (PersonaAgent / profile loaders)

Every ``ip.json`` is loaded and schema-validated at import time; a bad or
missing field fails fast with an error naming the file and field, so a
misconfigured IP can never boot into production half-wired.

All lookups are pure functions over immutable records. Inactive IPs
(``"active": false``) still load (so their config is inspectable) but are
excluded from every lookup — flipping the flag retires an IP everywhere
at once.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Final, Mapping

_REPO_ROOT: Final[Path] = Path(__file__).resolve().parent.parent.parent
IPS_DIR: Final[Path] = _REPO_ROOT / "data" / "ips"

_VALID_LANGUAGES: Final[frozenset[str]] = frozenset({"en", "yue"})
# A channel may be in any language: "en", "yue", "es", "tw", ...
_CHANNEL_LANGUAGE: Final = re.compile(r"[a-z]{2,3}")
_VALID_CHANNEL_MODES: Final[frozenset[str]] = frozenset({"canned", "persona", "off"})


class IPRegistryError(RuntimeError):
    """Raised when data/ips/*/ip.json is missing, malformed, or inconsistent."""


@dataclass(frozen=True)
class ChannelConfig:
    """One platform binding for an IP (e.g. its Instagram business account).

    ``token_env`` / ``user_id_env`` are the NAMES of the environment
    variables holding the credentials — never the secrets themselves.
    They intentionally preserve the pre-registry production var names
    (e.g. ``IG_PAGE_ACCESS_TOKEN_JACKIE``) so no deployed env var ever
    needs renaming.
    """

    account_id: str
    account_aliases: tuple[str, ...]
    token_env: str
    user_id_env: str
    comments: str  # "canned" | "persona" | "off"
    dms: str       # "canned" | "persona" | "off"
    # Always answer in this language ("English", "Spanish", ...), whatever the
    # customer writes. "" = the persona decides. Not "English"? Then persona.json
    # needs greeting_bubbles_by_language for it.
    reply_language: str = ""
    # Language of this channel's keyword rules ("" = the IP's language).
    language: str = ""
    # An Instagram account reached through its linked Facebook Page: token_env
    # holds the Page token, and events arrive on /webhook/instagram-page.
    via_page: bool = False


@dataclass(frozen=True)
class ContentConfig:
    """Content-factory settings (voice + infographic branding) for an IP."""

    voice_id: str
    speed: float
    pitch: float
    tts_language: str
    infographic_brand_slug: str


@dataclass(frozen=True)
class FeedbackConfig:
    """Opt-in DM feedback capture: target Notion DB + classifier model."""

    notion_db_id: str
    model: str
    ig_account_id: str = ""  # the IP's IG account, for sender @username lookups
    ig_account_ids: tuple[str, ...] = ()  # all its IG accounts, one per language
    fb_account_ids: tuple[str, ...] = ()  # its Facebook Pages, for sender name lookups


@dataclass(frozen=True)
class IPRecord:
    """Immutable, validated view of one data/ips/<id>/ip.json."""

    id: str
    display_name: str
    language: str  # "en" | "yue"
    active: bool
    aliases: tuple[str, ...]
    channels: Mapping[str, ChannelConfig]  # read-only (MappingProxyType)
    content: ContentConfig
    root_dir: Path  # data/ips/<id>
    feedback: FeedbackConfig | None = None

    @property
    def persona_path(self) -> Path:
        """Path to this IP's DM persona JSON (data/ips/<id>/persona.json)."""
        return self.root_dir / "persona.json"

    def matches_name(self, name: str) -> bool:
        """True when ``name`` contains this IP's id or any alias.

        Substring containment (not equality) mirrors the legacy
        notion_sync matcher: Notion IP Registry titles look like
        "Jackie Chan TCM (jackiechan.tcm)".
        """
        haystack = (name or "").strip().lower()
        if not haystack:
            return False
        return any(needle in haystack for needle in (self.id, *self.aliases))


# ---------------------------------------------------------------------------
# Loading + validation
# ---------------------------------------------------------------------------


def _fail(file: Path, message: str) -> IPRegistryError:
    return IPRegistryError(f"{file}: {message}")


def _require(spec: dict, key: str, kind: type | tuple[type, ...], file: Path) -> object:
    if key not in spec:
        raise _fail(file, f"missing required field {key!r}")
    value = spec[key]
    if not isinstance(value, kind):
        raise _fail(file, f"field {key!r} must be {kind}, got {type(value).__name__}")
    return value


def _parse_channel(name: str, spec: object, file: Path) -> ChannelConfig:
    if not isinstance(spec, dict):
        raise _fail(file, f"channels.{name} must be an object")
    for key in ("account_id", "token_env", "user_id_env", "comments", "dms"):
        if key not in spec or not isinstance(spec[key], str) or not spec[key].strip():
            raise _fail(file, f"channels.{name}.{key} must be a non-empty string")
    for mode_key in ("comments", "dms"):
        if spec[mode_key] not in _VALID_CHANNEL_MODES:
            raise _fail(
                file,
                f"channels.{name}.{mode_key} must be one of "
                f"{sorted(_VALID_CHANNEL_MODES)}, got {spec[mode_key]!r}",
            )
    raw_account_aliases = spec.get("account_aliases", [])
    if not isinstance(raw_account_aliases, list) or not all(
        isinstance(alias, str) for alias in raw_account_aliases
    ):
        raise _fail(file, f"channels.{name}.account_aliases must be a list of strings")
    account_aliases = tuple(
        alias.strip() for alias in raw_account_aliases if alias.strip()
    )
    if len(set(account_aliases)) != len(account_aliases):
        raise _fail(file, f"channels.{name}.account_aliases contains duplicates")
    if spec["account_id"].strip() in account_aliases:
        raise _fail(file, f"channels.{name}.account_aliases repeats account_id")
    reply_language = spec.get("reply_language", "")
    if not isinstance(reply_language, str):
        raise _fail(file, f"channels.{name}.reply_language must be a string")
    language = spec.get("language", "")
    if language and not (isinstance(language, str) and _CHANNEL_LANGUAGE.fullmatch(language)):
        raise _fail(file, f"channels.{name}.language must be a short code such as 'es'")
    via_page = spec.get("via_page", False)
    if not isinstance(via_page, bool):
        raise _fail(file, f"channels.{name}.via_page must be true or false")
    return ChannelConfig(
        account_id=spec["account_id"].strip(),
        account_aliases=account_aliases,
        token_env=spec["token_env"].strip(),
        user_id_env=spec["user_id_env"].strip(),
        comments=spec["comments"],
        dms=spec["dms"],
        reply_language=reply_language.strip(),
        language=language,
        via_page=via_page,
    )


def _parse_content(spec: object, file: Path) -> ContentConfig:
    if not isinstance(spec, dict):
        raise _fail(file, "field 'content' must be an object")
    for key in ("voice_id", "tts_language", "infographic_brand_slug"):
        if key not in spec or not isinstance(spec[key], str) or not spec[key].strip():
            raise _fail(file, f"content.{key} must be a non-empty string")
    for key in ("speed", "pitch"):
        if key not in spec or isinstance(spec[key], bool) \
                or not isinstance(spec[key], (int, float)):
            raise _fail(file, f"content.{key} must be a number")
    return ContentConfig(
        voice_id=spec["voice_id"].strip(),
        speed=float(spec["speed"]),
        pitch=float(spec["pitch"]),
        tts_language=spec["tts_language"].strip(),
        infographic_brand_slug=spec["infographic_brand_slug"].strip(),
    )


def _parse_feedback(
    spec: object, file: Path, ig_account_id: str = "",
    ig_account_ids: tuple[str, ...] = (), fb_account_ids: tuple[str, ...] = (),
) -> FeedbackConfig | None:
    if spec is None:
        return None
    if not isinstance(spec, dict):
        raise _fail(file, "field 'feedback' must be an object")
    for key in ("notion_db_id", "model"):
        if not isinstance(spec.get(key), str) or not spec[key].strip():
            raise _fail(file, f"feedback.{key} must be a non-empty string")
    return FeedbackConfig(
        notion_db_id=spec["notion_db_id"].strip(), model=spec["model"].strip(),
        ig_account_id=ig_account_id, ig_account_ids=ig_account_ids, fb_account_ids=fb_account_ids,
    )


def _parse_aliases(value: object, file: Path) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        raise _fail(file, "field 'aliases' must be a list of strings")
    aliases = tuple(a.strip().lower() for a in value if a.strip())
    if len(set(aliases)) != len(aliases):
        raise _fail(file, "field 'aliases' contains duplicates")
    return aliases


def _parse_ip(ip_dir: Path) -> IPRecord:
    file = ip_dir / "ip.json"
    try:
        spec = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise _fail(file, f"cannot read/parse JSON: {exc}") from exc
    if not isinstance(spec, dict):
        raise _fail(file, "root must be a JSON object")

    ip_id = str(_require(spec, "id", str, file)).strip().lower()
    if ip_id != ip_dir.name:
        raise _fail(file, f"field 'id' ({ip_id!r}) must match directory name {ip_dir.name!r}")

    language = str(_require(spec, "language", str, file))
    if language not in _VALID_LANGUAGES:
        raise _fail(
            file,
            f"field 'language' must be one of {sorted(_VALID_LANGUAGES)}, got {language!r}",
        )

    channels_spec = _require(spec, "channels", dict, file)
    channels = {
        str(name): _parse_channel(str(name), chan, file)
        for name, chan in channels_spec.items()
    }
    if not channels:
        raise _fail(file, "field 'channels' must define at least one channel")

    persona = ip_dir / "persona.json"
    if not persona.is_file():
        raise _fail(file, f"companion persona.json not found at {persona}")

    return IPRecord(
        id=ip_id,
        display_name=str(_require(spec, "display_name", str, file)).strip(),
        language=language,
        active=bool(_require(spec, "active", bool, file)),
        aliases=_parse_aliases(_require(spec, "aliases", list, file), file),
        channels=MappingProxyType(channels),
        content=_parse_content(_require(spec, "content", dict, file), file),
        root_dir=ip_dir,
        feedback=_parse_feedback(
            spec.get("feedback"), file,
            channels["instagram"].account_id if "instagram" in channels else "",
            tuple(c.account_id for name, c in channels.items() if name.startswith("instagram")),
            # One Page per language: "facebook_en", "facebook_yue", ... The bare name
            # "facebook" also turns on post mirroring (see notion_publish).
            tuple(c.account_id for name, c in channels.items() if name.startswith("facebook")),
        ),
    )


def _check_cross_ip_uniqueness(records: tuple[IPRecord, ...], root: Path) -> None:
    seen_accounts: dict[str, str] = {}
    seen_names: dict[str, str] = {}
    for ip in records:
        for name in (ip.id, *ip.aliases):
            if name in seen_names:
                raise IPRegistryError(
                    f"{root}: name/alias {name!r} used by both "
                    f"{seen_names[name]!r} and {ip.id!r}"
                )
            seen_names[name] = ip.id
        for channel in ip.channels.values():
            for account_id in (channel.account_id, *channel.account_aliases):
                if account_id in seen_accounts:
                    raise IPRegistryError(
                        f"{root}: account id {account_id!r} claimed by both "
                        f"{seen_accounts[account_id]!r} and {ip.id!r}"
                    )
                seen_accounts[account_id] = ip.id


def load_registry(root: Path | None = None) -> tuple[IPRecord, ...]:
    """Load + validate every ``<root>/*/ip.json``. Deterministic (sorted by id).

    Raises IPRegistryError naming the offending file/field on ANY problem —
    a partially valid registry is never returned.
    """
    base = root if root is not None else IPS_DIR
    ip_files = sorted(base.glob("*/ip.json")) if base.is_dir() else []
    if not ip_files:
        raise IPRegistryError(f"{base}: no ip.json files found — registry is empty")
    records = tuple(_parse_ip(f.parent) for f in ip_files)
    _check_cross_ip_uniqueness(records, base)
    return records


# Loaded once at import — fail fast on a bad registry before serving traffic.
_RECORDS: Final[tuple[IPRecord, ...]] = load_registry()


# ---------------------------------------------------------------------------
# Pure lookups
# ---------------------------------------------------------------------------


def all_ips(records: tuple[IPRecord, ...] | None = None) -> tuple[IPRecord, ...]:
    """Every registered IP (including inactive ones), sorted by id."""
    return records if records is not None else _RECORDS


def _active(records: tuple[IPRecord, ...] | None) -> tuple[IPRecord, ...]:
    return tuple(ip for ip in all_ips(records) if ip.active)


def get(ip_id: str, records: tuple[IPRecord, ...] | None = None) -> IPRecord:
    """The IP with this exact id. Raises KeyError for unknown ids."""
    wanted = (ip_id or "").strip().lower()
    for ip in all_ips(records):
        if ip.id == wanted:
            return ip
    raise KeyError(f"unknown IP id {ip_id!r} — known: {[i.id for i in all_ips(records)]}")


def for_account(
    account_id: str | None, records: tuple[IPRecord, ...] | None = None,
) -> IPRecord | None:
    """The active IP owning this platform account id, or None."""
    if not account_id:
        return None
    for ip in _active(records):
        if any(
            account_id in (c.account_id, *c.account_aliases)
            for c in ip.channels.values()
        ):
            return ip
    return None


def persona_dm_channels(ip: IPRecord) -> tuple[ChannelConfig, ...]:
    """Every channel on this IP configured for persona-driven DMs.

    Exists so callers (namely ``web.py``'s startup agent-registration loop)
    register a persona agent for EVERY platform an IP is live on, not just
    whichever platform the caller happened to hardcode a channel name for.

    Missing this once already caused a real production incident
    (2026-07-07): ``web.py`` only ever read ``ip.channels.get("instagram")``,
    so when Jackie's Facebook Page went live it was never registered —
    ``_get_agent()`` found nothing for the FB Page's account id and
    silently fell back to the DEFAULT agent (Chloe, Cantonese), so an
    English-only persona's Facebook DMs replied in Cantonese to a real
    user. Iterating every channel here means adding a NEW platform to an
    IP's ``ip.json`` is enough on its own — no matching web.py edit needed.
    """
    return tuple(c for c in ip.channels.values() if c.dms == "persona")


def account_language(
    account_id: str | None, records: tuple[IPRecord, ...] | None = None,
) -> str:
    """Expected content language for an account ("" when unregistered).

    Drop-in replacement for the old ``_ACCOUNT_LANGUAGE.get(id, "")`` gate
    in comment_rules — unknown accounts return "" (no language gate).
    """
    ip = for_account(account_id, records)
    if ip is None:
        return ""
    channel = next(
        c for c in ip.channels.values() if account_id in (c.account_id, *c.account_aliases))
    return channel.language or ip.language


def via_page_accounts(records: tuple[IPRecord, ...] | None = None) -> frozenset[str]:
    """Instagram account ids that are reached through their Facebook Page."""
    return frozenset(
        c.account_id for ip in _active(records) for c in ip.channels.values() if c.via_page)


def token_envs_for_account(
    account_id: str | None, records: tuple[IPRecord, ...] | None = None,
) -> tuple[str, str] | None:
    """(token_env_name, user_id_env_name) for an account id, or None.

    Returns env var NAMES, not secrets. None means the caller should fall
    back to its platform-default credentials (legacy meta_client behaviour).
    """
    if not account_id:
        return None
    for ip in _active(records):
        for channel in ip.channels.values():
            if account_id in (channel.account_id, *channel.account_aliases):
                return (channel.token_env, channel.user_id_env)
    return None


def canonical_account_id(
    account_id: str | None, records: tuple[IPRecord, ...] | None = None,
) -> str:
    """Return the current channel account id for a canonical or legacy id."""
    if not account_id:
        return ""
    for ip in _active(records):
        for channel in ip.channels.values():
            if account_id in (channel.account_id, *channel.account_aliases):
                return channel.account_id
    return account_id


def resolve_ip_name(
    name_or_alias: str, records: tuple[IPRecord, ...] | None = None,
) -> IPRecord | None:
    """Resolve a human/Notion IP name (or legacy alias) to an active IP.

    Case-insensitive substring containment of the id/alias in the given
    name — mirrors the legacy notion_sync matcher, so titles like
    "Jackie Chan TCM (jackiechan.tcm)" and legacy names like "jessica"
    both resolve. Returns None when nothing matches.
    """
    for ip in _active(records):
        if ip.matches_name(name_or_alias):
            return ip
    return None
