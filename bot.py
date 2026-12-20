#!/usr/bin/env python3
"""Store server bot: builds a software-store Discord server and runs its ticket system.

Usage:
  python bot.py                     run the bot (the very first run also runs setup)
  python bot.py --setup             run setup once the bot is in a server, then keep running
  python bot.py --setup --refresh   same, and delete + re-send every panel message
  python bot.py --preflight         check the token, enable intents, print the invite link, exit
  python bot.py --selftest          offline checks (no token needed)
  python bot.py --verify            read the live server over REST and print a permission table
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import io
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Optional

# Windows consoles crash on emoji without this.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import aiohttp
import discord
from discord import app_commands

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"
DATA_PATH = BASE / "data.json"
ENV_PATH = BASE / ".env"
LOCK_PATH = BASE / "bot.lock"
PID_PATH = BASE / "bot.pid"
API = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://github.com/Rapptz/discord.py, 2) store-setup-bot"

log = logging.getLogger("store-bot")

# Application flags (PATCH /applications/@me may only change the *_LIMITED ones).
FLAG_PRESENCE_LIMITED = 1 << 13
FLAG_MEMBERS = 1 << 14
FLAG_MEMBERS_LIMITED = 1 << 15
FLAG_CONTENT = 1 << 18
FLAG_CONTENT_LIMITED = 1 << 19

P = discord.Permissions
P_VIEW = P(view_channel=True).value
P_SEND = P(send_messages=True).value
P_ADMIN = P(administrator=True).value
P_REACT = P(add_reactions=True).value
P_THREADS = P(create_public_threads=True, create_private_threads=True, send_messages_in_threads=True).value
P_ALL = P.all().value

# --------------------------------------------------------------------------------------
# Server structure (texts live in config.json; the permission model lives here)
# --------------------------------------------------------------------------------------
ROLE_ORDER = ["founder", "staff", "customer", "member"]  # top -> bottom
ROLE_PERMS = {
    "founder": P(administrator=True),
    "staff": P(
        view_channel=True, send_messages=True, read_message_history=True, embed_links=True,
        attach_files=True, add_reactions=True, use_application_commands=True,
        manage_messages=True, manage_threads=True, moderate_members=True, kick_members=True,
        mention_everyone=True,
    ),
    "customer": P.none(),
    "member": P.none(),
}

CATEGORY_ORDER = ["information", "store", "support", "community", "customers", "staff", "tickets"]
# category -> (who sees, who writes)
CATEGORY_SPEC = {
    "information": ("everyone", "staff"),
    "store": ("member", "staff"),
    "support": ("member", "staff"),
    "community": ("member", "member"),
    "customers": ("customer", "staff"),
    "staff": ("staff", "staff"),
    "tickets": ("staff", "staff"),
}
# channel -> (category, who sees, who writes)
CHANNEL_SPEC = {
    "rules": ("information", "everyone", "staff"),
    "welcome": ("information", "everyone", "staff"),
    "announcements": ("information", "member", "staff"),
    "updates": ("information", "member", "staff"),
    "pricing": ("store", "member", "staff"),
    "reviews": ("store", "customer", "customer"),
    "open_a_ticket": ("support", "member", "staff"),
    "faq": ("support", "member", "staff"),
    "general": ("community", "member", "member"),
    "suggestions": ("community", "customer", "customer"),
    "bug_reports": ("community", "customer", "customer"),
    "downloads": ("customers", "customer", "staff"),
    "customer_chat": ("customers", "customer", "customer"),
    "ticket_logs": ("staff", "staff", "staff"),
    "staff_chat": ("staff", "staff", "staff"),
}
# The owner's table, written out independently so tests compare against it, not against CHANNEL_SPEC.
# Columns: @everyone, Member, Member+Customer, Staff.  "VW" sees+writes, "V" sees only, "-" hidden.
EXPECTED = {
    "rules": ("V", "V", "V", "VW"),
    "welcome": ("V", "V", "V", "VW"),
    "announcements": ("-", "V", "V", "VW"),
    "updates": ("-", "V", "V", "VW"),
    "pricing": ("-", "V", "V", "VW"),
    "reviews": ("-", "-", "VW", "VW"),
    "open_a_ticket": ("-", "V", "V", "VW"),
    "faq": ("-", "V", "V", "VW"),
    "general": ("-", "VW", "VW", "VW"),
    "suggestions": ("-", "-", "VW", "VW"),
    "bug_reports": ("-", "-", "VW", "VW"),
    "downloads": ("-", "-", "V", "VW"),
    "customer_chat": ("-", "-", "VW", "VW"),
    "ticket_logs": ("-", "-", "-", "VW"),
    "staff_chat": ("-", "-", "-", "VW"),
    "#tickets": ("-", "-", "-", "VW"),
}
SUBJECTS = [("@everyone", []), ("Member", ["member"]), ("Member+Customer", ["member", "customer"]), ("Staff", ["staff"])]

# panel message -> channel it lives in
MESSAGE_TARGETS = {
    "rules": "rules",
    "welcome_guide": "welcome",
    "launch": "announcements",
    "pricing": "pricing",
    "faq": "faq",
    "ticket_panel": "open_a_ticket",
    "suggestions": "suggestions",
    "bug_reports": "bug_reports",
    "downloads": "downloads",
    "staff_guide": "staff_chat",
}

READ = dict(view_channel=True, read_message_history=True, add_reactions=True)
WRITE = dict(send_messages=True, send_messages_in_threads=True, create_public_threads=True,
             embed_links=True, attach_files=True)
LOCKED = dict(send_messages=False, send_messages_in_threads=False,
              create_public_threads=False, create_private_threads=False)
STAFF_EXTRA = dict(manage_messages=True, manage_threads=True, mention_everyone=True,
                   create_private_threads=True)
BOT_OW = dict(view_channel=True, read_message_history=True, send_messages=True, embed_links=True,
              attach_files=True, add_reactions=True, manage_messages=True, manage_channels=True,
              mention_everyone=True)


def plan_overwrites(view: str, write: str) -> dict[str, discord.PermissionOverwrite]:
    """Overwrites keyed by 'everyone' / 'member' / 'customer' / 'staff' / 'bot'."""
    everyone = dict(LOCKED)
    if view == "everyone":
        everyone.update(READ)
    else:
        everyone["view_channel"] = False
    plan: dict[str, dict] = {"everyone": everyone}
    viewers = {"everyone": ["member", "customer"], "member": ["member", "customer"],
               "customer": ["customer"], "staff": []}[view]
    writers = {"staff": [], "member": ["member", "customer"], "customer": ["customer"]}[write]
    for r in viewers:
        plan[r] = dict(READ)
    for r in writers:
        plan.setdefault(r, dict(READ)).update(WRITE)
    plan["staff"] = {**READ, **WRITE, **STAFF_EXTRA}
    plan["bot"] = dict(BOT_OW)
    return {k: discord.PermissionOverwrite(**v) for k, v in plan.items()}


def ticket_plan() -> dict[str, discord.PermissionOverwrite]:
    return {
        "everyone": discord.PermissionOverwrite(view_channel=False),
        "owner": discord.PermissionOverwrite(**READ, **WRITE),
        "staff": discord.PermissionOverwrite(**READ, **WRITE, **STAFF_EXTRA),
        "bot": discord.PermissionOverwrite(**BOT_OW),
    }


def effective(base: int, role_perms: dict[str, int], role_ids: list[str],
              overwrites: dict[str, tuple[int, int]], everyone_id: str,
              member_id: Optional[str] = None) -> int:
    """Discord's channel permission algorithm for a member holding role_ids."""
    perms = base
    for r in role_ids:
        perms |= role_perms.get(r, 0)
    if perms & P_ADMIN:
        return P_ALL
    allow, deny = overwrites.get(everyone_id, (0, 0))
    perms = (perms & ~deny) | allow
    allow = deny = 0
    for r in role_ids:
        a, d = overwrites.get(r, (0, 0))
        allow |= a
        deny |= d
    perms = (perms & ~deny) | allow
    if member_id and member_id in overwrites:
        a, d = overwrites[member_id]
        perms = (perms & ~d) | a
    return perms


def classify(perms: int) -> str:
    if not perms & P_VIEW:
        return "-"
    return "VW" if perms & P_SEND else "V"


# --- products: the single "pricing" slot becomes one channel per product in config.store.products ---
def products(cfg: dict) -> list[dict]:
    return cfg["store"]["products"]


def channel_spec(cfg: dict) -> dict[str, tuple[str, str, str]]:
    out: dict[str, tuple[str, str, str]] = {}
    for key, spec in CHANNEL_SPEC.items():
        if key == "pricing":
            for p in products(cfg):
                out[f"product_{p['key']}"] = spec
        else:
            out[key] = spec
    return out


def channel_conf(cfg: dict, key: str) -> dict:
    if key.startswith("product_"):
        pkey = key[len("product_"):]
        return next(p for p in products(cfg) if p["key"] == pkey)["channel"]
    return cfg["channels"][key]


def cat_conf(cfg: dict, key: str) -> dict:
    v = cfg["categories"][key]
    return v if isinstance(v, dict) else {"name": v}


def expected_row(key: str) -> tuple:
    return EXPECTED["pricing" if key.startswith("product_") else key]


def message_targets(cfg: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, ch in MESSAGE_TARGETS.items():
        if key == "pricing":
            for p in products(cfg):
                out[f"pricing:{p['key']}"] = f"product_{p['key']}"
        else:
            out[key] = ch
    return out


def core_name(name: str) -> str:
    """'『🎫』open-ticket' -> 'openticket'. Used to adopt channels that already exist."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def find_existing(collection: list, wanted: str, aliases: list[str], taken: set[int]) -> Any:
    for c in collection:
        if c.id not in taken and c.name == wanted:
            return c
    for c in collection:
        if c.id in taken:
            continue
        cn = core_name(c.name)
        for a in aliases:
            ca = core_name(a)
            if ca and (cn == ca or (a.endswith("*") and cn.startswith(ca))):
                return c
    return None


# --------------------------------------------------------------------------------------
# Files: .env, config.json, data.json
# --------------------------------------------------------------------------------------
def read_env() -> dict[str, str]:
    env: dict[str, str] = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    for k in ("DISCORD_TOKEN", "GUILD_ID"):
        if os.environ.get(k) and not env.get(k):
            env[k] = os.environ[k]
    return env


def write_env_value(key: str, value: str) -> None:
    lines = ENV_PATH.read_text(encoding="utf-8-sig").splitlines() if ENV_PATH.exists() else []
    out, found = [], False
    for line in lines:
        if re.match(rf"^\s*{re.escape(key)}\s*=", line):
            out.append(f"{key}={value}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def token_problem(token: str) -> Optional[str]:
    if not token or "PASTE" in token.upper():
        return ("DISCORD_TOKEN boş. .env dosyasını açıp Developer Portal > Bot > Reset Token ile "
                "aldığın token'ı DISCORD_TOKEN= satırına yaz.")
    if token.isdigit():
        return ("DISCORD_TOKEN bir sayı: bu Application ID, token değil. Application ID token yerine "
                "geçmez. Developer Portal > Bot sekmesinde Reset Token ile token al.")
    if re.fullmatch(r"[0-9a-fA-F]{64}", token):
        return ("DISCORD_TOKEN 64 haneli hex: bu Public Key, token değil. Public Key token yerine geçmez. "
                "Developer Portal > Bot sekmesinde Reset Token ile token al.")
    if token.count(".") != 2:
        return "DISCORD_TOKEN bir bot token'ına benzemiyor (üç parçalı, noktalarla ayrılmış olmalı)."
    return None


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def find_todos(obj: Any, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not str(k).startswith("_"):
                found += find_todos(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found += find_todos(v, f"{path}[{i}]")
    elif isinstance(obj, str) and "TODO" in obj:
        found.append(path)
    return found


def default_data() -> dict:
    return {"roles": {}, "categories": {}, "channels": {}, "messages": {}, "launch_announced": False,
            "setup_completed": False, "ticket_counter": 0, "tickets": {}}


def load_data() -> dict:
    d = default_data()
    if DATA_PATH.exists():
        try:
            d.update(json.loads(DATA_PATH.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            backup = DATA_PATH.with_suffix(f".broken-{int(time.time())}.json")
            DATA_PATH.replace(backup)
            log.error("data.json bozuktu, %s olarak yedeklendi; boş kayıtla devam ediliyor.", backup.name)
    return d


def save_data(d: dict) -> None:
    tmp = DATA_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
    for attempt in range(5):  # OneDrive can hold the file for a moment
        try:
            os.replace(tmp, DATA_PATH)
            return
        except PermissionError:
            time.sleep(0.3 * (attempt + 1))
    os.replace(tmp, DATA_PATH)


# --------------------------------------------------------------------------------------
# Text + embed builders (pure: usable offline in --selftest)
# --------------------------------------------------------------------------------------
class _Keep(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def fmt(text: Any, ctx: dict) -> str:
    if not text:
        return ""
    try:
        return str(text).format_map(_Keep(ctx))
    except (ValueError, IndexError, AttributeError):
        return str(text)


def parse_color(value: Any, default: int = 0x5865F2) -> int:
    try:
        return int(str(value).strip().lstrip("#"), 16)
    except ValueError:
        return default


def base_ctx(cfg: dict, guild_id: int = 0, chan_ids: Optional[dict] = None,
             role_ids: Optional[dict] = None, guild_name: str = "") -> dict:
    chan_ids, role_ids = chan_ids or {}, role_ids or {}
    p, s = cfg["product"], cfg["store"]
    ctx = {
        "product": p["name"],
        "tagline": p.get("tagline", ""),
        "website_url": p.get("website_url", ""),
        "purchase_url": p.get("purchase_url", ""),
        "support_hours": s["support_hours"],
        "payment_methods": " • ".join(s["payment_methods"]),
        "package_difference": s["package_difference"],
        "refund_policy": s["refund_policy"],
        "guild": guild_name or p["name"],
    }
    for key in channel_spec(cfg):
        cid = chan_ids.get(key)
        ctx[f"ch_{key}"] = f"<#{cid}>" if cid else "#" + norm_channel_name(channel_conf(cfg, key)["name"])
        ctx[f"url_{key}"] = f"https://discord.com/channels/{guild_id}/{cid}" if cid and guild_id else ""
    ctx["ch_pricing"] = " · ".join(ctx[f"ch_product_{p['key']}"] for p in products(cfg))
    for key in ROLE_ORDER:
        rid = role_ids.get(key)
        ctx[f"role_{key}"] = f"<@&{rid}>" if rid else "@" + cfg["roles"][key]["name"]
    return ctx


def make_embed(cfg: dict, spec: dict, ctx: dict, *, description: Optional[str] = None) -> discord.Embed:
    e = discord.Embed(color=parse_color(cfg["product"].get("color")))
    title = fmt(spec.get("title"), ctx).strip()
    if title:
        e.title = title
    desc = description if description is not None else fmt(spec.get("description"), ctx).strip()
    if desc:
        e.description = desc
    for f in spec.get("fields", []):
        name, value = fmt(f.get("name"), ctx).strip(), fmt(f.get("value"), ctx).strip()
        if name and value:
            e.add_field(name=name, value=value, inline=bool(f.get("inline", False)))
    footer = fmt(spec.get("footer", "{product}"), ctx).strip()
    if footer:
        e.set_footer(text=footer)
    logo = cfg["product"].get("logo_url")
    if logo:
        e.set_thumbnail(url=logo)
    return e


def build_pricing(cfg: dict, ctx: dict, prod: dict) -> dict:
    spec, store = cfg["messages"]["pricing"], cfg["store"]
    color = parse_color(cfg["product"].get("color"))
    ctx = {**ctx, "product_name": prod["name"], "product_description": prod.get("description", "")}
    embeds = [make_embed(cfg, {**spec, "footer": ""}, ctx)]
    for pkg in prod["packages"]:
        pctx = {**ctx, **{k: str(v) for k, v in pkg.items()}}
        desc = fmt(spec.get("package_description"), pctx).strip()
        embeds.append(discord.Embed(color=color, title=fmt(spec["package_title"], pctx).strip(),
                                    description=desc or None))
    info = discord.Embed(color=color)
    info.add_field(name=fmt(spec["payment_title"], ctx),
                   value="\n".join(f"• {fmt(x, ctx)}" for x in store["payment_methods"]), inline=False)
    info.add_field(name=fmt(spec["how_to_buy_title"], ctx),
                   value="\n".join(f"**{i}.** {fmt(x, ctx)}" for i, x in enumerate(store["how_to_buy"], 1)),
                   inline=False)
    info.add_field(name=fmt(spec["support_hours_title"], ctx), value=fmt(store["support_hours"], ctx),
                   inline=False)
    embeds.append(info)
    refund = discord.Embed(color=color, title=fmt(spec["refund_title"], ctx),
                           description=fmt(store["refund_policy"], ctx).strip())
    refund.set_footer(text=fmt(spec.get("footer", "{product}"), ctx))
    embeds.append(refund)

    view = discord.ui.View(timeout=None)
    if ctx.get("purchase_url"):
        view.add_item(discord.ui.Button(label=fmt(spec["purchase_button"], ctx), url=ctx["purchase_url"], emoji="🛒"))
    if ctx.get("website_url"):
        view.add_item(discord.ui.Button(label=fmt(spec["website_button"], ctx), url=ctx["website_url"], emoji="🌐"))
    if ctx.get("url_open_a_ticket"):
        view.add_item(discord.ui.Button(label=fmt(spec["ticket_button"], ctx), url=ctx["url_open_a_ticket"], emoji="🎫"))
    return {"embeds": embeds, "view": view if view.children else None}


def build_message(cfg: dict, key: str, ctx: dict) -> list[dict]:
    """Payloads for a panel message: list of {content?, embeds, view?}."""
    m = cfg["messages"]
    if key == "rules":
        spec = m["rules"]
        rules = "\n".join(f"**{i}.** {fmt(r, ctx)}" for i, r in enumerate(spec["rules"], 1))
        parts = [fmt(spec.get("intro"), ctx).strip(), rules, fmt(spec.get("warning"), ctx).strip()]
        desc = "\n\n".join(x for x in parts if x)
        return [{"embeds": [make_embed(cfg, spec, ctx, description=desc)], "view": RulesView(cfg)}]
    if key.startswith("pricing:"):
        pkey = key.split(":", 1)[1]
        return [build_pricing(cfg, ctx, next(p for p in products(cfg) if p["key"] == pkey))]
    if key == "ticket_panel":
        spec = m["ticket_panel"]
        e = make_embed(cfg, spec, ctx)
        for c in cfg["tickets"]["categories"]:
            e.add_field(name=f"{c.get('emoji', '')} {c['label']}".strip(),
                        value=fmt(c.get("description"), ctx) or "​", inline=False)
        warn = fmt(spec.get("warning"), ctx).strip()
        if warn:
            e.add_field(name=fmt(spec.get("warning_title", "⚠️"), ctx), value=warn, inline=False)
        return [{"embeds": [e], "view": TicketPanelView(cfg)}]
    spec = m[key]
    return [{"embeds": [make_embed(cfg, spec, ctx)], "content": fmt(spec.get("content"), ctx).strip() or None}]


def ticket_opened_embed(cfg: dict, ctx: dict, cat: dict, number: int, user_mention: str,
                        subject: str, details: str, extras: Optional[list] = None) -> discord.Embed:
    spec = cfg["messages"]["ticket_opened"]
    tctx = {**ctx, "emoji": cat.get("emoji", ""), "number": f"{number:04d}", "category": cat["label"],
            "user": user_mention}
    e = make_embed(cfg, spec, tctx)
    e.add_field(name=fmt(spec["subject_name"], tctx), value=subject or "​", inline=False)
    for label, value in extras or []:
        e.add_field(name=f"🪪 {label}", value=value[:1024] or "​", inline=False)
    e.add_field(name=fmt(spec["details_name"], tctx), value=details or "​", inline=False)
    e.timestamp = dt.datetime.now(dt.timezone.utc)
    return e


def ticket_closed_embed(cfg: dict, ctx: dict, ticket: dict, closed_by: str, message_count: int,
                        reason: str = "") -> discord.Embed:
    spec = cfg["messages"]["ticket_closed"]
    tctx = {**ctx, "number": f"{ticket['number']:04d}"}
    e = discord.Embed(color=parse_color(cfg["product"].get("color")), title=fmt(spec["title"], tctx),
                      timestamp=dt.datetime.now(dt.timezone.utc))
    opened = int(dt.datetime.fromisoformat(ticket["created_at"]).timestamp())
    claimed = f"<@{ticket['claimed_by']}>" if ticket.get("claimed_by") else fmt(spec["unclaimed"], tctx)
    e.add_field(name=spec["owner"], value=f"<@{ticket['owner_id']}> (`{ticket['owner_id']}`)", inline=True)
    e.add_field(name=spec["category"], value=ticket.get("category_label", ticket.get("category", "?")), inline=True)
    e.add_field(name=spec["messages"], value=str(message_count), inline=True)
    e.add_field(name=spec["subject"], value=(ticket.get("subject") or "​")[:1024], inline=False)
    e.add_field(name=spec["opened"], value=f"<t:{opened}:f>", inline=True)
    e.add_field(name=spec["closed_by"], value=closed_by, inline=True)
    e.add_field(name=spec["claimed_by"], value=claimed, inline=True)
    if reason:
        e.add_field(name=spec["reason"], value=reason[:1024], inline=False)
    e.set_footer(text=fmt("{product}", tctx))
    return e


def slug(name: str) -> str:
    import unicodedata
    name = name.replace("ı", "i").replace("İ", "I")
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s or "user")[:20]


def norm_channel_name(name: str) -> str:
    return re.sub(r"\s+", "-", name.strip().lower())


def invite_url(app_id: Any) -> str:
    return (f"https://discord.com/oauth2/authorize?client_id={app_id}"
            "&permissions=8&scope=bot%20applications.commands")


# --------------------------------------------------------------------------------------
# Telegram notifications (optional: TELEGRAM_BOT_TOKEN in .env)
# --------------------------------------------------------------------------------------
async def telegram_call(token: str, method: str, payload: Optional[dict] = None) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
        async with s.post(url, json=payload or {}) as r:
            return await r.json(content_type=None)


async def telegram_chat_id(token: str, env: dict) -> Optional[str]:
    """TELEGRAM_CHAT_ID from .env, or detected from the last /start message sent to the Telegram bot."""
    if env.get("TELEGRAM_CHAT_ID"):
        return env["TELEGRAM_CHAT_ID"]
    data = await telegram_call(token, "getUpdates")
    for upd in reversed(data.get("result", [])):
        msg = upd.get("message") or upd.get("channel_post") or {}
        cid = (msg.get("chat") or {}).get("id")
        if cid:
            env["TELEGRAM_CHAT_ID"] = str(cid)
            write_env_value("TELEGRAM_CHAT_ID", str(cid))
            log.info("Telegram sohbeti bulundu ve .env'ye yazıldı (TELEGRAM_CHAT_ID=%s).", cid)
            return str(cid)
    return None


async def telegram_send_document(token: str, chat_id: str, data: bytes, filename: str, caption: str) -> dict:
    form = aiohttp.FormData()
    form.add_field("chat_id", chat_id)
    form.add_field("caption", caption[:1024])
    form.add_field("parse_mode", "HTML")
    form.add_field("document", data, filename=filename, content_type="text/plain")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
        async with s.post(f"https://api.telegram.org/bot{token}/sendDocument", data=form) as r:
            return await r.json(content_type=None)


async def notify_telegram(env: dict, text: str, document: Optional[tuple[bytes, str]] = None) -> bool:
    """Send text to the Telegram chat; with document=(bytes, filename) the text becomes the file's caption."""
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        return False
    try:
        cid = await telegram_chat_id(token, env)
        if not cid:
            log.warning("Telegram: sohbet bulunamadı. Telegram'da kendi botuna /start yaz.")
            return False
        if document is not None and len(text) <= 1024:
            data = await telegram_send_document(token, cid, document[0], document[1], text)
        else:
            data = await telegram_call(token, "sendMessage", {"chat_id": cid, "text": text[:4096], "parse_mode": "HTML",
                                                             "disable_web_page_preview": True})
            if data.get("ok") and document is not None:
                data = await telegram_send_document(token, cid, document[0], document[1], "")
        if not data.get("ok"):
            log.warning("Telegram mesajı gönderilemedi: %s", data.get("description"))
            return False
        return True
    except Exception as exc:  # never log the URL: it contains the token
        log.warning("Telegram'a ulaşılamadı (%s).", type(exc).__name__)
        return False


def telegram_ticket_text(cfg: dict, ticket: dict, user: Any, details: str, link: str) -> str:
    import html as _html
    tmpl = cfg.get("telegram", {}).get("ticket_opened") or "🎫 New ticket #{number}: {subject}\n{link}"
    esc = _html.escape
    extra = "".join(f"🪪 <b>{esc(label)}:</b> {esc(value)}\n" for label, value in ticket.get("extra", []))
    return fmt(tmpl, {"number": f"{ticket['number']:04d}", "category": esc(ticket["category_label"]),
                      "user": esc(str(user)), "user_id": user.id, "subject": esc(ticket["subject"]),
                      "extra": extra, "details": esc(details[:1500]), "link": esc(link),
                      "product": esc(cfg["product"]["name"])})


def telegram_closed_text(cfg: dict, ticket: dict, owner: str, closed_by: Any, claimed_by: str, reason: str,
                         message_count: int) -> str:
    import html as _html
    esc = _html.escape
    tmpl = cfg.get("telegram", {}).get("ticket_closed") or "🔒 Ticket #{number} closed by {closed_by}"
    opened = dt.datetime.fromisoformat(ticket["created_at"])
    mins = int((dt.datetime.now(dt.timezone.utc) - opened).total_seconds() // 60)
    duration = f"{mins // 1440}g {mins % 1440 // 60}s {mins % 60}dk" if mins >= 1440 else \
        f"{mins // 60}s {mins % 60}dk" if mins >= 60 else f"{mins}dk"
    none = cfg.get("telegram", {}).get("none", "-")
    return fmt(tmpl, {"number": f"{ticket['number']:04d}", "category": esc(ticket.get("category_label", "?")),
                      "user": esc(owner), "user_id": ticket["owner_id"], "subject": esc(ticket.get("subject", "")),
                      "closed_by": esc(str(closed_by)), "claimed_by": esc(claimed_by or none),
                      "reason": esc(reason or none), "messages": message_count, "duration": duration,
                      "product": esc(cfg["product"]["name"])})


# --------------------------------------------------------------------------------------
# Errors + UI
# --------------------------------------------------------------------------------------
class SetupBlocked(Exception):
    pass


class NotSetUp(Exception):
    pass


async def report_error(interaction: discord.Interaction, error: Exception) -> None:
    client = interaction.client
    strings = client.cfg["strings"] if isinstance(client, StoreBot) else {}
    original = getattr(error, "original", error)
    if isinstance(original, (aiohttp.ClientConnectionError, asyncio.TimeoutError)):
        log.warning("Ağ hatası: Discord'a ulaşılamadı (%s). İnternet bağlantısını kontrol et.", type(original).__name__)
        return  # the reply would fail the same way
    if isinstance(original, discord.Forbidden) or isinstance(error, app_commands.BotMissingPermissions):
        msg = strings.get("error_forbidden", "Missing permissions: move the bot's role to the top.")
        log.warning("Yetki hatası: %s", original)
    elif isinstance(original, NotSetUp):
        msg = strings.get("not_set_up", "The server is not set up yet. Run /setup.")
    elif isinstance(error, app_commands.CheckFailure):
        msg = strings.get("staff_only", "Staff only.")
    else:
        log.error("Etkileşim hatası", exc_info=original)
        msg = fmt(strings.get("error_generic", "Error: {error}"),
                  {"error": str(original)[:300] or type(original).__name__})
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception as exc:  # e.g. network down: nothing more we can tell the user
        log.warning("Hata mesajı kullanıcıya iletilemedi (%s).", type(exc).__name__)


class PersistentView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=None)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: Any) -> None:
        await report_error(interaction, error)


BUTTON_STYLES = {"primary": discord.ButtonStyle.primary, "secondary": discord.ButtonStyle.secondary,
                 "success": discord.ButtonStyle.success, "danger": discord.ButtonStyle.danger}


class RulesView(PersistentView):
    def __init__(self, cfg: dict) -> None:
        super().__init__()
        btn = discord.ui.Button(label=cfg["messages"]["rules"]["button_label"],
                                style=discord.ButtonStyle.success, custom_id="store:verify")
        btn.callback = self._accept
        self.add_item(btn)

    async def _accept(self, interaction: discord.Interaction) -> None:
        await interaction.client.handle_verify(interaction)


class TicketPanelView(PersistentView):
    def __init__(self, cfg: dict) -> None:
        super().__init__()
        for cat in cfg["tickets"]["categories"]:
            btn = discord.ui.Button(label=cat["label"], emoji=cat.get("emoji") or None,
                                    style=BUTTON_STYLES.get(cat.get("style", "primary"), discord.ButtonStyle.primary),
                                    custom_id=f"store:ticket:open:{cat['key']}")

            async def callback(interaction: discord.Interaction, key: str = cat["key"]) -> None:
                await interaction.client.handle_ticket_button(interaction, key)

            btn.callback = callback
            self.add_item(btn)


class TicketControlsView(PersistentView):
    def __init__(self, cfg: dict) -> None:
        super().__init__()
        s = cfg["strings"]
        claim = discord.ui.Button(label=s["ticket_claim_button"], emoji="🙋", style=discord.ButtonStyle.primary,
                                  custom_id="store:ticket:claim")
        close = discord.ui.Button(label=s["ticket_close_button"], emoji="🔒", style=discord.ButtonStyle.danger,
                                  custom_id="store:ticket:close")
        claim.callback = self._claim
        close.callback = self._close
        self.add_item(claim)
        self.add_item(close)

    async def _claim(self, interaction: discord.Interaction) -> None:
        await interaction.client.handle_claim(interaction)

    async def _close(self, interaction: discord.Interaction) -> None:
        await interaction.client.handle_close_button(interaction)


class ConfirmCloseView(PersistentView):
    """Persistent (fixed custom_ids, registered in setup_hook): works after restarts and without a time limit."""

    def __init__(self, cfg: dict) -> None:
        super().__init__()
        s = cfg["strings"]
        yes = discord.ui.Button(label=s["ticket_close_yes"], style=discord.ButtonStyle.danger,
                                custom_id="store:ticket:close:yes")
        no = discord.ui.Button(label=s["ticket_close_cancel"], style=discord.ButtonStyle.secondary,
                               custom_id="store:ticket:close:no")
        yes.callback = self._yes
        no.callback = self._no
        self.add_item(yes)
        self.add_item(no)

    async def _yes(self, interaction: discord.Interaction) -> None:
        bot: StoreBot = interaction.client
        ticket = bot.ticket_of_channel(interaction.channel)
        if ticket is None:
            await interaction.response.edit_message(content=bot.s("ticket_not_a_ticket"), view=None)
            return
        if interaction.user.id != ticket["owner_id"] and not bot.is_staff(interaction.user):
            await interaction.response.edit_message(content=bot.s("owner_or_staff_only"), view=None)
            return
        await interaction.response.edit_message(content="🔒", view=None)
        await bot.close_ticket(interaction.channel, interaction.user)

    async def _no(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(content=interaction.client.s("ticket_close_cancelled"), view=None)


class TicketModal(discord.ui.Modal):
    def __init__(self, cfg: dict, cat: dict) -> None:
        t = cfg["tickets"]
        super().__init__(title=fmt(t["modal_title"], {"label": cat["label"]})[:45])
        self.cat = cat
        self.subject = discord.ui.TextInput(label=t["subject_label"], placeholder=t.get("subject_placeholder") or None,
                                            max_length=100, required=True)
        self.details = discord.ui.TextInput(label=t["details_label"], placeholder=t.get("details_placeholder") or None,
                                            style=discord.TextStyle.paragraph, max_length=1000, required=True)
        self.add_item(self.subject)
        # optional per-category fields, e.g. full name for bank transfers (a modal holds at most 5 inputs)
        self.extras: list[tuple[dict, discord.ui.TextInput]] = []
        for f in cat.get("extra_fields", [])[:3]:
            ti = discord.ui.TextInput(label=f["label"], placeholder=f.get("placeholder") or None,
                                      required=bool(f.get("required", False)), max_length=int(f.get("max_length", 100)))
            self.extras.append((f, ti))
            self.add_item(ti)
        self.add_item(self.details)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        extras = [(f["label"], ti.value.strip()) for f, ti in self.extras if ti.value.strip()]
        await interaction.client.create_ticket(interaction, self.cat, self.subject.value, self.details.value, extras)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


class AnnounceModal(discord.ui.Modal):
    def __init__(self, cfg: dict, channel_key: str, ping: str) -> None:
        a = cfg["announce"]
        super().__init__(title=a["modal_title"][:45])
        self.channel_key, self.ping = channel_key, ping
        self.ann_title = discord.ui.TextInput(label=a["title_label"], max_length=256, required=True)
        self.ann_body = discord.ui.TextInput(label=a["body_label"], style=discord.TextStyle.paragraph,
                                             max_length=4000, required=True)
        self.ann_image = discord.ui.TextInput(label=a["image_label"], placeholder="https://...",
                                              max_length=500, required=False)
        for item in (self.ann_title, self.ann_body, self.ann_image):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.client.post_announcement(interaction, self.channel_key, self.ping, self.ann_title.value,
                                                   self.ann_body.value, self.ann_image.value.strip())

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await report_error(interaction, error)


# --------------------------------------------------------------------------------------
# The bot
# --------------------------------------------------------------------------------------
class StoreBot(discord.Client):
    def __init__(self, *, run_setup: bool = False, refresh: bool = False, app_id: Optional[int] = None) -> None:
        intents = discord.Intents.default()
        intents.members = True
        intents.message_content = True
        # Long DNS cache: a short DNS outage (e.g. a DNS-over-HTTPS client hiccup) must not break replies.
        connector = aiohttp.TCPConnector(ttl_dns_cache=3600, use_dns_cache=True, limit=0)
        super().__init__(intents=intents, connector=connector,
                         allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True))
        self.tree = app_commands.CommandTree(self)
        self.cfg = load_config()
        self.data = load_data()
        self.env = read_env()
        gid = self.env.get("GUILD_ID", "")
        self.guild_id: Optional[int] = int(gid) if gid.isdigit() else None
        self.app_id = app_id
        self.run_setup_on_start = run_setup or not self.data.get("setup_completed")
        self.refresh_on_start = refresh
        self.ticket_lock = asyncio.Lock()
        self.setup_lock = asyncio.Lock()
        self.closing: set[int] = set()
        self._bg_tasks: set[asyncio.Task] = set()
        self._last_ticket_at: dict[int, float] = {}
        self._adopted = False
        register_commands(self)

    # ---- helpers ----
    @property
    def home(self) -> Optional[discord.Guild]:
        return self.get_guild(self.guild_id) if self.guild_id else None

    def s(self, key: str, **kw: Any) -> str:
        return fmt(self.cfg["strings"].get(key, key), kw)

    def role(self, key: str) -> Optional[discord.Role]:
        rid, g = self.data["roles"].get(key), self.home
        return g.get_role(rid) if g and rid else None

    def channel(self, key: str) -> Optional[discord.TextChannel]:
        cid, g = self.data["channels"].get(key), self.home
        ch = g.get_channel(cid) if g and cid else None
        return ch if isinstance(ch, discord.TextChannel) else None

    def category(self, key: str) -> Optional[discord.CategoryChannel]:
        cid, g = self.data["categories"].get(key), self.home
        ch = g.get_channel(cid) if g and cid else None
        return ch if isinstance(ch, discord.CategoryChannel) else None

    def ctx(self, guild: discord.Guild) -> dict:
        return base_ctx(self.cfg, guild.id, self.data["channels"], self.data["roles"], guild.name)

    def is_staff(self, member: Any) -> bool:
        if not isinstance(member, discord.Member):
            return False
        if member.id == member.guild.owner_id or member.guild_permissions.administrator:
            return True
        ids = {self.data["roles"].get("staff"), self.data["roles"].get("founder")}
        return any(r.id in ids for r in member.roles)

    def ticket_of_channel(self, channel: Any) -> Optional[dict]:
        return self.data["tickets"].get(str(getattr(channel, "id", 0)))

    def open_ticket_of(self, user_id: int) -> Optional[discord.abc.GuildChannel]:
        g = self.home
        for cid, t in list(self.data["tickets"].items()):
            if t["owner_id"] == user_id:
                ch = g.get_channel(int(cid)) if g else None
                if ch is not None:
                    return ch
                self.data["tickets"].pop(cid, None)
                save_data(self.data)
        return None

    # ---- lifecycle ----
    async def setup_hook(self) -> None:
        self.add_view(RulesView(self.cfg))
        self.add_view(TicketPanelView(self.cfg))
        self.add_view(TicketControlsView(self.cfg))
        self.add_view(ConfirmCloseView(self.cfg))

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        data = interaction.data or {}
        what = data.get("custom_id") or ("/" + data["name"] if data.get("name") else interaction.type.name)
        where = getattr(interaction.channel, "name", "?")
        log.info("Etkileşim: %s · %s · #%s", interaction.user, what, where)
        # A button from an old, non-persistent message (e.g. before a restart): nobody else will answer it.
        cid = data.get("custom_id")
        if interaction.type == discord.InteractionType.component and cid and not cid.startswith("store:"):
            await asyncio.sleep(0.5)
            if not interaction.response.is_done():
                try:
                    await interaction.response.send_message(self.s("button_expired"), ephemeral=True)
                except discord.HTTPException:
                    pass

    async def on_resumed(self) -> None:
        log.info("Discord bağlantısı yeniden kuruldu (resume).")

    async def on_disconnect(self) -> None:
        log.warning("Discord bağlantısı koptu; yeniden bağlanılıyor...")

    async def on_ready(self) -> None:
        log.info("Giriş yapıldı: %s (id %s)", self.user, self.user.id if self.user else "?")
        if self._adopted:
            return
        guild = None
        if self.guild_id:
            guild = self.get_guild(self.guild_id)
            if guild is None:
                log.warning(".env içindeki GUILD_ID=%s sunucusunda değilim; sunucu otomatik aranacak.", self.guild_id)
        if guild is None:
            if len(self.guilds) == 1:
                guild = self.guilds[0]
            elif not self.guilds:
                log.warning("Bot henüz hiçbir sunucuda değil. Şu linke tıklayıp sunucuna ekle:\n  %s",
                            invite_url(self.app_id or (self.user.id if self.user else "<APP_ID>")))
                return
            else:
                names = ", ".join(f"{g.name} ({g.id})" for g in self.guilds)
                log.error("Bot birden fazla sunucuda: %s. Hangisi olduğunu .env'de GUILD_ID= ile belirt.", names)
                return
        await self.adopt_guild(guild)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        log.info("Sunucuya eklendim: %s (%s)", guild.name, guild.id)
        if not self._adopted:
            await self.adopt_guild(guild)
        else:
            log.warning("Zaten %s sunucusuna bağlıyım; %s yok sayılıyor.", self.guild_id, guild.name)

    async def adopt_guild(self, guild: discord.Guild) -> None:
        self._adopted = True
        self.guild_id = guild.id
        if self.env.get("GUILD_ID") != str(guild.id):
            write_env_value("GUILD_ID", str(guild.id))
            self.env["GUILD_ID"] = str(guild.id)
            log.info("Sunucu bulundu ve .env'ye yazıldı: %s (GUILD_ID=%s)", guild.name, guild.id)
        else:
            log.info("Sunucu: %s (%s)", guild.name, guild.id)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        log.info("%d slash komutu bu sunucuya senkronize edildi: %s", len(synced),
                 ", ".join("/" + c.name for c in synced))
        await self.reconcile_tickets(guild)
        if self.run_setup_on_start:
            self.run_setup_on_start = False
            try:
                summary = await self.run_setup(guild, refresh=self.refresh_on_start)
                log.info("Kurulum tamam.\n%s", summary)
            except SetupBlocked as e:
                log.error("Kurulum yapılmadı: %s", e)
            except Exception:
                log.exception("Kurulum sırasında hata")

    async def reconcile_tickets(self, guild: discord.Guild) -> None:
        stale = [cid for cid in self.data["tickets"] if guild.get_channel(int(cid)) is None]
        for cid in stale:
            self.data["tickets"].pop(cid, None)
        if stale:
            save_data(self.data)
            log.info("Silinmiş %d ticket kanalı kayıtlardan temizlendi.", len(stale))

    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        if self.data["tickets"].pop(str(channel.id), None) is not None:
            save_data(self.data)
            log.info("Ticket kanalı silindi, kayıt temizlendi: #%s", channel.name)

    async def on_member_join(self, member: discord.Member) -> None:
        if member.guild.id != self.guild_id:
            return
        ch = self.channel("welcome")
        if ch is None:
            return
        ctx = {**self.ctx(member.guild), "member": member.mention, "member_name": member.display_name,
               "member_count": member.guild.member_count or 0}
        e = make_embed(self.cfg, self.cfg["messages"]["member_join"], ctx)
        e.set_thumbnail(url=member.display_avatar.url)
        try:
            await ch.send(content=member.mention, embed=e, allowed_mentions=discord.AllowedMentions(users=True))
        except discord.HTTPException as exc:
            log.warning("Karşılama mesajı gönderilemedi: %s", exc)

    # ---- setup ----
    async def run_setup(self, guild: discord.Guild, refresh: bool = False) -> str:
        async with self.setup_lock:
            self.cfg = load_config()
            todos = find_todos(self.cfg)
            if todos:
                raise SetupBlocked(self.s("setup_todo", fields="\n".join(f"• {t}" for t in todos)))
            problems = await validate_config(self.cfg)
            if problems:
                raise SetupBlocked("Discord limit errors in config.json:\n" + "\n".join(problems[:15]))
            self.add_view(RulesView(self.cfg))
            self.add_view(TicketPanelView(self.cfg))
            self.add_view(TicketControlsView(self.cfg))
            rep: dict[str, list[str]] = {"created": [], "adopted": [], "updated": [], "unchanged": [],
                                         "messages": [], "warnings": []}
            roles = await self.ensure_roles(guild, rep)
            await self.assign_founder(guild, roles, rep)
            await self.ensure_channels(guild, roles, rep)
            await self.ensure_messages(guild, refresh, rep)
            await self.ensure_invite(guild, rep)
            path = write_website(self.cfg, self.data.get("invite_url", ""))
            rep["messages"].append(f"website: {path.relative_to(BASE)}")
            self.data["setup_completed"] = True
            save_data(self.data)
            lines = [f"Created ({len(rep['created'])}): {', '.join(rep['created']) or '-'}",
                     f"Adopted existing ({len(rep['adopted'])}): {', '.join(rep['adopted']) or '-'}",
                     f"Updated ({len(rep['updated'])}): {', '.join(rep['updated']) or '-'}",
                     f"Unchanged: {len(rep['unchanged'])}",
                     "Messages: " + ("; ".join(rep["messages"]) or "-")]
            if rep["warnings"]:
                lines.append("Warnings: " + "; ".join(rep["warnings"]))
            return "\n".join(lines)

    async def ensure_roles(self, guild: discord.Guild, rep: dict) -> dict[str, discord.Role]:
        roles: dict[str, discord.Role] = {}
        for key in ROLE_ORDER:
            rc = self.cfg["roles"][key]
            name, color, hoist, perms = rc["name"], parse_color(rc.get("color"), 0), bool(rc.get("hoist")), ROLE_PERMS[key]
            rid = self.data["roles"].get(key)
            role = guild.get_role(rid) if rid else None
            if role is None:
                role = discord.utils.get(guild.roles, name=name)
            if role is None:
                role = await guild.create_role(name=name, permissions=perms, colour=discord.Colour(color),
                                               hoist=hoist, mentionable=False, reason="Store setup")
                rep["created"].append(f"role {name}")
            else:
                changes: dict[str, Any] = {}
                if role.name != name:
                    changes["name"] = name
                if role.permissions != perms:
                    changes["permissions"] = perms
                if role.colour.value != color:
                    changes["colour"] = discord.Colour(color)
                if role.hoist != hoist:
                    changes["hoist"] = hoist
                if changes:
                    try:
                        await role.edit(**changes, reason="Store setup")
                        rep["updated"].append(f"role {name}")
                    except discord.Forbidden:
                        rep["warnings"].append(f"cannot edit role {role.name}: move the bot role to the top")
                else:
                    rep["unchanged"].append(f"role {name}")
            roles[key] = role
            self.data["roles"][key] = role.id
        save_data(self.data)
        ordered = [roles[k] for k in ROLE_ORDER]
        if not all(ordered[i].position > ordered[i + 1].position for i in range(len(ordered) - 1)):
            slots = sorted((r.position for r in ordered), reverse=True)
            try:
                await guild.edit_role_positions(positions=dict(zip(ordered, slots)), reason="Store setup: role order")
                rep["updated"].append("role order")
            except discord.HTTPException as exc:
                rep["warnings"].append(f"could not reorder roles ({exc.status}): move the bot role to the top")
        return roles

    async def assign_founder(self, guild: discord.Guild, roles: dict, rep: dict) -> None:
        try:
            owner = guild.owner or await guild.fetch_member(guild.owner_id)
            if roles["founder"] not in owner.roles:
                await owner.add_roles(roles["founder"], reason="Store setup: server owner")
                rep["updated"].append(f"{roles['founder'].name} -> {owner}")
        except discord.HTTPException as exc:
            rep["warnings"].append(f"could not give Founder to the owner ({exc.status})")

    async def ensure_channels(self, guild: discord.Guild, roles: dict, rep: dict) -> None:
        targets = {"everyone": guild.default_role, "member": roles["member"], "customer": roles["customer"],
                   "staff": roles["staff"], "bot": guild.me}

        def resolve(plan: dict) -> dict:
            return {targets[k]: v for k, v in plan.items()}

        # IDs that already belong to something: never adopt them for another slot.
        taken = {int(c) for c in self.data["tickets"]}
        taken |= {v for v in self.data["categories"].values() if v}
        taken |= {v for v in self.data["channels"].values() if v}

        cats: dict[str, discord.CategoryChannel] = {}
        for key in CATEGORY_ORDER:
            cc = cat_conf(self.cfg, key)
            name = cc["name"]
            ow = resolve(plan_overwrites(*CATEGORY_SPEC[key]))
            cid = self.data["categories"].get(key)
            cat = guild.get_channel(cid) if cid else None
            if not isinstance(cat, discord.CategoryChannel):
                cat = find_existing(guild.categories, name, cc.get("aliases", []), taken)
                if cat is not None and cat.name != name:
                    rep["adopted"].append(f"{cat.name} → {name}")
            if cat is None:
                cat = await guild.create_category(name, overwrites=ow, reason="Store setup")
                rep["created"].append(f"category {name}")
            else:
                changes: dict[str, Any] = {}
                if cat.name != name:
                    changes["name"] = name
                if cat.overwrites != ow:
                    changes["overwrites"] = ow
                if changes:
                    await cat.edit(**changes, reason="Store setup")
                    rep["updated"].append(f"category {name}")
                else:
                    rep["unchanged"].append(f"category {name}")
            cats[key] = cat
            taken.add(cat.id)
            self.data["categories"][key] = cat.id
        save_data(self.data)

        tctx = base_ctx(self.cfg)
        for key, (cat_key, view, write) in channel_spec(self.cfg).items():
            cc = channel_conf(self.cfg, key)
            name, topic = norm_channel_name(cc["name"]), fmt(cc.get("topic", ""), tctx)
            ow = resolve(plan_overwrites(view, write))
            cid = self.data["channels"].get(key)
            ch = guild.get_channel(cid) if cid else None
            if not isinstance(ch, discord.TextChannel):
                ch = find_existing(guild.text_channels, name, cc.get("aliases", []), taken)
                if ch is not None and ch.name != name:
                    rep["adopted"].append(f"#{ch.name} → #{name}")
            if ch is None:
                ch = await guild.create_text_channel(name, category=cats[cat_key], overwrites=ow, topic=topic,
                                                     reason="Store setup")
                rep["created"].append(f"#{name}")
            else:
                changes = {}
                if ch.name != name:
                    changes["name"] = name
                if (ch.topic or "") != topic:
                    changes["topic"] = topic
                if ch.category_id != cats[cat_key].id:
                    changes["category"] = cats[cat_key]
                if ch.overwrites != ow:
                    changes["overwrites"] = ow
                if changes:
                    await ch.edit(**changes, reason="Store setup")
                    rep["updated"].append(f"#{name} ({', '.join(changes)})")
                else:
                    rep["unchanged"].append(f"#{name}")
            taken.add(ch.id)
            self.data["channels"][key] = ch.id
        save_data(self.data)

    async def ensure_invite(self, guild: discord.Guild, rep: dict) -> None:
        code = self.data.get("invite_code")
        if code:
            try:
                await self.fetch_invite(code)
                return
            except discord.NotFound:
                pass
        ch = self.channel("rules")
        if ch is None:
            return
        inv = await ch.create_invite(max_age=0, max_uses=0, unique=False, reason="Store setup: permanent invite")
        self.data["invite_code"], self.data["invite_url"] = inv.code, inv.url
        save_data(self.data)
        rep["created"].append(f"invite {inv.url}")

    async def _messages_exist(self, channel: discord.TextChannel, ids: list[int]) -> bool:
        if not ids:
            return False
        for mid in ids:
            try:
                await channel.fetch_message(mid)
            except discord.NotFound:
                return False
        return True

    async def _delete_messages(self, guild: discord.Guild, rec: dict) -> None:
        ch = guild.get_channel(rec.get("channel_id") or 0)
        if not isinstance(ch, discord.TextChannel):
            return
        for mid in rec.get("message_ids", []):
            try:
                await ch.get_partial_message(mid).delete()
            except discord.HTTPException:
                pass

    async def _send(self, channel: discord.TextChannel, payloads: list[dict]) -> list[int]:
        ids = []
        for p in payloads:
            kwargs: dict[str, Any] = {"embeds": p["embeds"], "allowed_mentions": discord.AllowedMentions.none()}
            if p.get("content"):
                kwargs["content"] = p["content"]
            if p.get("view") is not None:
                kwargs["view"] = p["view"]
            ids.append((await channel.send(**kwargs)).id)
        return ids

    async def ensure_messages(self, guild: discord.Guild, refresh: bool, rep: dict) -> None:
        ctx = self.ctx(guild)
        for key, ch_key in message_targets(self.cfg).items():
            channel = self.channel(ch_key)
            if channel is None:
                rep["warnings"].append(f"channel for {key} missing")
                continue
            if key == "launch":
                if self.data.get("launch_announced"):
                    rep["messages"].append("launch: already sent, not repeated")
                    continue
                ids = await self._send(channel, build_message(self.cfg, key, ctx))
                self.data["messages"][key] = {"channel_id": channel.id, "message_ids": ids}
                self.data["launch_announced"] = True
                save_data(self.data)
                rep["messages"].append("launch: sent")
                continue
            rec = self.data["messages"].get(key)
            if rec and not refresh and rec.get("channel_id") == channel.id \
                    and await self._messages_exist(channel, rec.get("message_ids", [])):
                rep["messages"].append(f"{key}: kept")
                continue
            if rec:
                await self._delete_messages(guild, rec)
            ids = await self._send(channel, build_message(self.cfg, key, ctx))
            self.data["messages"][key] = {"channel_id": channel.id, "message_ids": ids}
            save_data(self.data)
            rep["messages"].append(f"{key}: {'re-sent' if rec else 'sent'}")

    # ---- buttons ----
    async def handle_verify(self, interaction: discord.Interaction) -> None:
        role = self.role("member")
        if role is None:
            raise NotSetUp()
        member = interaction.user
        if role in member.roles:
            await interaction.response.send_message(self.s("verify_already"), ephemeral=True)
            return
        await member.add_roles(role, reason="Accepted the rules")
        await interaction.response.send_message(self.s("verify_done"), ephemeral=True)

    async def handle_ticket_button(self, interaction: discord.Interaction, key: str) -> None:
        cat = next((c for c in self.cfg["tickets"]["categories"] if c["key"] == key), None)
        if cat is None:
            await interaction.response.send_message(self.s("ticket_category_gone"), ephemeral=True)
            return
        existing = self.open_ticket_of(interaction.user.id)
        if existing is not None:
            await interaction.response.send_message(self.s("ticket_already_open", channel=existing.mention),
                                                    ephemeral=True)
            return
        wait = self.ticket_cooldown_left(interaction.user)
        if wait:
            await interaction.response.send_message(self.s("ticket_cooldown", seconds=wait), ephemeral=True)
            return
        await interaction.response.send_modal(TicketModal(self.cfg, cat))

    def ticket_cooldown_left(self, user: Any) -> int:
        """Seconds a non-staff user must still wait before opening another ticket (anti-spam)."""
        if self.is_staff(user):
            return 0
        cooldown = int(self.cfg["tickets"].get("cooldown_seconds", 300))
        last = self._last_ticket_at.get(user.id)
        if last is None:
            return 0
        return max(0, int(last + cooldown - time.monotonic()))

    async def create_ticket(self, interaction: discord.Interaction, cat: dict, subject: str, details: str,
                            extras: Optional[list[tuple[str, str]]] = None) -> None:
        extras = extras or []
        await interaction.response.defer(ephemeral=True, thinking=True)
        guild, user = interaction.guild, interaction.user
        async with self.ticket_lock:
            existing = self.open_ticket_of(user.id)
            if existing is not None:
                await interaction.followup.send(self.s("ticket_already_open", channel=existing.mention), ephemeral=True)
                return
            wait = self.ticket_cooldown_left(user)
            if wait:
                await interaction.followup.send(self.s("ticket_cooldown", seconds=wait), ephemeral=True)
                return
            self._last_ticket_at[user.id] = time.monotonic()
            category, staff = self.category("tickets"), self.role("staff")
            if category is None or staff is None:
                raise NotSetUp()
            number = int(self.data.get("ticket_counter", 0)) + 1
            plan = ticket_plan()
            overwrites = {guild.default_role: plan["everyone"], user: plan["owner"], staff: plan["staff"],
                          guild.me: plan["bot"]}
            name = f"{cat.get('emoji', '')}・{number:04d}-{slug(user.name)}".lstrip("・")
            channel = await guild.create_text_channel(
                name, category=category, overwrites=overwrites,
                topic=f"Ticket #{number:04d} · {user} · {cat['label']}: {subject}"[:1024],
                reason=f"Ticket #{number:04d} for {user}")
            self.data["ticket_counter"] = number
            self.data["tickets"][str(channel.id)] = {
                "number": number, "owner_id": user.id, "category": cat["key"], "category_label": cat["label"],
                "subject": subject, "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "claimed_by": None,
                "extra": [list(x) for x in extras],
            }
            save_data(self.data)
        embed = ticket_opened_embed(self.cfg, self.ctx(guild), cat, number, user.mention, subject, details, extras)
        await channel.send(content=f"{user.mention} {staff.mention}", embed=embed, view=TicketControlsView(self.cfg),
                           allowed_mentions=discord.AllowedMentions(users=True, roles=True))
        await interaction.followup.send(self.s("ticket_created", channel=channel.mention), ephemeral=True)
        log.info("Ticket #%04d açıldı: %s (%s)", number, user, cat["key"])
        if self.env.get("TELEGRAM_BOT_TOKEN") and self.cfg.get("telegram", {}).get("enabled", True):
            text = telegram_ticket_text(self.cfg, self.data["tickets"][str(channel.id)], user, details,
                                        f"https://discord.com/channels/{guild.id}/{channel.id}")
            task = asyncio.create_task(notify_telegram(self.env, text))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    async def handle_claim(self, interaction: discord.Interaction) -> None:
        ticket = self.ticket_of_channel(interaction.channel)
        if ticket is None:
            await interaction.response.send_message(self.s("ticket_not_a_ticket"), ephemeral=True)
            return
        if not self.is_staff(interaction.user):
            await interaction.response.send_message(self.s("staff_only"), ephemeral=True)
            return
        if ticket.get("claimed_by"):
            await interaction.response.send_message(self.s("ticket_already_claimed", staff=f"<@{ticket['claimed_by']}>"),
                                                    ephemeral=True)
            return
        ticket["claimed_by"] = interaction.user.id
        save_data(self.data)
        await interaction.response.send_message(self.s("ticket_claimed", staff=interaction.user.mention))

    async def handle_close_button(self, interaction: discord.Interaction) -> None:
        ticket = self.ticket_of_channel(interaction.channel)
        if ticket is None:
            await interaction.response.send_message(self.s("ticket_not_a_ticket"), ephemeral=True)
            return
        if interaction.user.id != ticket["owner_id"] and not self.is_staff(interaction.user):
            await interaction.response.send_message(self.s("owner_or_staff_only"), ephemeral=True)
            return
        await interaction.response.send_message(self.s("ticket_close_confirm"), view=ConfirmCloseView(self.cfg),
                                                ephemeral=True)

    async def build_transcript(self, channel: discord.TextChannel, ticket: dict) -> tuple[str, int]:
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        lines = [f"{self.cfg['product']['name']} — Ticket #{ticket['number']:04d}",
                 f"Channel: #{channel.name} ({channel.id})",
                 f"Owner: {ticket['owner_id']}",
                 f"Category: {ticket.get('category_label', ticket.get('category'))}",
                 f"Subject: {ticket.get('subject', '')}",
                 *[f"{label}: {value}" for label, value in ticket.get("extra", [])],
                 f"Opened: {ticket.get('created_at')}",
                 f"Transcript created: {now}",
                 "=" * 60]
        count = 0
        async for m in channel.history(limit=None, oldest_first=True):
            count += 1
            ts = m.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
            tag = " [BOT]" if m.author.bot else ""
            lines.append(f"[{ts}] {m.author} ({m.author.id}){tag}: {m.content}")
            for e in m.embeds:
                parts = []
                if e.title:
                    parts.append(f"title: {e.title}")
                if e.description:
                    parts.append(f"description: {e.description}")
                for f in e.fields:
                    parts.append(f"{f.name}: {f.value}")
                if e.image and e.image.url:
                    parts.append(f"image: {e.image.url}")
                if e.footer and e.footer.text:
                    parts.append(f"footer: {e.footer.text}")
                lines.append("    [Embed] " + " | ".join(parts).replace("\n", "\n            "))
            for a in m.attachments:
                lines.append(f"    [Attachment] {a.filename}: {a.url}")
            for st in m.stickers:
                lines.append(f"    [Sticker] {st.name}")
        lines.append("=" * 60)
        lines.append(f"{count} messages")
        return "\n".join(lines), count

    async def close_ticket(self, channel: Any, closed_by: Any, reason: str = "") -> None:
        ticket = self.ticket_of_channel(channel)
        if ticket is None or channel.id in self.closing:
            return
        self.closing.add(channel.id)
        try:
            delay = int(self.cfg["tickets"].get("close_delay_seconds", 5))
            transcript, count = await self.build_transcript(channel, ticket)
            await channel.send(self.s("ticket_closing", seconds=delay))
            data = transcript.encode("utf-8")
            fname = f"ticket-{ticket['number']:04d}.txt"
            summary = ticket_closed_embed(self.cfg, self.ctx(channel.guild), ticket, closed_by.mention, count, reason)
            logs = self.channel("ticket_logs")
            if logs is not None:
                try:
                    await logs.send(embed=summary, file=discord.File(io.BytesIO(data), filename=fname))
                except discord.HTTPException as exc:
                    log.warning("Döküm ticket-logs'a gönderilemedi: %s", exc)
            try:
                owner = channel.guild.get_member(ticket["owner_id"]) or await self.fetch_user(ticket["owner_id"])
                await owner.send(content=self.s("ticket_dm_note", guild=channel.guild.name), embed=summary,
                                 file=discord.File(io.BytesIO(data), filename=fname))
            except discord.HTTPException:
                log.info("Ticket sahibine DM gönderilemedi (DM kapalı olabilir).")
            if self.env.get("TELEGRAM_BOT_TOKEN") and self.cfg.get("telegram", {}).get("enabled", True):
                g = channel.guild
                owner_m = g.get_member(ticket["owner_id"])
                claimer = g.get_member(ticket["claimed_by"]) if ticket.get("claimed_by") else None
                text = telegram_closed_text(self.cfg, ticket, str(owner_m) if owner_m else str(ticket["owner_id"]),
                                            closed_by, str(claimer) if claimer else "", reason, count)
                task = asyncio.create_task(notify_telegram(self.env, text, (data, fname)))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            self.data["tickets"].pop(str(channel.id), None)
            save_data(self.data)
            await asyncio.sleep(delay)
            await channel.delete(reason=f"Ticket #{ticket['number']:04d} closed by {closed_by}")
            log.info("Ticket #%04d kapatıldı (%s).", ticket["number"], closed_by)
        finally:
            self.closing.discard(channel.id)

    async def post_announcement(self, interaction: discord.Interaction, channel_key: str, ping: str, title: str,
                                body: str, image: str) -> None:
        if image and not re.match(r"^https?://", image):
            await interaction.response.send_message(self.s("announce_bad_image"), ephemeral=True)
            return
        channel = self.channel(channel_key)
        if channel is None:
            raise NotSetUp()
        e = discord.Embed(title=title, description=body, color=parse_color(self.cfg["product"].get("color")),
                          timestamp=dt.datetime.now(dt.timezone.utc))
        if image:
            e.set_image(url=image)
        e.set_footer(text=self.cfg["product"]["name"])
        content = {"everyone": "@everyone", "here": "@here"}.get(ping)
        await channel.send(content=content, embed=e, allowed_mentions=discord.AllowedMentions(everyone=True))
        await interaction.response.send_message(self.s("announce_sent", channel=channel.mention), ephemeral=True)


def register_commands(bot: StoreBot) -> None:
    tree = bot.tree

    @tree.error
    async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        await report_error(interaction, error)

    async def deny(interaction: discord.Interaction, key: str = "staff_only") -> None:
        await interaction.response.send_message(bot.s(key), ephemeral=True)

    @tree.command(name="setup", description="Create or update roles, channels, permissions and panels")
    @app_commands.describe(refresh_messages="Delete and re-send every panel (use after editing config.json)")
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    async def setup_cmd(interaction: discord.Interaction, refresh_messages: bool = False) -> None:
        m = interaction.user
        if not (m.id == interaction.guild.owner_id or m.guild_permissions.administrator):
            return await deny(interaction, "admin_only")
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            summary = await bot.run_setup(interaction.guild, refresh=refresh_messages)
        except SetupBlocked as e:
            await interaction.followup.send(str(e)[:2000], ephemeral=True)
            return
        await interaction.followup.send(bot.s("setup_done", summary=summary)[:2000], ephemeral=True)

    @tree.command(name="announce", description="Post an announcement (staff)")
    @app_commands.describe(channel="Where to post", ping="Who to ping")
    @app_commands.choices(
        channel=[app_commands.Choice(name="announcements", value="announcements"),
                 app_commands.Choice(name="updates", value="updates")],
        ping=[app_commands.Choice(name="none", value="none"),
              app_commands.Choice(name="@here", value="here"),
              app_commands.Choice(name="@everyone", value="everyone")])
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def announce(interaction: discord.Interaction, channel: app_commands.Choice[str],
                       ping: Optional[app_commands.Choice[str]] = None) -> None:
        if not bot.is_staff(interaction.user):
            return await deny(interaction)
        await interaction.response.send_modal(AnnounceModal(bot.cfg, channel.value, ping.value if ping else "none"))

    @tree.command(name="add-customer", description="Give a user the customer role and send a welcome DM (staff)")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def add_customer(interaction: discord.Interaction, user: discord.Member) -> None:
        if not bot.is_staff(interaction.user):
            return await deny(interaction)
        customer, member = bot.role("customer"), bot.role("member")
        if customer is None:
            raise NotSetUp()
        missing = [r for r in (customer, member) if r is not None and r not in user.roles]
        if missing:
            await user.add_roles(*missing, reason=f"Customer added by {interaction.user}")
        ctx = {**bot.ctx(interaction.guild), "member": user.mention, "member_name": user.display_name}
        try:
            await user.send(embed=make_embed(bot.cfg, bot.cfg["messages"]["customer_welcome_dm"], ctx))
            msg = bot.s("customer_added", user=user.mention)
        except discord.HTTPException:
            msg = bot.s("customer_added_dm_failed", user=user.mention)
        await interaction.response.send_message(msg, ephemeral=True)

    @tree.command(name="remove-customer", description="Remove the customer role from a user (staff)")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def remove_customer(interaction: discord.Interaction, user: discord.Member) -> None:
        if not bot.is_staff(interaction.user):
            return await deny(interaction)
        customer = bot.role("customer")
        if customer is None:
            raise NotSetUp()
        if customer not in user.roles:
            return await interaction.response.send_message(bot.s("customer_not_customer", user=user.mention),
                                                           ephemeral=True)
        await user.remove_roles(customer, reason=f"Customer removed by {interaction.user}")
        await interaction.response.send_message(bot.s("customer_removed", user=user.mention), ephemeral=True)

    @tree.command(name="ticket-add", description="Add a user to this ticket (staff)")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def ticket_add(interaction: discord.Interaction, user: discord.Member) -> None:
        if not bot.is_staff(interaction.user):
            return await deny(interaction)
        if bot.ticket_of_channel(interaction.channel) is None:
            return await deny(interaction, "ticket_not_a_ticket")
        await interaction.channel.set_permissions(user, overwrite=ticket_plan()["owner"],
                                                  reason=f"Added to ticket by {interaction.user}")
        await interaction.response.send_message(bot.s("ticket_user_added", user=user.mention))

    @tree.command(name="ticket-remove", description="Remove a user from this ticket (staff)")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def ticket_remove(interaction: discord.Interaction, user: discord.Member) -> None:
        if not bot.is_staff(interaction.user):
            return await deny(interaction)
        ticket = bot.ticket_of_channel(interaction.channel)
        if ticket is None:
            return await deny(interaction, "ticket_not_a_ticket")
        if user.id == ticket["owner_id"]:
            return await deny(interaction, "ticket_cannot_remove_owner")
        await interaction.channel.set_permissions(user, overwrite=None,
                                                  reason=f"Removed from ticket by {interaction.user}")
        await interaction.response.send_message(bot.s("ticket_user_removed", user=user.mention))

    @tree.command(name="ticket-close", description="Close this ticket (staff)")
    @app_commands.describe(reason="Optional reason, shown in the transcript summary")
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.guild_only()
    async def ticket_close(interaction: discord.Interaction, reason: Optional[str] = None) -> None:
        if not bot.is_staff(interaction.user):
            return await deny(interaction)
        if bot.ticket_of_channel(interaction.channel) is None:
            return await deny(interaction, "ticket_not_a_ticket")
        await interaction.response.send_message("🔒", ephemeral=True)
        await bot.close_ticket(interaction.channel, interaction.user, reason or "")


# --------------------------------------------------------------------------------------
# Offline validation
# --------------------------------------------------------------------------------------
def embed_problems(e: discord.Embed, where: str) -> list[str]:
    out = []
    if e.title and len(e.title) > 256:
        out.append(f"{where}: title {len(e.title)} > 256")
    if e.description and len(e.description) > 4096:
        out.append(f"{where}: description {len(e.description)} > 4096")
    if len(e.fields) > 25:
        out.append(f"{where}: {len(e.fields)} fields > 25")
    for i, f in enumerate(e.fields):
        if not f.name or len(f.name) > 256:
            out.append(f"{where}: field {i} name length {len(f.name or '')} (1..256)")
        if not f.value or len(f.value) > 1024:
            out.append(f"{where}: field '{(f.name or '')[:30]}' value length {len(f.value or '')} (1..1024)")
    if e.footer and e.footer.text and len(e.footer.text) > 2048:
        out.append(f"{where}: footer > 2048")
    if len(e) > 6000:
        out.append(f"{where}: embed total {len(e)} > 6000")
    return out


def payload_problems(p: dict, where: str) -> list[str]:
    out = []
    embeds = p.get("embeds", [])
    if len(embeds) > 10:
        out.append(f"{where}: {len(embeds)} embeds > 10")
    total = sum(len(e) for e in embeds)
    if total > 6000:
        out.append(f"{where}: message embed total {total} > 6000")
    if p.get("content") and len(p["content"]) > 2000:
        out.append(f"{where}: content > 2000")
    for i, e in enumerate(embeds):
        out += embed_problems(e, f"{where}[embed {i}]")
    view = p.get("view")
    if view is not None:
        for item in view.children:
            if isinstance(item, discord.ui.Button) and item.label and len(item.label) > 80:
                out.append(f"{where}: button label > 80")
    return out


async def validate_config(cfg: dict) -> list[str]:
    """Discord-limit checks on every message the bot can send. Needs a running loop (views)."""
    problems: list[str] = []
    prods = products(cfg)
    pkeys = [p.get("key", "") for p in prods]
    if not prods:
        return ["store.products is empty"]
    if len(set(pkeys)) != len(pkeys):
        return ["store.products: duplicate keys"]
    for p in prods:
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", p["key"]):
            problems.append(f"product key '{p['key']}' must be a-z, 0-9, _ or -")
        if not p.get("packages"):
            problems.append(f"product '{p['key']}' has no packages")
    chan_ids = {k: 900000000000000000 + i for i, k in enumerate(channel_spec(cfg))}
    role_ids = {k: 910000000000000000 + i for i, k in enumerate(ROLE_ORDER)}
    ctx = base_ctx(cfg, 920000000000000000, chan_ids, role_ids, "X" * 100)
    for key in message_targets(cfg):
        for i, p in enumerate(build_message(cfg, key, ctx)):
            problems += payload_problems(p, f"{key}#{i}")
    cats = cfg["tickets"]["categories"]
    keys = [c["key"] for c in cats]
    if len(set(keys)) != len(keys):
        problems.append("tickets.categories: duplicate keys")
    if not 1 <= len(cats) <= 25:
        problems.append("tickets.categories: need 1..25 categories")
    for c in cats:
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", c["key"]):
            problems.append(f"ticket category key '{c['key']}' must be a-z, 0-9, _ or -")
        if len(c["label"]) > 80:
            problems.append(f"ticket category label '{c['label'][:20]}' > 80")
        xf = c.get("extra_fields", [])
        if len(xf) > 3:
            problems.append(f"ticket category '{c['key']}': at most 3 extra_fields (Discord modal limit)")
        for f in xf:
            if len(f.get("label", "")) > 45 or not f.get("label"):
                problems.append(f"ticket category '{c['key']}': extra field label must be 1..45 chars")
            if len(f.get("placeholder", "")) > 100:
                problems.append(f"ticket category '{c['key']}': extra field placeholder > 100")
        fake_extras = [(f["label"], "X" * int(f.get("max_length", 100))) for f in xf[:3]]
        e = ticket_opened_embed(cfg, ctx, c, 9999, "<@123456789012345678>", "S" * 100, "D" * 1000, fake_extras)
        problems += embed_problems(e, f"ticket_opened[{c['key']}]")
        title = fmt(cfg["tickets"]["modal_title"], {"label": c["label"]})
        if len(title) > 45:
            problems.append(f"ticket modal title '{title}' > 45 (will be cut)")
    t = cfg["tickets"]
    for k in ("subject_label", "details_label"):
        if len(t[k]) > 45:
            problems.append(f"tickets.{k} > 45")
    for k in ("subject_placeholder", "details_placeholder"):
        if len(t.get(k, "")) > 100:
            problems.append(f"tickets.{k} > 100")
    a = cfg["announce"]
    for k in ("modal_title", "title_label", "body_label", "image_label"):
        if len(a[k]) > 45:
            problems.append(f"announce.{k} > 45")
    fake_ticket = {"number": 9999, "owner_id": 123456789012345678, "category_label": "C" * 80, "subject": "S" * 100,
                   "created_at": dt.datetime.now(dt.timezone.utc).isoformat(), "claimed_by": 123456789012345678}
    problems += embed_problems(ticket_closed_embed(cfg, ctx, fake_ticket, "<@123456789012345678>", 99999, "R" * 500),
                               "ticket_closed")
    jctx = {**ctx, "member": "<@123456789012345678>", "member_name": "N" * 32, "member_count": 999999}
    problems += embed_problems(make_embed(cfg, cfg["messages"]["member_join"], jctx), "member_join")
    problems += embed_problems(make_embed(cfg, cfg["messages"]["customer_welcome_dm"], jctx), "customer_welcome_dm")
    ann = discord.Embed(title="T" * 256, description="B" * 4000)
    ann.set_footer(text=cfg["product"]["name"])
    problems += embed_problems(ann, "announcement(max)")
    for k, v in cfg["strings"].items():
        if len(fmt(v, {})) > 1800:
            problems.append(f"strings.{k} too long")
    return problems


def permission_selftest(cfg: dict) -> list[str]:
    """Simulate the planned overwrites against the owner's table (permissive @everyone base)."""
    ids = {"everyone": "0", "member": "1", "customer": "2", "staff": "3"}
    base = P(view_channel=True, send_messages=True, read_message_history=True, add_reactions=True,
             create_public_threads=True, create_private_threads=True, send_messages_in_threads=True,
             embed_links=True, attach_files=True).value
    role_perms = {ids[k]: ROLE_PERMS[k].value for k in ("member", "customer", "staff")}
    problems = []

    def as_ids(plan: dict) -> dict:
        out = {}
        for k, ow in plan.items():
            if k in ids:
                a, d = ow.pair()
                out[ids[k]] = (a.value, d.value)
        return out

    rows = [(k, plan_overwrites(v, w)) for k, (_, v, w) in channel_spec(cfg).items()]
    rows.append(("#tickets", plan_overwrites(*CATEGORY_SPEC["tickets"])))
    for key, plan in rows:
        ows = as_ids(plan)
        for i, (label, roles) in enumerate(SUBJECTS):
            p = effective(base, role_perms, [ids[r] for r in roles], ows, "0")
            got = classify(p)
            if got != expected_row(key)[i]:
                problems.append(f"{key} / {label}: got {got}, expected {expected_row(key)[i]}")
            if got == "V" and p & P_THREADS:
                problems.append(f"{key} / {label}: read-only but threads allowed")
            if got != "-" and not p & P_REACT:
                problems.append(f"{key} / {label}: reactions blocked")
    # a real ticket channel: owner (member overwrite) sees+writes, others hidden, staff sees+writes
    tp = ticket_plan()
    ows = as_ids({k: v for k, v in tp.items() if k in ("everyone", "staff")})
    a, d = tp["owner"].pair()
    ows["99"] = (a.value, d.value)
    if classify(effective(base, role_perms, [ids["member"]], ows, "0", member_id="99")) != "VW":
        problems.append("ticket: owner cannot see+write")
    if classify(effective(base, role_perms, [ids["member"], ids["customer"]], ows, "0")) != "-":
        problems.append("ticket: other members can see it")
    if classify(effective(base, role_perms, [ids["staff"]], ows, "0")) != "VW":
        problems.append("ticket: staff cannot see+write")
    return problems


async def selftest() -> int:
    print("== Offline self-test ==")
    cfg = load_config()
    failures: list[str] = []
    print(f"discord.py {discord.__version__}, Python {sys.version.split()[0]}")
    for k in CHANNEL_SPEC:
        if k != "pricing" and k not in cfg["channels"]:
            failures.append(f"config.channels.{k} missing")
    for k in CATEGORY_ORDER:
        if k not in cfg["categories"]:
            failures.append(f"config.categories.{k} missing")
    for k in ROLE_ORDER:
        if k not in cfg["roles"]:
            failures.append(f"config.roles.{k} missing")
    if failures:
        for f in failures:
            print("FAIL", f)
        return 1

    views = {"RulesView": RulesView(cfg), "TicketPanelView": TicketPanelView(cfg),
             "TicketControlsView": TicketControlsView(cfg), "ConfirmCloseView": ConfirmCloseView(cfg)}
    for name, v in views.items():
        cids = [i.custom_id for i in v.children]
        ok = v.timeout is None and v.is_persistent() and all(c and len(c) <= 100 for c in cids)
        print(f"{'OK  ' if ok else 'FAIL'} {name}: persistent={v.is_persistent()} timeout={v.timeout} ids={cids}")
        if not ok:
            failures.append(f"{name} not persistent")

    bot = StoreBot()
    cmds = sorted(c.name for c in bot.tree.get_commands())
    want = sorted(["setup", "announce", "add-customer", "remove-customer", "ticket-add", "ticket-remove", "ticket-close"])
    print(f"{'OK  ' if cmds == want else 'FAIL'} slash commands: {', '.join('/' + c for c in cmds)}")
    if cmds != want:
        failures.append("slash command set differs")
    setup_param = next(c for c in bot.tree.get_commands() if c.name == "setup").parameters
    if [p.name for p in setup_param] != ["refresh_messages"]:
        failures.append("/setup refresh_messages option missing")

    for cat in cfg["tickets"]["categories"]:
        TicketModal(cfg, cat)
    AnnounceModal(cfg, "announcements", "none")

    limit_problems = await validate_config(cfg)
    print(f"{'OK  ' if not limit_problems else 'FAIL'} Discord limits (field<=1024, embed<=6000, ...): "
          f"{len(limit_problems)} problem(s)")
    for p in limit_problems:
        print("     ", p)
    failures += limit_problems

    sizes = []
    ctx = base_ctx(cfg, 1, {k: 10**17 + i for i, k in enumerate(channel_spec(cfg))}, {}, "Server")
    for key in message_targets(cfg):
        for p in build_message(cfg, key, ctx):
            sizes.append(f"{key}={sum(len(e) for e in p['embeds'])}")
    print("     embed sizes (chars):", ", ".join(sizes))

    perm_problems = permission_selftest(cfg)
    print(f"{'OK  ' if not perm_problems else 'FAIL'} permission model vs. owner's table: "
          f"{len(perm_problems)} mismatch(es)")
    for p in perm_problems:
        print("     ", p)
    failures += perm_problems

    todos = find_todos(cfg)
    if todos:
        print(f"WARN config.json has {len(todos)} TODO field(s); /setup refuses until they are filled:")
        for t in todos:
            print("      -", t)
    print("RESULT:", "PASS" if not failures else f"FAIL ({len(failures)})")
    return 0 if not failures else 1


# --------------------------------------------------------------------------------------
# REST: preflight + live verification
# --------------------------------------------------------------------------------------
def _headers(token: str) -> dict:
    return {"Authorization": f"Bot {token}", "User-Agent": USER_AGENT}


async def preflight(token: str, cfg: dict) -> int:
    """Validate the token, enable privileged intents, rename the bot. Returns the application id."""
    async with aiohttp.ClientSession(headers=_headers(token)) as s:
        async with s.get(f"{API}/users/@me") as r:
            if r.status == 401:
                log.error("Token geçersiz (401). Developer Portal > Bot > Reset Token ile yenisini al ve .env'ye yaz.")
                raise SystemExit(2)
            r.raise_for_status()
            me = await r.json()
        log.info("Token doğrulandı: bot kullanıcısı %s (id %s)", me["username"], me["id"])
        async with s.get(f"{API}/applications/@me") as r:
            r.raise_for_status()
            app = await r.json()
        flags = int(app.get("flags", 0))
        if flags & (FLAG_MEMBERS | FLAG_MEMBERS_LIMITED) and flags & (FLAG_CONTENT | FLAG_CONTENT_LIMITED):
            log.info("Privileged intent'ler (Server Members + Message Content) zaten açık.")
        else:
            new = (flags & FLAG_PRESENCE_LIMITED) | FLAG_MEMBERS_LIMITED | FLAG_CONTENT_LIMITED
            async with s.patch(f"{API}/applications/@me", json={"flags": new}) as r:
                if r.status < 300:
                    log.info("Privileged intent'ler API ile açıldı (Server Members + Message Content).")
                else:
                    log.warning("Intent'ler API ile açılamadı (HTTP %s: %s). Developer Portal > Bot > Privileged "
                                "Gateway Intents altında Server Members ve Message Content'i aç.",
                                r.status, (await r.text())[:200])
        name = cfg["product"]["name"].strip()
        if "TODO" in name:
            log.info("Ürün adı config.json'da henüz yok; bot kullanıcı adı değiştirilmedi.")
        elif "discord" in name.lower():
            log.warning("Kullanıcı adı 'discord' içeremez; bot adı değiştirilmedi.")
        else:
            desired = name[:32]
            if me["username"] != desired:
                async with s.patch(f"{API}/users/@me", json={"username": desired}) as r:
                    if r.status < 300:
                        log.info("Bot kullanıcı adı '%s' yapıldı.", desired)
                    else:
                        log.warning("Bot adı değiştirilemedi (HTTP %s: %s). Discord bunu saatte ~2 kez izin verir.",
                                    r.status, (await r.text())[:200])
        log.info("Davet linki (Application ID token yerine geçmez, sadece bu link için):\n  %s", invite_url(app["id"]))
        return int(app["id"])


async def verify(token: str, env: dict) -> int:
    cfg, data = load_config(), load_data()
    gid = env.get("GUILD_ID")
    if not gid:
        print("GUILD_ID yok: bot henüz bir sunucuya bağlanmadı.")
        return 1
    async with aiohttp.ClientSession(headers=_headers(token)) as s:
        async def get(path: str) -> Any:
            async with s.get(API + path) as r:
                r.raise_for_status()
                return await r.json()
        roles = await get(f"/guilds/{gid}/roles")
        chans = await get(f"/guilds/{gid}/channels")
        me = await get("/users/@me")
    role_perms = {r["id"]: int(r["permissions"]) for r in roles}
    base = role_perms[gid]
    rid = {k: str(v) for k, v in data["roles"].items()}
    by_id = {c["id"]: c for c in chans}
    sym = {"VW": "👁✍", "V": "👁", "-": "—"}

    print("\n## Roles (top → bottom)")
    for r in sorted(roles, key=lambda r: -r["position"]):
        mark = ""
        if r.get("tags", {}).get("bot_id") == me["id"]:
            mark = "  ← BOT ROLE"
        elif r["id"] in rid.values():
            mark = "  (store role)"
        if r["id"] != gid:
            print(f"  {r['position']:>3}  {r['name']}{mark}")

    print("\n## Permissions: expected vs. actual  (👁 sees, ✍ writes, — hidden)\n")
    print("| Channel | @everyone | Member | Member+Customer | Staff | |")
    print("|---|---|---|---|---|---|")
    targets = [(k, data["channels"].get(k), channel_conf(cfg, k)["name"]) for k in channel_spec(cfg)]
    targets.append(("#tickets", data["categories"].get("tickets"), cat_conf(cfg, "tickets")["name"] + " (category)"))
    all_ok = True
    for key, cid, label in targets:
        ch = by_id.get(str(cid))
        if ch is None:
            print(f"| {label} | missing | | | | ❌ |")
            all_ok = False
            continue
        ows = {o["id"]: (int(o["allow"]), int(o["deny"])) for o in ch.get("permission_overwrites", [])}
        cells, row_ok = [], True
        for i, (_, keys) in enumerate(SUBJECTS):
            p = effective(base, role_perms, [rid[k] for k in keys if k in rid], ows, gid)
            got, exp = classify(p), expected_row(key)[i]
            note = ""
            if got == "V" and p & P_THREADS:
                note += " threads!"
            if got != "-" and not p & P_REACT:
                note += " no-react!"
            ok = got == exp and not note
            row_ok &= ok
            cells.append(sym[got] + note if ok else f"{sym[got]}{note} (expected {sym[exp]})")
        all_ok &= row_ok
        print(f"| {ch['name']} | " + " | ".join(cells) + f" | {'✅' if row_ok else '❌'} |")
    open_tickets = [c for c in chans if c.get("parent_id") == str(data["categories"].get("tickets"))]
    print(f"\nOpen ticket channels: {len(open_tickets)}")
    managed = {str(v) for v in data["channels"].values()} | {str(v) for v in data["categories"].values()}
    managed |= set(data["tickets"])
    others = [c for c in chans if c["id"] not in managed]
    if others:
        print("\n## Channels the bot does not manage (left untouched)")
        for c in sorted(others, key=lambda c: (c.get("parent_id") or "", c.get("position", 0))):
            ows = {o["id"]: (int(o["allow"]), int(o["deny"])) for o in c.get("permission_overwrites", [])}
            seen = effective(base, role_perms, [], ows, gid) & P_VIEW
            kind = "category" if c["type"] == 4 else "channel"
            print(f"  {c['name']} ({kind}): @everyone {'CAN SEE IT' if seen else 'hidden'}")
    print("RESULT:", "ALL MATCH" if all_ok else "MISMATCHES FOUND")
    return 0 if all_ok else 1


# --------------------------------------------------------------------------------------
# Website: a static page generated from the same config.json (prices stay in sync)
# --------------------------------------------------------------------------------------
WEBSITE_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$name</title>
<meta name="description" content="$meta">
<style>
:root{--accent:$color;--bg:#0d0b10;--card:#17141c;--text:#ece8f1;--muted:#a49cb0;--line:#2a2531}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);line-height:1.6}
a{color:inherit}
.wrap{max-width:1040px;margin:0 auto;padding:0 20px}
header{display:flex;justify-content:space-between;align-items:center;padding:20px 0;gap:16px;flex-wrap:wrap}
.logo{font-weight:800;font-size:1.3rem;text-decoration:none}
.logo span{color:var(--accent)}
nav a{color:var(--muted);text-decoration:none;margin-left:20px;font-size:.95rem}
nav a:hover{color:var(--text)}
.hero{padding:88px 0 64px;text-align:center}
.hero h1{font-size:clamp(2.6rem,7vw,4.4rem);line-height:1.05;font-weight:800;letter-spacing:-.02em}
.hero h1 span{color:var(--accent)}
.hero p{color:var(--muted);font-size:1.15rem;margin:18px auto 32px;max-width:560px}
.btn{display:inline-block;background:var(--accent);color:#fff;text-decoration:none;font-weight:700;padding:14px 28px;border-radius:10px}
.btn:hover{filter:brightness(1.08)}
.btn.ghost{background:transparent;border:1px solid var(--line);color:var(--text);margin-left:10px}
section{padding:56px 0;border-top:1px solid var(--line)}
h2{font-size:1.8rem;margin-bottom:6px}
.lead{color:var(--muted);margin-bottom:28px}
.product{margin-bottom:36px}
.product h3{font-size:1.25rem;margin-bottom:4px}
.product>p{color:var(--muted);margin-bottom:14px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:24px}
.card .name{font-weight:700;text-transform:uppercase;letter-spacing:.08em;font-size:.8rem;color:var(--muted)}
.card .price{font-size:2.1rem;font-weight:800;color:var(--accent);margin:4px 0 8px}
.card p{color:var(--muted);font-size:.95rem}
ol.steps{list-style:none;counter-reset:s;display:grid;gap:12px}
ol.steps li{counter-increment:s;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 16px 16px 58px;position:relative}
ol.steps li::before{content:counter(s);position:absolute;left:16px;top:15px;width:28px;height:28px;border-radius:50%;background:var(--accent);color:#fff;font-weight:700;display:grid;place-items:center;font-size:.9rem}
.info{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px;margin-top:20px}
.info h3{font-size:1rem;margin-bottom:6px}
.info p,.info li{color:var(--muted)}
.info ul{list-style:none}
details{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 20px;margin-bottom:10px}
summary{cursor:pointer;font-weight:600}
details div{color:var(--muted);margin-top:10px}
.warn{background:color-mix(in srgb,var(--accent) 12%,transparent);border:1px solid color-mix(in srgb,var(--accent) 45%,transparent);border-radius:12px;padding:16px 20px;margin-top:24px}
.refund{color:var(--muted)}
footer{padding:32px 0;color:var(--muted);font-size:.9rem;text-align:center;border-top:1px solid var(--line)}
@media (max-width:600px){nav a{margin:0 14px 0 0}.btn.ghost{margin:12px 0 0}}
</style>
</head>
<body>
<div class="wrap">
<header>
  <a class="logo" href="#">$logo</a>
  <nav><a href="#pricing">Pricing</a><a href="#how">How to buy</a><a href="#faq">FAQ</a><a href="$invite">Discord</a></nav>
</header>
<div class="hero">
  <h1>$hero</h1>
  <p>$tagline</p>
  <a class="btn" href="$invite">Join our Discord</a><a class="btn ghost" href="#pricing">See prices</a>
</div>
<section id="pricing">
  <h2>Pricing</h2>
  <p class="lead">$difference</p>
  $products
</section>
<section id="how">
  <h2>How to buy</h2>
  <p class="lead">All purchases happen inside a private ticket on our Discord server.</p>
  <ol class="steps">$steps</ol>
  <div class="info">
    <div class="card"><h3>Payment methods</h3><ul>$payments</ul></div>
    <div class="card"><h3>Support hours</h3><p>$hours</p></div>
  </div>
  <div class="warn"><strong>Stay safe:</strong> staff will never ask you for payment or passwords in DMs. Payment details are only shared inside your ticket.</div>
</section>
<section id="faq">
  <h2>FAQ</h2>
  <p class="lead">Quick answers. Anything else? Open a ticket on Discord.</p>
  $faq
</section>
<section id="refund">
  <h2>Refund policy</h2>
  <p class="refund">$refund</p>
</section>
</div>
<footer>© $year $name · <a href="$invite">Discord</a></footer>
</body>
</html>
"""


def md_to_html(text: str) -> str:
    import html as _html
    t = _html.escape(text)
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"`(.+?)`", r"<code>\1</code>", t)
    return t.replace("\n", "<br>")


def write_website(cfg: dict, invite_url: str = "") -> Path:
    from string import Template
    import html as _html
    ctx = base_ctx(cfg)
    # Discord-style "#📥・downloads" / "@💎 Customer" read oddly on a web page: use plain names.
    for key in channel_spec(cfg):
        plain = channel_conf(cfg, key)["name"].split("・")[-1]
        ctx[f"ch_{key}"] = f"**#{plain}** on our Discord"
    for key in ROLE_ORDER:
        ctx[f"role_{key}"] = cfg["roles"][key]["name"].split(" ", 1)[-1]
    ctx["ch_pricing"] = "the Pricing section"
    p, store = cfg["product"], cfg["store"]
    name = p["name"]
    blocks = []
    for prod in products(cfg):
        cards = "".join(
            f'<div class="card"><div class="name">{md_to_html(pk["name"])}</div>'
            f'<div class="price">{md_to_html(str(pk["price"]))}</div>'
            f'<p>{md_to_html(pk.get("details", ""))}</p></div>' for pk in prod["packages"])
        desc = f"<p>{md_to_html(prod['description'])}</p>" if prod.get("description") else ""
        blocks.append(f'<div class="product"><h3>{md_to_html(prod["name"])}</h3>{desc}<div class="grid">{cards}</div></div>')
    faq = "".join(f"<details><summary>{md_to_html(fmt(f['name'], ctx))}</summary><div>{md_to_html(fmt(f['value'], ctx))}</div></details>"
                  for f in cfg["messages"]["faq"]["fields"])
    tagline = p.get("tagline") or ""
    tmpl_path = BASE / "website_template.html"
    tmpl = tmpl_path.read_text(encoding="utf-8") if tmpl_path.exists() else WEBSITE_TEMPLATE
    page = Template(tmpl).safe_substitute(
        name_upper=_html.escape(name.upper()),
        kicker=" · ".join(_html.escape(pr["name"].replace(name, "").strip() or pr["name"]).upper() for pr in products(cfg)),
        name=_html.escape(name),
        meta=_html.escape(tagline or name),
        color=p.get("color") or "#5865F2",
        logo=f"{_html.escape(name)}<span>.</span>",
        hero=f"<span>{_html.escape(name)}</span>",
        tagline=md_to_html(tagline),
        invite=_html.escape(invite_url or "#"),
        difference=md_to_html(store["package_difference"]),
        products="".join(blocks),
        steps="".join(f"<li>{md_to_html(fmt(s, ctx))}</li>" for s in store["how_to_buy"]),
        payments="".join(f"<li>{md_to_html(m)}</li>" for m in store["payment_methods"]),
        hours=md_to_html(store["support_hours"]),
        faq=faq,
        refund=md_to_html(store["refund_policy"]),
        year=dt.date.today().year,
    )
    out = BASE / "website" / "index.html"
    out.parent.mkdir(exist_ok=True)
    out.write_text(page, encoding="utf-8")
    import shutil
    for src, dst in (("design/emblem.svg", "logo.svg"), ("design/banner.png", "banner.png")):
        if (BASE / src).exists():
            shutil.copyfile(BASE / src, out.parent / dst)
    return out


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------
_lock_handle = None


def acquire_lock() -> bool:
    global _lock_handle
    f = open(LOCK_PATH, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return False
    _lock_handle = f
    return True


async def run_bot(token: str, args: argparse.Namespace) -> None:
    app_id = await preflight(token, load_config())
    for attempt in range(1, 4):
        bot = StoreBot(run_setup=args.setup, refresh=args.refresh, app_id=app_id)
        try:
            async with bot:
                await bot.start(token)
            return
        except discord.PrivilegedIntentsRequired:
            if attempt == 3:
                log.error("Privileged intent'ler hâlâ kapalı. Developer Portal > Bot > Privileged Gateway Intents "
                          "altında Server Members ve Message Content'i açıp tekrar başlat.")
                raise SystemExit(4)
            log.warning("Intent değişikliği henüz yayılmadı, 15 sn sonra tekrar deneniyor (%d/3)...", attempt)
            await asyncio.sleep(15)
        except discord.LoginFailure:
            log.error("Discord token'ı reddetti. Reset Token ile yenisini al ve .env'ye yaz.")
            raise SystemExit(2)


def main() -> None:
    ap = argparse.ArgumentParser(description="Store server bot")
    ap.add_argument("--setup", action="store_true", help="run setup after connecting")
    ap.add_argument("--refresh", action="store_true", help="with --setup: delete and re-send all panels")
    ap.add_argument("--preflight", action="store_true", help="check token, enable intents, print invite, exit")
    ap.add_argument("--selftest", action="store_true", help="offline checks")
    ap.add_argument("--verify", action="store_true", help="print live permission table")
    ap.add_argument("--website", action="store_true", help="regenerate website/index.html from config.json")
    ap.add_argument("--telegram-test", action="store_true", help="send a test message to Telegram")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    logging.getLogger("discord.http").setLevel(logging.WARNING)

    if args.selftest:
        raise SystemExit(asyncio.run(selftest()))
    if args.telegram_test:
        env = read_env()
        if not env.get("TELEGRAM_BOT_TOKEN"):
            print("TELEGRAM_BOT_TOKEN .env içinde yok.")
            raise SystemExit(1)
        ok = asyncio.run(notify_telegram(env, f"✅ {load_config()['product']['name']} bot: Telegram bildirimleri çalışıyor."))
        print("Telegram test mesajı:", "gönderildi" if ok else "GÖNDERİLEMEDİ (yukarıdaki uyarıya bak)")
        raise SystemExit(0 if ok else 1)
    if args.website:
        path = write_website(load_config(), load_data().get("invite_url", ""))
        print(f"Website written: {path}")
        return

    env = read_env()
    token = env.get("DISCORD_TOKEN", "")
    problem = token_problem(token)
    if problem:
        log.error(problem)
        raise SystemExit(2)
    if args.verify:
        raise SystemExit(asyncio.run(verify(token, env)))
    if args.preflight:
        asyncio.run(preflight(token, load_config()))
        return

    if not acquire_lock():
        other = PID_PATH.read_text().strip() if PID_PATH.exists() else "?"
        log.error("Bot zaten çalışıyor (PID %s). İki kopya aynı anda çalıştırılamaz.", other)
        raise SystemExit(3)
    PID_PATH.write_text(str(os.getpid()))
    log.info("Bot başlıyor (PID %s).", os.getpid())
    try:
        asyncio.run(run_bot(token, args))
    except KeyboardInterrupt:
        pass
    finally:
        try:
            PID_PATH.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
