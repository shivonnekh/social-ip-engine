"""Connect every RiaBiz Facebook Page and its Instagram that ``data/ips/ria/ip.json`` lists.

To add a language:
  1. ``data/ips/ria/ip.json``: a ``facebook_<lang>`` and an ``instagram_<lang>`` channel.
  2. ``data/ips/ria/persona.json``: its greeting under ``greeting_bubbles_by_language``.
  3. ``data/channels/comment_responses.json``: its comment keywords.
  4. Run the tests (``tests/test_riabiz_language_accounts.py`` checks every channel), merge.
  5. ``python scripts/connect_riabiz_accounts.py --connect`` (deploys the latest origin/main)

``--list`` shows the RiaBiz Pages the token can see; NEW means not in ip.json yet.

Safe to run again: it saves only settings that changed. Pages are subscribed only once the live
server has loaded all of them. Operator tool: needs the Render CLI login (~/.render/cli.yaml) and
a long-lived Facebook user token (~/.ria_fb_user_token). Never prints a token.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
RENDER = "https://api.render.com/v1"
SERVICE = "srv-d879lsmq1p3s73av6f80"
RENDER_OWNER = "tea-d467almuk2gs73cvmd60"
GRAPH = "https://graph.facebook.com/v23.0"
META_APP = "1546738537122434"
SITE = "https://tcm-jessica.onrender.com"
PAGE_FIELDS = "messages,messaging_postbacks,feed"
INSTAGRAM_FIELDS = "comments,messages,messaging_postbacks"
FAILED = {"build_failed", "update_failed", "canceled", "deactivated", "pre_deploy_failed"}


def call(url: str, method: str = "GET", body: Any = None, key: str = "") -> Any:
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"} if key else {}
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(url, method=method, headers=headers, data=data)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = re.sub(r"(EAA|IGAA|rnd_)[\w-]+", "<hidden>", exc.read().decode()[:300])
        path = url.split("?")[0]
        raise SystemExit(f"HTTP {exc.code} from {path}: {detail}") from None


def graph(path: str, method: str = "GET", **params: str) -> Any:
    return call(f"{GRAPH}/{path}?{urllib.parse.urlencode(params)}", method)


class Render:
    def __init__(self) -> None:
        config = (Path.home() / ".render/cli.yaml").read_text()
        found = re.search(r'\bkey:\s*["\']?(rnd_\w+)', config)
        if not found:
            raise SystemExit("No Render key in ~/.render/cli.yaml: run `render login`")
        self.key = found.group(1)

    def env(self) -> dict[str, str]:
        values: dict[str, str] = {}
        cursor = ""
        while True:
            page = call(f"{RENDER}/services/{SERVICE}/env-vars?limit=100&cursor={cursor}",
                        key=self.key)
            values |= {row["envVar"]["key"]: row["envVar"]["value"] for row in page}
            if len(page) < 100:
                return values
            cursor = page[-1]["cursor"]

    def save(self, name: str, value: str) -> None:
        """One key at a time: the bulk route deletes every setting it is not given."""
        call(f"{RENDER}/services/{SERVICE}/env-vars/{name}", "PUT", {"value": value}, self.key)

    def deploy(self, commit: str) -> None:
        deploys = f"{RENDER}/services/{SERVICE}/deploys"
        deploy_id = call(deploys, "POST", {"commitId": commit}, self.key)["id"]
        print(f"deploying {commit[:7]} ({deploy_id})", flush=True)
        for _ in range(110):
            status = call(f"{deploys}/{deploy_id}", key=self.key)["status"]
            if status == "live":
                return
            if status in FAILED:
                raise SystemExit(f"deploy {status}: nothing was connected")
            time.sleep(8)
        raise SystemExit("deploy did not finish in time: nothing was connected")

    def wait_for_accounts(self, accounts: set[str], since: datetime) -> None:
        missing = accounts
        for _ in range(12):
            query = urllib.parse.urlencode({
                "ownerId": RENDER_OWNER, "resource": SERVICE, "direction": "backward", "limit": 100,
                "text": "agent registered for account", "startTime": since.isoformat(),
                "endTime": datetime.now(UTC).isoformat()})
            text = " ".join(x["message"] for x in call(f"{RENDER}/logs?{query}", key=self.key)["logs"])
            missing = {a for a in accounts if a not in text}
            if not missing:
                return
            time.sleep(5)
        raise SystemExit(f"live server did not load {sorted(missing)}: nothing was connected")


def configured() -> dict[str, dict[str, dict[str, str]]]:
    """{token env name: {"facebook": channel, "instagram": channel}}, one per language."""
    channels = json.loads((ROOT / "data/ips/ria/ip.json").read_text(encoding="utf-8"))["channels"]
    pairs: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
    for name, channel in channels.items():
        pairs[channel["token_env"]][name.split("_")[0]] = channel
    return dict(pairs)


def visible_pages() -> dict[str, dict[str, Any]]:
    token = (Path.home() / ".ria_fb_user_token").read_text().strip()
    rows = graph("me/accounts", limit="100", access_token=token,
                 fields="id,name,username,access_token,instagram_business_account{id,username}")
    return {page["id"]: page for page in rows["data"]}


def list_pages() -> None:
    connected = {pair["facebook"]["account_id"] for pair in configured().values()}
    for page_id, page in visible_pages().items():
        if "riabiz" in f"{page['name']} {page.get('username', '')}".lower():
            instagram = page.get("instagram_business_account") or {}
            print("in ip.json" if page_id in connected else "NEW       ", page_id, page["name"],
                  "| Instagram", instagram.get("id"), instagram.get("username"))


def token_works(token: str, page_id: str) -> bool:
    """A Page token looks different on every read, so ask Facebook instead of comparing."""
    if not token:
        return False
    try:
        return bool(graph("me", fields="id", access_token=token)["id"] == page_id)
    except SystemExit:
        return False


def latest_main() -> str:
    """Only merged work goes live, and it must have the accounts this checkout lists."""
    subprocess.run(["git", "fetch", "-q", "origin", "main"], cwd=ROOT, check=True)
    same = subprocess.run(
        ["git", "diff", "--quiet", "origin/main", "--", "data/ips/ria/ip.json"], cwd=ROOT)
    if same.returncode:
        raise SystemExit("ip.json here differs from origin/main: merge or pull first")
    return subprocess.run(["git", "rev-parse", "origin/main"], cwd=ROOT, check=True,
                          capture_output=True, text=True).stdout.strip()


def connect(commit: str) -> None:
    pairs, pages, render = configured(), visible_pages(), Render()
    wanted: dict[str, str] = {}
    for token_env, pair in pairs.items():
        page_id, instagram_id = (pair[k]["account_id"] for k in ("facebook", "instagram"))
        page = pages.get(page_id) or {}
        if (page.get("instagram_business_account") or {}).get("id") != instagram_id:
            raise SystemExit(f"{token_env}: Page {page_id} is not linked to Instagram {instagram_id}")
        wanted |= {token_env: page["access_token"], pair["facebook"]["user_id_env"]: page_id,
                   pair["instagram"]["user_id_env"]: instagram_id}

    current = render.env()
    changed = [
        name for name, value in wanted.items()
        if (not token_works(current.get(name, ""), pairs[name]["facebook"]["account_id"])
            if name in pairs else current.get(name) != value)]
    for name in changed:
        render.save(name, wanted[name])
    print("settings saved:", ", ".join(changed) or "none needed", flush=True)

    since = datetime.now(UTC)
    render.deploy(commit)
    accounts = {c["account_id"] for pair in pairs.values() for c in pair.values()}
    render.wait_for_accounts(accounts, since)
    print(f"live, {len(accounts)} accounts loaded", flush=True)

    app_token = f"{META_APP}|{current['FB_APP_SECRET']}"
    graph(f"{META_APP}/subscriptions", "POST", object="instagram", fields=INSTAGRAM_FIELDS,
          callback_url=f"{SITE}/webhook/instagram-page",
          verify_token=current["META_VERIFY_TOKEN"], access_token=app_token)
    failed = False
    for pair in pairs.values():
        page = pages[pair["facebook"]["account_id"]]
        token = page["access_token"]
        graph("me/subscribed_apps", "POST", subscribed_fields=PAGE_FIELDS, access_token=token)
        apps = graph("me/subscribed_apps", access_token=token)["data"]
        fields: list[str] = next(
            (a["subscribed_fields"] for a in apps if a["id"] == META_APP), [])
        ok = set(PAGE_FIELDS.split(",")) <= set(fields)
        print("connected" if ok else "NOT CONNECTED", page["name"], flush=True)
        failed = failed or not ok
    for row in graph(f"{META_APP}/subscriptions", access_token=app_token)["data"]:
        print("webhook", row["object"], "active" if row["active"] else "INACTIVE", row["callback_url"])
        failed = failed or not row["active"]
    if failed:
        raise SystemExit("something is not connected, see above")


if __name__ == "__main__":
    if sys.argv[1:] == ["--list"]:
        list_pages()
    elif sys.argv[1:] == ["--connect"]:
        connect(latest_main())
    else:
        raise SystemExit("usage: connect_riabiz_accounts.py --list | --connect")
