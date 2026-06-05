#!/usr/bin/env python3
"""Cold Pitch email sender — Resend + Cloudflare KV + local SQLite.

Run as a tick (every 15 min via systemd timer):
    cp-sender tick

Manual operations:
    cp-sender list                 # show pending sends and recent history
    cp-sender test you@example.com # send the welcome email to one address now
    cp-sender dry-run              # show what would be sent without sending

State lives in $XDG_DATA_HOME/coldpitch-sender/state.db (per-subscriber send log).
Subscribers come from the Cloudflare KV namespace bound to the Pages project.

Design choices:
- Subscriber list is the *source of truth* in CF KV. The local SQLite caches
  send state only. If a subscriber's KV record disappears (they unsubscribed),
  we stop sending automatically.
- One email per subscriber per tick max; the sequence can take 5 ticks to fully
  catch up on a brand-new subscriber. With a 15-min tick that's <2h to caught-up
  on email 1; the subsequent offsets honor `send_day_offset` from _index.json.
- Resend's API is idempotent-friendly: we record (subscriber, order) -> message_id
  so a retry after a partial failure doesn't double-send.
- Honors List-Unsubscribe headers and a one-click unsubscribe URL.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import textwrap
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, Iterable

import httpx
import markdown as md
import yaml
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table


# ──────────────────────────── Config ────────────────────────────

ROOT = Path(__file__).resolve().parent
# emails/ can be either a sibling (installed layout: ~/coldpitch-sender/emails/)
# or in the parent (development layout: marketing/sender/sender.py + marketing/emails/).
_CANDIDATES = [ROOT / "emails", ROOT.parent / "emails"]
SEQUENCE_DIR = next((p for p in _CANDIDATES if (p / "_index.json").exists()), _CANDIDATES[0])
CONFIG_FILE = SEQUENCE_DIR / "_index.json"
ENV_FILE = ROOT / ".env"

DEFAULT_STATE_DIR = Path.home() / ".local/share/coldpitch-sender"
STATE_DIR = Path(os.getenv("CP_STATE_DIR") or DEFAULT_STATE_DIR)
STATE_DB = STATE_DIR / "state.db"

# Per-tick caps to keep us under Resend free-tier daily limits (100/day) by
# default. Override via env if needed.
MAX_SENDS_PER_TICK = int(os.getenv("CP_MAX_SENDS_PER_TICK", "30"))
MIN_INTERVAL_SECONDS_BETWEEN_SENDS = float(os.getenv("CP_MIN_INTERVAL_S", "0.4"))

console = Console()


# ──────────────────────────── Models ────────────────────────────

@dataclass
class EmailTpl:
    order: int
    file: str
    send_day_offset: int
    slug: str
    subject: str
    preview: str
    body_md: str


@dataclass
class Subscriber:
    email: str
    name: str
    first_seen: datetime
    last_seen: datetime
    raw: dict


# ──────────────────────────── Config loading ────────────────────────────

def load_config() -> dict:
    load_dotenv(ENV_FILE)
    if not CONFIG_FILE.exists():
        die(f"Sequence config missing at {CONFIG_FILE}")
    cfg = json.loads(CONFIG_FILE.read_text())
    cfg["_resend_api_key"] = os.getenv("RESEND_API_KEY", "").strip()
    cfg["_cf_kv_token"] = os.getenv("CF_KV_TOKEN", "").strip()
    cfg["_cf_account_id"] = os.getenv("CF_ACCOUNT_ID", "").strip()
    cfg["_cf_kv_namespace_id"] = os.getenv("CF_KV_NAMESPACE_ID", "").strip()
    cfg["_send_enabled"] = os.getenv("CP_SEND_ENABLED", "true").lower() == "true"
    return cfg


def load_emails(cfg: dict) -> list[EmailTpl]:
    out: list[EmailTpl] = []
    for entry in cfg["emails"]:
        p = SEQUENCE_DIR / entry["file"]
        text = p.read_text()
        fm, body = parse_frontmatter(text)
        out.append(EmailTpl(
            order=entry["order"],
            file=entry["file"],
            send_day_offset=entry["send_day_offset"],
            slug=fm.get("slug", entry["file"].replace(".md", "")),
            subject=fm.get("subject", "(no subject)"),
            preview=fm.get("preview", ""),
            body_md=body.strip(),
        ))
    out.sort(key=lambda e: e.order)
    return out


def parse_frontmatter(text: str) -> tuple[dict, str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    return yaml.safe_load(text[4:end]) or {}, text[end + 5:]


# ──────────────────────────── State (SQLite) ────────────────────────────

def db() -> sqlite3.Connection:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(STATE_DB)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS subscribers (
      email TEXT PRIMARY KEY,
      name TEXT,
      first_seen TEXT,
      last_seen TEXT,
      added_to_local_at TEXT NOT NULL,
      unsubscribed_at TEXT,
      raw_json TEXT
    );
    CREATE TABLE IF NOT EXISTS sends (
      email TEXT NOT NULL,
      sequence TEXT NOT NULL,
      email_order INTEGER NOT NULL,
      attempted_at TEXT NOT NULL,
      sent_at TEXT,
      message_id TEXT,
      status TEXT NOT NULL,
      error TEXT,
      PRIMARY KEY (email, sequence, email_order)
    );
    CREATE INDEX IF NOT EXISTS idx_sends_status ON sends(status);
    """)
    return conn


# ──────────────────────────── Cloudflare KV ────────────────────────────

class CloudflareKV:
    """Reads from a Workers-KV namespace.

    Auth strategy:
      1. If `token` is provided, use the CF REST API directly (preferred for
         production — fast, no extra processes).
      2. Otherwise, shell out to `wrangler kv` which uses the user's existing
         OAuth token in ~/.config/.wrangler/. Slower but zero-config.
    """

    def __init__(self, account_id: str, namespace_id: str, token: str | None):
        self.account_id = account_id
        self.namespace_id = namespace_id
        self.token = token or None
        if self.token:
            self.base = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/storage/kv/namespaces/{namespace_id}"
            self.headers = {"Authorization": f"Bearer {self.token}"}

    def list_keys(self, prefix: str = "email:") -> list[str]:
        if self.token:
            return self._list_via_api(prefix)
        return self._list_via_wrangler(prefix)

    def _list_via_api(self, prefix: str) -> list[str]:
        cursor: str | None = None
        keys: list[str] = []
        with httpx.Client(timeout=30) as c:
            while True:
                params: dict[str, Any] = {"prefix": prefix, "limit": 1000}
                if cursor:
                    params["cursor"] = cursor
                r = c.get(f"{self.base}/keys", headers=self.headers, params=params)
                r.raise_for_status()
                data = r.json()
                for entry in data.get("result", []):
                    keys.append(entry["name"])
                info = data.get("result_info") or {}
                cursor = info.get("cursor")
                if not cursor:
                    break
        return keys

    def _wrangler_env(self):
        # wrangler trips on legacy CF_* env vars Python loaded from .env;
        # strip them so wrangler uses its own OAuth cache exclusively.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("CF_") and not k.startswith("CLOUDFLARE_")}
        return env

    def _list_via_wrangler(self, prefix: str) -> list[str]:
        import json as _json
        import subprocess
        out = subprocess.check_output(
            ["npx", "--yes", "wrangler@latest", "kv", "key", "list",
             f"--namespace-id={self.namespace_id}", "--remote",
             f"--prefix={prefix}"],
            text=True, timeout=180, env=self._wrangler_env(),
            stderr=subprocess.DEVNULL,
        )
        # wrangler emits ANSI status lines on stderr (suppressed by check_output not
        # capturing stderr) and a JSON array on stdout
        try:
            data = _json.loads(out)
            return [e["name"] for e in data]
        except _json.JSONDecodeError:
            # Some wrangler versions interleave; try to find the JSON array
            import re as _re
            m = _re.search(r'\[\s*\{.*?\}\s*\]', out, _re.DOTALL)
            if not m:
                return []
            return [e["name"] for e in _json.loads(m.group(0))]

    def get(self, key: str) -> dict | None:
        if self.token:
            return self._get_via_api(key)
        return self._get_via_wrangler(key)

    def _get_via_api(self, key: str) -> dict | None:
        with httpx.Client(timeout=30) as c:
            r = c.get(f"{self.base}/values/{key}", headers=self.headers)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            try:
                return r.json()
            except Exception:
                return {"raw_value": r.text}

    def _get_via_wrangler(self, key: str) -> dict | None:
        import json as _json
        import subprocess
        try:
            out = subprocess.check_output(
                ["npx", "--yes", "wrangler@latest", "kv", "key", "get",
                 key, f"--namespace-id={self.namespace_id}", "--remote"],
                text=True, timeout=60, env=self._wrangler_env(),
                stderr=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError:
            return None
        # wrangler prints the raw value; if it's JSON, parse it
        out = out.strip()
        if not out:
            return None
        try:
            return _json.loads(out)
        except Exception:
            return {"raw_value": out}


# ──────────────────────────── Resend ────────────────────────────

class ResendClient:
    BASE = "https://api.resend.com"

    def __init__(self, api_key: str):
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

    def send(
        self,
        *,
        from_addr: str,
        to: list[str],
        subject: str,
        html: str,
        text: str,
        reply_to: str | None = None,
        headers: dict[str, str] | None = None,
        tags: list[dict[str, str]] | None = None,
    ) -> dict:
        body: dict[str, Any] = {
            "from": from_addr,
            "to": to,
            "subject": subject,
            "html": html,
            "text": text,
        }
        if reply_to:
            body["reply_to"] = reply_to
        if headers:
            body["headers"] = headers
        if tags:
            body["tags"] = tags
        with httpx.Client(timeout=30) as c:
            r = c.post(f"{self.BASE}/emails", json=body, headers=self.headers)
            if r.status_code >= 300:
                raise RuntimeError(f"Resend {r.status_code}: {r.text[:300]}")
            return r.json()


# ──────────────────────────── Rendering ────────────────────────────

LINK_PLACEHOLDER_RE = re.compile(r"\[([A-Z_][A-Z_0-9]*)\]")


def expand_placeholders(text: str, links: dict[str, str]) -> str:
    def repl(m):
        name = m.group(1)
        return links.get(name, m.group(0))
    return LINK_PLACEHOLDER_RE.sub(repl, text)


HTML_WRAPPER = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{subject_html}</title>
<style>
  body {{ font: 16px/1.65 -apple-system, system-ui, "Segoe UI", Roboto, sans-serif;
          color: #14181f; background: #f7f6f1; margin: 0; padding: 0; }}
  .frame {{ max-width: 600px; margin: 0 auto; padding: 32px 24px 48px; }}
  .preheader {{ display: none; max-height: 0; overflow: hidden; mso-hide: all;
                color: #f7f6f1; }}
  p {{ margin: 0 0 1em; }}
  a {{ color: #2c5ad8; }}
  a:hover {{ color: #d97758; }}
  hr {{ border: 0; border-top: 1px solid #e5e1d4; margin: 1.8em 0; }}
  blockquote {{ border-left: 3px solid #d97758; margin: 1em 0; padding: 0.2em 1em;
                background: #fff1eb; color: #5d6470; border-radius: 0 6px 6px 0; }}
  ul, ol {{ padding-left: 1.4em; }}
  li {{ margin: 0.35em 0; }}
  .footer {{ font-size: 13px; color: #5d6470; margin-top: 36px;
             border-top: 1px solid #e5e1d4; padding-top: 16px; }}
  .footer a {{ color: #5d6470; }}
</style>
</head>
<body>
<span class="preheader">{preview_html}</span>
<div class="frame">
{body_html}
<div class="footer">
You're getting this because you opted in at <a href="{site_url}">{site_label}</a>.
Want fewer of these? <a href="{unsub_url}">Unsubscribe in one click</a>.
</div>
</div>
</body>
</html>"""


def render_html(*, subject: str, preview: str, body_md: str, links: dict[str, str],
                site_url: str, unsub_url: str) -> str:
    expanded = expand_placeholders(body_md, links)
    body_html = md.markdown(expanded, extensions=["extra", "sane_lists", "smarty"])
    return HTML_WRAPPER.format(
        subject_html=html_escape(subject),
        preview_html=html_escape(preview),
        body_html=body_html,
        site_url=site_url,
        site_label=site_url.replace("https://", "").rstrip("/"),
        unsub_url=unsub_url,
    )


def render_text(*, preview: str, body_md: str, links: dict[str, str],
                site_url: str, unsub_url: str) -> str:
    """Plaintext fallback. Already markdown so we just expand placeholders +
    flatten some markdown syntax."""
    text = expand_placeholders(body_md, links)
    # Bare-text the bold/italic markers; emails read fine without them in mono.
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"\*(.+?)\*", r"\1", text)
    text = re.sub(r"`(.+?)`", r"\1", text)
    footer = (
        "\n\n----\n"
        f"Sent because you opted in at {site_url}\n"
        f"Unsubscribe (one click): {unsub_url}\n"
    )
    return preview + "\n\n" + text + footer


def html_escape(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


# ──────────────────────────── Core: tick ────────────────────────────

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def sync_subscribers_from_kv(conn: sqlite3.Connection, kv: CloudflareKV) -> dict:
    """Pull subscribers from Cloudflare KV. Newly seen subscribers get inserted
    into the local DB with `added_to_local_at` set to *now* so their drip clock
    starts from today (not from whatever first_seen says — they may have signed
    up before we deployed the sender)."""
    now = utcnow().isoformat()
    keys = kv.list_keys("email:")
    seen: set[str] = set()
    for key in keys:
        rec = kv.get(key)
        if not rec or "email" not in rec:
            continue
        email = rec["email"].lower().strip()
        seen.add(email)
        existing = conn.execute(
            "SELECT email FROM subscribers WHERE email = ?", (email,)
        ).fetchone()
        if existing:
            conn.execute(
                "UPDATE subscribers SET last_seen=?, raw_json=?, unsubscribed_at=NULL WHERE email=?",
                (rec.get("last_seen", now), json.dumps(rec), email),
            )
        else:
            conn.execute(
                "INSERT INTO subscribers (email, name, first_seen, last_seen, added_to_local_at, raw_json) VALUES (?,?,?,?,?,?)",
                (
                    email,
                    rec.get("name", "") or "",
                    rec.get("first_seen", now),
                    rec.get("last_seen", now),
                    now,
                    json.dumps(rec),
                ),
            )
    # Anyone in local DB but not in KV → unsubscribed.
    local = {r["email"] for r in conn.execute("SELECT email FROM subscribers").fetchall()}
    for email in local - seen:
        conn.execute(
            "UPDATE subscribers SET unsubscribed_at = ? WHERE email = ? AND unsubscribed_at IS NULL",
            (now, email),
        )
    conn.commit()
    return {
        "kv_count": len(seen),
        "local_count": len(local),
        "newly_unsubscribed": list(local - seen),
    }


def due_emails(conn: sqlite3.Connection, emails: list[EmailTpl], sequence_name: str) -> Iterable[tuple[str, EmailTpl, str]]:
    """Yield (email_address, EmailTpl, added_to_local_at) for sends that are due now."""
    rows = conn.execute(
        "SELECT email, added_to_local_at FROM subscribers WHERE unsubscribed_at IS NULL"
    ).fetchall()
    now = utcnow()
    for row in rows:
        added = parse_iso(row["added_to_local_at"])
        if not added:
            continue
        already = {
            r["email_order"]
            for r in conn.execute(
                "SELECT email_order FROM sends WHERE email = ? AND sequence = ? AND status = 'sent'",
                (row["email"], sequence_name),
            ).fetchall()
        }
        for tpl in emails:
            if tpl.order in already:
                continue
            due_at = added + timedelta(days=tpl.send_day_offset)
            if now >= due_at:
                yield row["email"], tpl, row["added_to_local_at"]
                # one per subscriber per tick — pace things naturally
                break


def send_one(*, cfg: dict, conn: sqlite3.Connection, resend: ResendClient,
             address: str, tpl: EmailTpl) -> tuple[bool, str]:
    sequence_name = cfg["sequence_name"]
    now = utcnow().isoformat()

    # Record attempt first so we have a row even if Resend errors
    conn.execute(
        "INSERT OR REPLACE INTO sends (email, sequence, email_order, attempted_at, status) VALUES (?, ?, ?, ?, ?)",
        (address, sequence_name, tpl.order, now, "attempting"),
    )
    conn.commit()

    links = dict(cfg["links"])
    unsub_url = cfg["list_unsubscribe_url_template"].format(email=address)
    html_body = render_html(
        subject=tpl.subject, preview=tpl.preview, body_md=tpl.body_md,
        links=links, site_url=cfg["site_url"], unsub_url=unsub_url,
    )
    text_body = render_text(
        preview=tpl.preview, body_md=tpl.body_md,
        links=links, site_url=cfg["site_url"], unsub_url=unsub_url,
    )

    from_addr = f"{cfg['from_name']} <{cfg['from_email']}>"
    headers = {
        "List-Unsubscribe": f"<{unsub_url}>, <mailto:{cfg['list_unsubscribe_mailto']}>",
        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        "X-Sequence": sequence_name,
        "X-Sequence-Order": str(tpl.order),
    }
    tags = [
        {"name": "sequence", "value": sequence_name},
        {"name": "order", "value": str(tpl.order)},
        {"name": "slug", "value": tpl.slug},
    ]
    try:
        resp = resend.send(
            from_addr=from_addr,
            to=[address],
            subject=tpl.subject,
            html=html_body,
            text=text_body,
            reply_to=cfg["reply_to"],
            headers=headers,
            tags=tags,
        )
        msg_id = resp.get("id", "")
        conn.execute(
            "UPDATE sends SET status='sent', sent_at=?, message_id=? WHERE email=? AND sequence=? AND email_order=?",
            (utcnow().isoformat(), msg_id, address, sequence_name, tpl.order),
        )
        conn.commit()
        return True, msg_id
    except Exception as e:
        conn.execute(
            "UPDATE sends SET status='error', error=? WHERE email=? AND sequence=? AND email_order=?",
            (str(e)[:500], address, sequence_name, tpl.order),
        )
        conn.commit()
        return False, str(e)


# ──────────────────────────── CLI ────────────────────────────

def die(msg: str, code: int = 1) -> None:
    console.print(f"[red]ERROR[/]: {msg}")
    sys.exit(code)


def cmd_tick(argv: list[str]) -> int:
    cfg = load_config()
    # Scheduled tick — be tolerant if secrets aren't configured yet so the
    # systemd journal doesn't fill with red errors.
    # KV access is optional in .env (CF_KV_TOKEN); we'll fall back to wrangler
    # OAuth if it's empty. Only Resend is strictly required for sending.
    missing = []
    if not cfg["_resend_api_key"] and cfg["_send_enabled"]:
        missing.append("RESEND_API_KEY")
    if missing:
        console.print(f"[yellow]idle — missing {', '.join(missing)} in .env (timer will retry)[/]")
        return 0
    emails = load_emails(cfg)
    conn = db()
    kv = CloudflareKV(cfg["_cf_account_id"], cfg["_cf_kv_namespace_id"], cfg["_cf_kv_token"])
    resend = ResendClient(cfg["_resend_api_key"])

    console.print(f"[dim]{utcnow().isoformat()} — sync subscribers[/]")
    sync = sync_subscribers_from_kv(conn, kv)
    console.print(f"  KV: {sync['kv_count']}  local: {sync['local_count']}  unsub: {len(sync['newly_unsubscribed'])}")

    if not cfg["_send_enabled"]:
        console.print("[yellow]CP_SEND_ENABLED=false; skipping sends.[/]")
        return 0

    sent = 0
    for address, tpl, added in due_emails(conn, emails, cfg["sequence_name"]):
        if sent >= MAX_SENDS_PER_TICK:
            break
        ok, info = send_one(cfg=cfg, conn=conn, resend=resend, address=address, tpl=tpl)
        marker = "[green]✓[/]" if ok else "[red]✗[/]"
        console.print(f"  {marker} {address}  ←  {tpl.order}. {tpl.slug}  ({info})")
        sent += 1
        time.sleep(MIN_INTERVAL_SECONDS_BETWEEN_SENDS)
    console.print(f"[bold]tick done[/]: sent={sent}")
    return 0


def cmd_list(argv: list[str]) -> int:
    cfg = load_config()
    conn = db()
    t = Table(title="Pending sends (next 50)")
    t.add_column("email"); t.add_column("subs since"); t.add_column("next order"); t.add_column("due at")
    emails = load_emails(cfg)
    seq_name = cfg["sequence_name"]
    rows = []
    now = utcnow()
    for sub in conn.execute("SELECT * FROM subscribers WHERE unsubscribed_at IS NULL").fetchall():
        added = parse_iso(sub["added_to_local_at"]) or now
        already = {r["email_order"] for r in conn.execute(
            "SELECT email_order FROM sends WHERE email=? AND sequence=? AND status='sent'",
            (sub["email"], seq_name)).fetchall()}
        next_tpl = next((e for e in emails if e.order not in already), None)
        if not next_tpl:
            continue
        due = added + timedelta(days=next_tpl.send_day_offset)
        rows.append((sub["email"], sub["added_to_local_at"][:10], next_tpl.order, due.isoformat()[:16]))
    rows.sort(key=lambda r: r[3])
    for row in rows[:50]:
        t.add_row(*[str(x) for x in row])
    console.print(t)

    t2 = Table(title="Recent sends (last 20)")
    t2.add_column("when"); t2.add_column("email"); t2.add_column("order"); t2.add_column("status"); t2.add_column("msg id")
    for r in conn.execute(
        "SELECT * FROM sends ORDER BY attempted_at DESC LIMIT 20"
    ).fetchall():
        t2.add_row(r["attempted_at"][:16], r["email"], str(r["email_order"]), r["status"], (r["message_id"] or "")[:18])
    console.print(t2)
    return 0


def cmd_test(argv: list[str]) -> int:
    if not argv:
        die("usage: cp-sender test you@example.com [order]")
    address = argv[0].strip().lower()
    order = int(argv[1]) if len(argv) > 1 else 1
    cfg = load_config()
    require_secrets(cfg)
    emails = load_emails(cfg)
    tpl = next((e for e in emails if e.order == order), None)
    if not tpl:
        die(f"no email at order={order}")
    conn = db()
    # ensure subscriber row exists so the test send is logged
    now = utcnow().isoformat()
    conn.execute(
        "INSERT OR IGNORE INTO subscribers (email, name, first_seen, last_seen, added_to_local_at) VALUES (?,?,?,?,?)",
        (address, "Test", now, now, now),
    )
    conn.commit()
    resend = ResendClient(cfg["_resend_api_key"])
    ok, info = send_one(cfg=cfg, conn=conn, resend=resend, address=address, tpl=tpl)
    console.print(("[green]sent: " + info if ok else "[red]error: " + info) + "[/]")
    return 0 if ok else 2


def cmd_dry_run(argv: list[str]) -> int:
    cfg = load_config()
    emails = load_emails(cfg)
    console.print(f"[bold]sequence:[/] {cfg['sequence_name']}  ({len(emails)} emails)")
    console.print(f"[bold]from:[/]     {cfg['from_name']} <{cfg['from_email']}>")
    console.print(f"[bold]reply-to:[/] {cfg['reply_to']}")
    console.print()
    t = Table(title="Emails in sequence")
    t.add_column("#"); t.add_column("slug"); t.add_column("offset"); t.add_column("subject")
    for e in emails:
        t.add_row(str(e.order), e.slug, f"day+{e.send_day_offset}", e.subject)
    console.print(t)

    if not cfg["_cf_kv_token"]:
        console.print("\n[yellow]CF_KV_TOKEN missing — skipping subscriber sync.[/]")
        console.print("[dim]Set it in .env to see the actual due-send queue.[/]")
        return 0

    conn = db()
    kv = CloudflareKV(cfg["_cf_account_id"], cfg["_cf_kv_namespace_id"], cfg["_cf_kv_token"])
    try:
        sync = sync_subscribers_from_kv(conn, kv)
    except Exception as e:
        console.print(f"\n[red]KV sync failed:[/] {e}")
        return 2
    console.print(f"\n[bold]KV sync OK:[/] {sync['kv_count']} subscribers")
    console.print("\n[bold]would send (next tick):[/]")
    any_due = False
    for addr, tpl, _ in due_emails(conn, emails, cfg["sequence_name"]):
        console.print(f"  → {addr}  {tpl.order}. {tpl.slug}  subj=“{tpl.subject}”")
        any_due = True
    if not any_due:
        console.print("[dim]  (nothing due right now — everyone is either caught up or hasn't matured to the next offset yet)[/]")
    return 0


def cmd_preview(argv: list[str]) -> int:
    """Render an email to stdout (HTML + text) so you can eyeball the formatting
    without sending or needing any secrets."""
    cfg = load_config()
    emails = load_emails(cfg)
    order = int(argv[0]) if argv else 1
    tpl = next((e for e in emails if e.order == order), None)
    if not tpl:
        die(f"no email at order={order}")
    links = dict(cfg["links"])
    unsub = cfg["list_unsubscribe_url_template"].format(email="preview@example.com")
    html_body = render_html(
        subject=tpl.subject, preview=tpl.preview, body_md=tpl.body_md,
        links=links, site_url=cfg["site_url"], unsub_url=unsub,
    )
    text_body = render_text(
        preview=tpl.preview, body_md=tpl.body_md,
        links=links, site_url=cfg["site_url"], unsub_url=unsub,
    )
    console.print(f"[bold cyan]Subject:[/]  {tpl.subject}")
    console.print(f"[bold cyan]Preview:[/]  {tpl.preview}")
    console.print(f"[bold cyan]To:[/]       (preview)")
    console.print(f"[bold cyan]From:[/]     {cfg['from_name']} <{cfg['from_email']}>")
    console.print(f"\n[bold]TEXT VERSION:[/]\n")
    console.print(text_body)
    console.print(f"\n[bold]HTML LENGTH:[/]  {len(html_body)} chars")
    out_path = Path(f"/tmp/cp-preview-{tpl.slug}.html")
    out_path.write_text(html_body)
    console.print(f"[dim]full HTML written to {out_path}[/]")
    return 0


def require_secrets(cfg: dict, allow_no_resend: bool = False) -> None:
    # CF_KV_TOKEN is now OPTIONAL — the sender falls back to wrangler OAuth
    # when it's empty. We only complain about the things that are truly required.
    missing = []
    if not cfg["_cf_account_id"]:
        missing.append("CF_ACCOUNT_ID")
    if not cfg["_cf_kv_namespace_id"]:
        missing.append("CF_KV_NAMESPACE_ID")
    if not allow_no_resend and not cfg["_resend_api_key"]:
        missing.append("RESEND_API_KEY")
    if missing:
        die("Missing required env vars: " + ", ".join(missing) +
            f"\nSet them in {ENV_FILE} (see .env.example).")


COMMANDS = {
    "tick": cmd_tick,
    "list": cmd_list,
    "test": cmd_test,
    "dry-run": cmd_dry_run,
    "preview": cmd_preview,
}


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(textwrap.dedent("""\
            Cold Pitch email sender.

            commands:
              cp-sender tick                 run one drip cycle (sync KV + send due emails)
              cp-sender list                 show pending sends + recent history
              cp-sender test you@x.com [N]   send email N (default 1) to you@x.com
              cp-sender dry-run              show what would be sent without sending

            env: see .env.example
            state: $XDG_DATA_HOME/coldpitch-sender/state.db
        """))
        return 0
    cmd, *argv = sys.argv[1:]
    fn = COMMANDS.get(cmd)
    if not fn:
        die(f"unknown command: {cmd}")
    return fn(argv)


if __name__ == "__main__":
    sys.exit(main())
