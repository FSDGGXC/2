"""
AutoStore24Bot — SATU FILE, 11 kategori produk.

Pasang : pip install -U aiogram
Jalan  : python bot.py
Isi .env: BOT_TOKEN, DITZ_APIKEY, DIPAY_APIKEY, ADMIN_IDS (Telegram ID kamu).
Pengaturan lain (nama toko, untung, dll.) ada di bagian KONFIGURASI.
"""
import asyncio
import base64
import html
import json
import logging
import math
import os
import re
import sqlite3
import time
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup)


# ============================ KONFIGURASI ============================

def _load_env():
    p = Path(__file__).with_name(".env")
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DITZ_KEY = os.getenv("DITZ_APIKEY", "")
DIPAY_KEY = os.getenv("DIPAY_APIKEY", "")
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()}

STORE = "AutoStore 24 Jam"
MIN_DEP, MAX_DEP = 5000, 5_000_000
FEE_BY = "customer"            # biaya QRIS 0,7% ditanggung pembeli, saldo masuk utuh
OTP_TIMEOUT = 900              # detik: OTP tidak masuk -> otomatis batal + refund
MAIL_TIMEOUT = 1200            # sewa email kedaluwarsa 20 menit (sesuai dokumen)
DB_PATH = Path(__file__).with_name("store.db")
DITZ_BASE = "https://www.ditznesia.com/api/dev"
DIPAY_BASE = "https://www.dipayuk.com/api"

# Untung per kategori: (persen dari modal, minimal rupiah). Dipakai yang LEBIH BESAR,
# lalu harga dibulatkan ke atas per Rp100.
MARKUP = {"tp": (0.05, 500), "pd": (0.01, 300), "vc": (0.04, 500), "ap": (0.10, 2000),
          "bl": (0.00, 1500), "otp": (0.30, 300), "mail": (0.25, 300), "gmail": (0.15, 500),
          "smm": (0.15, 300), "tgw": (0.15, 1000), "shp": (0.15, 1000), "owa": (0.25, 300)}

# Efek animasi pesan (chat pribadi). Kalau ditolak Telegram, pesan tetap terkirim biasa.
FX = {"fire": "5104841245755180586", "up": "5107584321108051014", "down": "5104858069142078462",
      "heart": "5044134455711629726", "party": "5046509860389126442"}

log = logging.getLogger("bot")
PROV_SERVERS = {"2", "4", "5", "6", "7", "10"}      # server OTP yang memakai field provider
BULAN = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


# ============================ UTILITAS ============================

def rp(n):
    return "Rp" + f"{int(n):,}".replace(",", ".")


def esc(s):
    return html.escape(str(s))


def tgl(ts):
    t = time.localtime(ts or time.time())
    return f"{t.tm_mday} {BULAN[t.tm_mon - 1]} {t.tm_year}"


def fmt_data(v):
    if v is None:
        return "-"
    if isinstance(v, dict):
        return "\n".join(f"{k}: {x}" for k, x in v.items())
    if isinstance(v, list):
        return "\n".join(fmt_data(x) for x in v)
    return str(v)


def pick(d, *keys, default=None):
    if isinstance(d, dict):
        for k in keys:
            if d.get(k) not in (None, ""):
                return d[k]
    return default


def unwrap(d):
    if isinstance(d, dict) and isinstance(d.get("data"), dict):
        return {**d, **d["data"]}
    return d


def as_list(d, depth=0):
    if isinstance(d, list):
        return d
    if isinstance(d, dict) and depth < 2:
        for k in ("data", "products", "items", "result", "results", "list", "countries",
                  "services", "orders", "games", "offers", "accounts", "domains", "platforms"):
            v = d.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                r = as_list(v, depth + 1)
                if r:
                    return r
    return []


def to_int(v, default=0):
    if isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return int(v)
    s = re.sub(r"[^\d.,-]", "", str(v or ""))
    if re.fullmatch(r"-?\d{1,3}([.,]\d{3})+", s):
        s = re.sub(r"[.,]", "", s)
    try:
        return int(float(s.replace(",", ".")))
    except ValueError:
        return default


def to_float(v, default=0.0):
    if isinstance(v, bool):
        return default
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[^\d.,-]", "", str(v or ""))
    if re.fullmatch(r"-?\d{1,3}([.,]\d{3})+", s):
        s = re.sub(r"[.,]", "", s)
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return default


def norm_status(s):
    return str(s or "").strip().lower()


def jdump(data, limit=3500):
    if isinstance(data, dict):
        data = {k: (v[:2] if isinstance(v, list) else v) for k, v in data.items()}
    elif isinstance(data, list):
        data = data[:2]
    return esc(json.dumps(data, ensure_ascii=False, indent=1)[:limit])


SKIP = {"id", "order_id", "trx_id", "status", "detail", "error", "success", "price", "balance",
        "saldo", "created_at", "updated_at", "message", "failed", "errors"}


def dump_fields(res):
    """Ubah respons order jadi teks 'kunci: nilai' (untuk akun siap pakai)."""
    if not isinstance(res, dict):
        return fmt_data(res)
    lines = []
    for k, v in res.items():
        if k in SKIP or v in (None, ""):
            continue
        lines.append(f"{k}: {json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v}")
    return "\n".join(lines) or "-"


def instant_text(res):
    """Hasil order instan (Gmail / Shopee)."""
    lst = pick(res, "accounts", "data", "result", "list")
    if isinstance(lst, list) and lst:
        out = []
        for x in lst:
            out.append(" | ".join(f"{k}: {v}" for k, v in x.items()) if isinstance(x, dict) else str(x))
        return "\n".join(out)
    return dump_fields(res)


# ============================ API ============================

class ApiError(Exception):
    """Pesannya aman ditampilkan ke user (tanpa API key)."""


_session = None


def _sess():
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
    return _session


async def _get(base, key, path, params):
    q = {k: v for k, v in params.items() if v is not None}
    q["apikey"] = key
    try:
        async with _sess().get(base + path, params=q) as r:
            try:
                data = await r.json(content_type=None)
            except Exception:
                raise ApiError(f"Respons tidak valid (HTTP {r.status})")
            if r.status != 200:
                msg = None
                if isinstance(data, dict):
                    msg = data.get("detail") or data.get("error") or data.get("message")
                raise ApiError(str(msg or f"HTTP {r.status}"))
            return data
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise ApiError("Gagal terhubung ke server, coba lagi sebentar")


async def ditz(path, **p):
    return await _get(DITZ_BASE, DITZ_KEY, path, p)


async def dipay(path, **p):
    return await _get(DIPAY_BASE, DIPAY_KEY, path, p)


async def fetch_bytes(url):
    try:
        async with _sess().get(url) as r:
            r.raise_for_status()
            return await r.read()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise ApiError("Gagal mengunduh gambar")


# ============================ DATABASE (SQLite) ============================

_db = sqlite3.connect(str(DB_PATH), check_same_thread=False)
_db.row_factory = sqlite3.Row
_db.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT,
    balance INTEGER NOT NULL DEFAULT 0, created_at INTEGER);
CREATE TABLE IF NOT EXISTS deposits(id TEXT PRIMARY KEY, user_id INTEGER, amount INTEGER,
    total INTEGER, status TEXT, created_at INTEGER);
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
    cat TEXT, title TEXT, target TEXT, price INTEGER, cost INTEGER, ext_id TEXT,
    status TEXT, result TEXT, created_at INTEGER, meta TEXT);
""")


def _one(sql, a=()):
    return _db.execute(sql, a).fetchone()


def _all(sql, a=()):
    return _db.execute(sql, a).fetchall()


def _run(sql, a=()):
    c = _db.execute(sql, a)
    _db.commit()
    return c.rowcount, c.lastrowid


def touch_user(uid, username):
    _run("INSERT INTO users(id,username,created_at) VALUES(?,?,?) "
         "ON CONFLICT(id) DO UPDATE SET username=COALESCE(excluded.username, username)",
         (uid, username, int(time.time())))


def get_user(uid):
    return _one("SELECT * FROM users WHERE id=?", (uid,))


def balance(uid):
    r = _one("SELECT balance FROM users WHERE id=?", (uid,))
    return r["balance"] if r else 0


def credit(uid, amt):
    _run("UPDATE users SET balance=balance+? WHERE id=?", (amt, uid))


def debit(uid, amt):
    """Kurangi saldo hanya kalau cukup (atomik)."""
    rc, _ = _run("UPDATE users SET balance=balance-? WHERE id=? AND balance>=?", (amt, uid, amt))
    return rc == 1


def add_deposit(dep_id, uid, amount, total):
    _run("INSERT INTO deposits(id,user_id,amount,total,status,created_at) VALUES(?,?,?,?,?,?)",
         (dep_id, uid, amount, total, "pending", int(time.time())))


def pending_deposits():
    return _all("SELECT * FROM deposits WHERE status='pending'")


def close_deposit(dep_id, status):
    """pending -> status. True hanya SEKALI, supaya saldo tidak masuk dobel."""
    rc, _ = _run("UPDATE deposits SET status=? WHERE id=? AND status='pending'", (status, dep_id))
    return rc == 1


def add_order(uid, cat, title, target, price, cost, meta=None):
    _, oid = _run("INSERT INTO orders(user_id,cat,title,target,price,cost,status,created_at,meta) "
                  "VALUES(?,?,?,?,?,?,?,?,?)",
                  (uid, cat, title, target, price, cost, "pending", int(time.time()),
                   json.dumps(meta or {})))
    return oid


def set_order(oid, **f):
    _run(f"UPDATE orders SET {', '.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), oid))


def get_meta(o):
    try:
        return json.loads(o["meta"] or "{}")
    except (ValueError, TypeError):
        return {}


def set_meta(oid, **kw):
    o = get_order(oid)
    m = get_meta(o)
    m.update(kw)
    _run("UPDATE orders SET meta=? WHERE id=?", (json.dumps(m), oid))


def finish_order(oid, status, result=None, allowed=("pending", "processing")):
    """Tutup order sekali saja (idempotent)."""
    qs = ",".join("?" * len(allowed))
    rc, _ = _run(f"UPDATE orders SET status=?, result=COALESCE(?, result) "
                 f"WHERE id=? AND status IN ({qs})", (status, result, oid, *allowed))
    return rc == 1


def get_order(oid):
    return _one("SELECT * FROM orders WHERE id=?", (oid,))


def open_orders():
    return _all("SELECT * FROM orders WHERE status='processing'")


def user_orders(uid, limit=10):
    return _all("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT ?", (uid, limit))


def count_success(uid):
    return _one("SELECT COUNT(*) n FROM orders WHERE user_id=? AND status='success'", (uid,))["n"]


def recent_users(limit=8):
    return _all("SELECT * FROM users ORDER BY created_at DESC LIMIT ?", (limit,))


def stuck_orders(older_sec=1800, limit=8):
    return _all("SELECT * FROM orders WHERE status='processing' AND created_at<? ORDER BY id LIMIT ?",
                (int(time.time()) - older_sec, limit))


def stats():
    u = _one("SELECT COUNT(*) n, COALESCE(SUM(balance),0) b FROM users")
    o = _one("SELECT COUNT(*) n, COALESCE(SUM(price),0) s, COALESCE(SUM(price-cost),0) p "
             "FROM orders WHERE status='success'")
    return {"users": u["n"], "saldo_user": u["b"], "orders": o["n"], "omzet": o["s"], "untung": o["p"]}


# ============================ KATALOG PRODUK ============================

CATS = {"tp": ("🎮 Topup Game", "primary"), "pd": ("📱 Pulsa & Data", "success"),
        "ap": ("👑 Aplikasi Premium", "primary"), "vc": ("🎟 Voucher", "success"),
        "bl": ("🧾 Tagihan", "primary"), "otp": ("📞 Nomor OTP", "success"),
        "mail": ("📧 Email & Gmail", "primary"), "smm": ("📈 Suntik Sosmed", "success"),
        "tgw": ("✈️ Telegram & WA", "primary"), "shp": ("🛍 Shopee", "success"),
        "owa": ("💬 OTP WhatsApp", "primary")}
ENABLED = list(CATS)
_cache = {}
TTL = 900


def title(cat):
    return CATS[cat][0]


def sell_price(mk, cost):
    pct, flat = MARKUP.get(mk, (0.05, 500))
    price = cost + max(int(cost * pct), flat)
    return -(-price // 100) * 100


def _fields(v, default):
    if not v:
        return default
    if isinstance(v, str):
        v = [x.strip() for x in v.split(",")]
    out = []
    for x in v:
        name = pick(x, "name", "key", "field") if isinstance(x, dict) else x
        if name:
            out.append(str(name))
    return out or default


def mk_item(cat, name, group, cost, *, code="", fields=None, validate=False, call=None, poll=None,
            pricing="fixed", max_qty=1, mk=None, extra=None, qty_param=None, qty_gt1=False,
            instant=False, block="pre"):
    return {"code": str(code), "name": str(name), "group": str(group), "cost": cost,
            "price": sell_price(mk or cat, cost), "fields": fields or [], "validate": validate,
            "call": call or {}, "poll": poll or {}, "pricing": pricing, "max_qty": max_qty,
            "mk": mk or cat, "extra": extra or {}, "qty_param": qty_param, "qty_gt1": qty_gt1,
            "instant": instant, "block": block}


def _stock_ok(stock):
    return not (isinstance(stock, (int, float)) and not isinstance(stock, bool) and stock <= 0)


def _stock_txt(stock):
    return f" • stok {stock}" if isinstance(stock, (int, float)) and not isinstance(stock, bool) else ""


def _variants(r):
    """Satu layanan bisa punya beberapa varian harga/provider (server 2,4,5,6,7,10)."""
    subs = pick(r, "providers", "options", "prices", "offers", "variants", "pilihan")
    out = []
    if isinstance(subs, list) and subs:
        for s in subs:
            if isinstance(s, dict):
                c = to_int(pick(s, "price", "harga", "cost"))
                out.append((s, pick(s, "provider", "id", "code"), c))
            else:
                out.append(({}, s, to_int(s)))
    return out or [(r, pick(r, "provider"), to_int(pick(r, "price", "harga", "cost")))]


def _otp_items(server, country, rows):
    out = []
    for r in rows:
        code = pick(r, "code", "service", "produk", "id")
        base = str(pick(r, "name", "service_name", "title", "item", default=code))
        if code is None:
            continue
        for s, prov, cost in _variants(r):
            stock = pick(s, "stock", "stok", default=pick(r, "stock", "stok"))
            if cost <= 0 or not _stock_ok(stock):
                continue
            name = base
            label = pick(s, "label", "variant", "varian") if s is not r else None
            if label:
                name += f" • {label}"
            rate = pick(s, "rate_sms", default=pick(r, "rate_sms"))
            if rate is not None:
                name += f" • ✅{rate}%"
            params = {"server": server, "produk": str(code)}
            if server != "8":
                params["country"] = country
            if server in PROV_SERVERS:
                params["provider"] = prov if prov is not None else (cost if server == "4" else None)
            if server == "7":
                params["operator"] = "any"
            multi = server in ("1", "2", "3", "4", "5", "6", "7")
            out.append(mk_item(
                "otp", name, "OTP", cost, code=code, call={"path": "/order", "params": params},
                poll={"type": "otp", "timeout": OTP_TIMEOUT}, max_qty=5 if multi else 1,
                qty_param="total" if multi else None, qty_gt1=True, block="code",
                extra={"server": server, "op_step": server in ("1", "6"),
                       "react": server in ("1", "6", "7"), "rc": server == "8", "country": country}))
    return out


def _country_items(cat, rows, path, extra_params, block="code"):
    out = []
    for r in rows:
        on = pick(r, "on", "active", "enabled")
        code = pick(r, "country", "code", "id", "iso")
        cost = to_int(pick(r, "price", "harga", "cost"))
        stock = pick(r, "stock", "stok")
        if code is None or cost <= 0 or on is False or not _stock_ok(stock):
            continue
        nm = str(pick(r, "name", "country_name", "title", default=code)) + _stock_txt(stock)
        params = dict(extra_params)
        params["country"] = str(code)
        out.append(mk_item(cat, nm, "Negara", cost, code=code, call={"path": path, "params": params},
                           block=block))
    return out


async def smm_platforms():
    hit = _cache.get("smm-platforms")
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    d = await ditz("/smm-platforms")
    rows = as_list(d)
    if not rows and isinstance(d, dict) and d and all(isinstance(v, list) for v in d.values()):
        rows = [{"key": k, "types": v} for k, v in d.items()]
    out = []
    for r in rows:
        key = pick(r, "key", "platform", "id", "name")
        if key is None:
            continue
        types = []
        for t in (pick(r, "types") or []):
            tk = pick(t, "key", "type", "name", "id") if isinstance(t, dict) else t
            tn = pick(t, "name", "title", "label", default=tk) if isinstance(t, dict) else t
            if tk:
                types.append((str(tk), str(tn)))
        out.append((str(key), str(pick(r, "name", "title", "label", default=key)), types))
    _cache["smm-platforms"] = (time.time(), out)
    return out


async def _fetch(key):
    cat = key.split("-")[0]
    out = []
    if cat == "tp":
        games = as_list(await ditz("/tp-games"))
        need_zone = {str(pick(g, "name", "game", "title")): bool(pick(g, "need_zone", default=False))
                     for g in games}
        for r in as_list(await ditz("/tp-products")):
            game = str(pick(r, "game", "game_name", "brand", default="Game"))
            code = pick(r, "code", "id")
            cost = to_int(pick(r, "price", "harga", "cost"))
            if code is None or cost <= 0 or not _stock_ok(pick(r, "stock", "stok")):
                continue
            out.append(mk_item("tp", pick(r, "name", "item", "title", default=code), game, cost, code=code,
                               fields=["target", "zone"] if need_zone.get(game) else ["target"],
                               validate=bool(pick(r, "check_name", "validate", default=False)),
                               call={"path": "/tp-order", "params": {"code": str(code)}},
                               poll={"type": "tp"}))
    elif cat in ("pd", "ap", "bl", "vc"):
        default = ["target"] if cat in ("pd", "bl") else []
        for r in as_list(await ditz("/ap-products", k=cat)):
            code = pick(r, "code", "id")
            cost = to_int(pick(r, "price", "harga", "cost"))
            stock = pick(r, "stock", "stok")
            if code is None or cost <= 0 or not _stock_ok(stock):
                continue
            mq = to_int(pick(r, "max_qty"), 1) if cat == "ap" else 1
            out.append(mk_item(
                cat, pick(r, "name", "item", "title", default=code),
                pick(r, "product", "brand", "category", default="Lainnya"), cost, code=code,
                fields=_fields(pick(r, "fields"), default),
                validate=bool(pick(r, "validate", default=False)),
                call={"path": "/ap-order", "params": {"k": cat, "code": str(code)}},
                poll={"type": "ap", "k": cat}, max_qty=max(mq, 1),
                qty_param="qty" if cat == "ap" else None,
                pricing="bill" if cat == "bl" else "fixed",
                block="spoiler" if cat in ("ap", "vc") else "pre"))
    elif cat == "otp":
        _, server, country = key.split("-", 2)
        out = _otp_items(server, country, as_list(await ditz("/services", server=server,
                                                              country=None if server in ("8", "9") else country)))
        if server == "9":
            for i in out:
                i["call"] = {"path": "/order-multi", "params": {}}
                i["max_qty"], i["qty_param"] = 1, None
    elif cat == "mail":
        site = key.split("-", 1)[1]
        for r in as_list(await ditz("/mail-domains", site=site)):
            dom = pick(r, "domain", "name", "code")
            cost = to_int(pick(r, "price", "harga", "cost"))
            stock = pick(r, "stock", "stok")
            if dom is None or cost <= 0 or not _stock_ok(stock):
                continue
            out.append(mk_item("mail", f"{dom}{_stock_txt(stock)}", "Domain", cost, code=dom,
                               call={"path": "/mail-rent", "params": {"site": site, "domain": str(dom)}},
                               poll={"type": "otp", "timeout": MAIL_TIMEOUT}, block="code",
                               extra={"mail": True}))
    elif cat == "gmail":
        d = await ditz("/gmail-stock")
        rows = as_list(d) or ([d] if isinstance(d, dict) else [])
        for r in rows:
            cost = to_int(pick(r, "price", "harga", "cost"))
            stock = pick(r, "stock", "stok")
            if cost <= 0 or not _stock_ok(stock):
                continue
            mq = to_int(pick(r, "max_qty"), 10) or 10
            out.append(mk_item("gmail", f"Akun Gmail Siap Pakai{_stock_txt(stock)}", "Gmail", cost,
                               code="gmail", call={"path": "/gmail-order", "params": {}}, max_qty=min(mq, 10),
                               qty_param="qty", instant=True, block="spoiler", extra={"gmail": True}))
    elif cat == "smm":
        _, platform, typ = key.split("-", 2)
        for r in as_list(await ditz("/smm-services", platform=platform, type=typ)):
            sid = pick(r, "service_id", "id")
            per = to_float(pick(r, "per_1000", "per1000", "rate", "price"))
            if sid is None or per <= 0:
                continue
            mn, mx = to_int(pick(r, "min", "min_qty"), 1), to_int(pick(r, "max", "max_qty"), 1000000)
            custom = bool(pick(r, "is_custom", default=False))
            it = mk_item("smm", pick(r, "name", "service", "title", default=sid), "Layanan", math.ceil(per),
                         code=sid, fields=["target", "comments" if custom else "quantity"], pricing="per1000",
                         call={"path": "/smm-order", "params": {"service_id": str(sid)}},
                         poll={"type": "smm"}, block="pre",
                         extra={"min": mn, "max": mx, "custom": custom, "suffix": "/1K", "per": per})
            out.append(it)
    elif cat == "tgw":
        app = key.split("-", 1)[1]
        out = _country_items("tgw", as_list(await ditz("/tg-countries", app=app)), "/tg-buy", {"app": app})
        for i in out:
            i["poll"] = {"type": "otp", "timeout": OTP_TIMEOUT}
            i["extra"] = {"tgw": True}
    elif cat == "shp":
        out = _country_items("shp", as_list(await ditz("/shopee-countries")), "/shopee-buy", {}, block="spoiler")
        for i in out:
            i["instant"], i["extra"] = True, {"shopee": True}
    elif cat == "owa":
        for r in as_list(await ditz("/otpwa-services")):
            sid = pick(r, "service_id", "id")
            app = str(pick(r, "app_name", "name", "title", default=sid))
            free = bool(pick(r, "free_name", default=False))
            for o in (pick(r, "offers") or []):
                price = to_int(pick(o, "price", "harga") if isinstance(o, dict) else o)
                stock = pick(o, "stock", "stok") if isinstance(o, dict) else None
                if sid is None or price <= 0 or not _stock_ok(stock):
                    continue
                out.append(mk_item("owa", f"{app}{_stock_txt(stock)}", app, price, code=sid,
                                   fields=["app_name"] if free else [],
                                   call={"path": "/otpwa-buy", "params": {"service_id": str(sid), "price": price}},
                                   poll={"type": "owa"}, block="code", extra={"owa": True}))
    return [i for i in out if i]


async def load(key):
    """key: tp|pd|ap|vc|bl|gmail|shp|owa | otp-<server>-<negara> | mail-<situs> | smm-<platform>-<tipe> | tgw-<app>."""
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    items = await _fetch(key)
    items.sort(key=lambda i: (i["group"].lower(), i["cost"]))
    _cache[key] = (time.time(), items)
    return items


def groups(items):
    seen = {}
    for i in items:
        seen[i["group"]] = seen.get(i["group"], 0) + 1
    return list(seen.items())


async def countries(server):
    hit = _cache.get("ctr" + server)
    if hit and time.time() - hit[0] < TTL:
        return hit[1]
    out = []
    try:
        rows = as_list(await ditz("/countries", server=server))
    except ApiError:
        if server != "7":
            raise
        rows = [{"id": "6", "name": "Indonesia"}]     # contoh dokumen server 7 memakai country 6
    for r in rows:
        code = pick(r, "id", "code", "country", "iso")
        if code is not None:
            out.append((str(code), str(pick(r, "name", "country_name", "title", default=code))))
    out.sort(key=lambda x: x[1].lower())
    _cache["ctr" + server] = (time.time(), out)
    return out


def quote(d):
    """(modal, harga jual) total untuk draft pesanan."""
    unit, mode = d["cost"], d.get("pricing", "fixed")
    qty = int(d.get("qty", 1))
    if mode == "per1000":
        n = to_int(d["vals"].get("quantity"))
        cost = math.ceil(d["extra"].get("per", unit) * n / 1000)
    elif mode == "bill":
        cost = unit + to_int(d.get("amount"))
    else:
        cost = unit * qty
    return cost, sell_price(d["mk"], cost)


# ============================ TAMPILAN: TOMBOL ============================
# style: "primary" (biru), "success" (hijau), "danger" (merah). Tanpa emoji premium.

BTN_KATALOG, BTN_SALDO, BTN_DEPOSIT = "🛍 Katalog Produk", "💰 Saldo", "➕ Deposit"
BTN_RIWAYAT, BTN_BANTUAN, BTN_BATAL = "📜 Riwayat", "ℹ️ Bantuan", "❌ Batal"
BTN_ADMIN = "🛠 Panel Admin"
PER_PAGE = 8


def kbtn(text, style=None):
    return KeyboardButton(text=text, style=style) if style else KeyboardButton(text=text)


def ibtn(text, data, style=None):
    if style:
        return InlineKeyboardButton(text=text, callback_data=data, style=style)
    return InlineKeyboardButton(text=text, callback_data=data)


def ikb(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def main_menu(uid=None):
    rows = [[kbtn(BTN_KATALOG, "primary")],
            [kbtn(BTN_SALDO, "success"), kbtn(BTN_DEPOSIT, "success")],
            [kbtn(BTN_RIWAYAT, "primary"), kbtn(BTN_BANTUAN, "primary")]]
    if uid in ADMIN_IDS:
        rows.append([kbtn(BTN_ADMIN, "danger")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True, input_field_placeholder="Pilih menu 👇")


def input_kb(placeholder):
    """Saat menunggu ketikan: tombol Batal merah + placeholder di kolom ketik."""
    return ReplyKeyboardMarkup(keyboard=[[kbtn(BTN_BATAL, "danger")]], resize_keyboard=True,
                               input_field_placeholder=placeholder)


def catalog_kb():
    rows, cur = [], []
    for c in ENABLED:
        cur.append(ibtn(*[CATS[c][0], f"cat:{c}", CATS[c][1]]))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    if cur:
        rows.append(cur)
    rows.append([ibtn("➕ Deposit Saldo", "dep:menu", "success")])
    return ikb(rows)


def deposit_kb():
    return ikb([[ibtn(rp(10000), "dep:10000", "primary"), ibtn(rp(20000), "dep:20000", "primary")],
                [ibtn(rp(50000), "dep:50000", "success"), ibtn(rp(100000), "dep:100000", "success")],
                [ibtn("✏️ Nominal lain", "dep:custom")]])


def pager(rows, page, cb_item, cb_page, back=None, style="primary", extra=None):
    pages = max(1, -(-len(rows) // PER_PAGE))
    page = max(0, min(page, pages - 1))
    kb = [[ibtn(label[:60], cb_item(val), style)] for label, val in rows[page * PER_PAGE:(page + 1) * PER_PAGE]]
    nav = []
    if page > 0:
        nav.append(ibtn("⬅️", cb_page(page - 1)))
    nav.append(ibtn(f"{page + 1}/{pages}", "noop"))
    if page + 1 < pages:
        nav.append(ibtn("➡️", cb_page(page + 1)))
    kb.append(nav)
    for r in (extra or []):
        kb.append(r)
    if back:
        kb.append([ibtn("🔙 Kembali", back, "danger")])
    return ikb(kb)


# ============================ TAMPILAN: PESAN PREMIUM ============================

router = Router()
ADMIN = F.from_user.id.in_(ADMIN_IDS)
DIV = "<code>━━━━━━━━━━━━━━━━━━</code>"
ICON = {"success": "✅", "processing": "⏳", "pending": "⏳", "refunded": "↩️", "failed": "❌"}
SUCCESS = {"success", "berhasil", "sukses", "completed", "done"}
FAILED = {"refunded", "failed", "gagal", "canceled", "cancelled", "cancel", "batal", "expired", "error"}
SERVERS = {"1": "Operator pilihan", "2": "Varian provider", "3": "Praktis", "4": "Bebas batal",
           "5": "Varian harga", "6": "Harga + operator", "7": "Varian harga", "8": "WA siap pakai",
           "9": "Multi layanan", "10": "Rate sukses"}
SITES = ["tiktok.com", "instagram.com", "facebook.com", "google.com", "x.com", "shopee.co.id"]
EXAMPLE = {"pd": "081234567890", "tp": "12345678", "ap": "nama@email.com", "bl": "14234567890",
           "smm": "https://instagram.com/akunmu", "owa": "Nama aplikasi"}
_busy = set()
_multi = {}


class Buy(StatesGroup):
    field = State()
    confirm = State()


class Dep(StatesGroup):
    amount = State()


class MailS(StatesGroup):
    site = State()


class Fav(StatesGroup):
    phone = State()
    name = State()


class Cmp(StatesGroup):
    msg = State()


class AdminS(StatesGroup):
    fill = State()
    uid = State()
    amt = State()


def head(icon, text, sub=None):
    h = f"✦ {icon} <b>{esc(text)}</b> ✦"
    if sub:
        h += f"\n<i>{esc(sub)}</i>"
    return h + "\n" + DIV + "\n"


def receipt(title_, rows):
    w = max((len(k) for k, _ in rows), default=0)
    lines = [f"┏━ {title_} ━━━━━━━━"]
    for k, v in rows:
        lines.append(f"┃ {k.ljust(w)} : {str(v)}".replace("\n", " "))
    lines.append("┗━━━━━━━━━━━━━━━━━━")
    return '<pre><code class="language-text">' + esc("\n".join(lines)) + "</code></pre>"


def block(kind, text):
    t = esc(text)
    if kind == "code":
        return f"<code>{t}</code>"
    if kind == "spoiler":
        return f"<tg-spoiler>{t}</tg-spoiler>\n<i>👆 Ketuk untuk membuka</i>"
    return f'<pre><code class="language-text">{t}</code></pre>'


async def say(bot, chat, text, fx=None, **kw):
    """Kirim pesan baru (bisa dengan efek animasi). Efek ditolak -> kirim tanpa efek."""
    try:
        return await bot.send_message(chat, text, message_effect_id=FX.get(fx), **kw)
    except (TelegramBadRequest, TypeError):
        try:
            return await bot.send_message(chat, text, **kw)
        except Exception:
            log.warning("gagal kirim pesan ke %s", chat)
    except Exception:
        log.warning("gagal kirim pesan ke %s", chat)
    return None


async def render(t, text, kb=None):
    if isinstance(t, CallbackQuery):
        try:
            await t.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            pass
        await t.answer()
    else:
        await t.answer(text, reply_markup=kb)


# ============================ STATUS & HASIL ============================

def eval_ap(res):
    st = norm_status(pick(res, "status", "state"))
    if st in SUCCESS:
        text = fmt_data(pick(res, "data", "sn"))
        note = pick(res, "note", "message")
        if note:
            text += "\n" + fmt_data(note)
        return "success", text
    if st in FAILED:
        return "failed", fmt_data(pick(res, "message", "note", "detail", default=st))
    return "wait", None


def eval_otp(res, last=None):
    st = norm_status(pick(res, "status", "state"))
    otp = pick(res, "otp", "sms", "code")
    if otp and str(otp).strip().lower() not in ("waiting", "pending", "null", "none"):
        text = fmt_data(otp)
        if text != last:
            return "success", text
        return "wait", None
    if st in FAILED:
        return "failed", fmt_data(pick(res, "message", "note", "detail", default=st))
    return "wait", None


def eval_smm(res):
    st = norm_status(pick(res, "status", "state"))
    if st == "completed":
        return "success", "Pesanan selesai diproses ✔️"
    if st == "partial":
        return "success", "Sebagian terkirim (partial). Hubungi admin untuk penyesuaian selisih."
    if st in ("canceled", "cancelled", "failed", "refunded"):
        return "failed", fmt_data(pick(res, "message", "note", "detail", default=st))
    return "wait", None


def after_buttons(o):
    """Tombol aksi setelah pesanan berhasil (resend, beli ulang, kode baru, komplain)."""
    m = get_meta(o)
    ex, rows, oid = m.get("extra", {}), [], o["id"]
    if o["cat"] == "otp":
        rows.append([ibtn("🔁 Kirim ulang SMS", f"rs:{oid}", "primary")])
        if ex.get("react"):
            rows.append([ibtn("🔄 Beli ulang nomor ini", f"ra:{oid}", "success")])
    elif ex.get("owa"):
        rows.append([ibtn("🔁 Kode baru", f"owc:{oid}", "primary"), ibtn("✅ Sudah dipakai", f"owf:{oid}", "success")])
    elif ex.get("shopee"):
        rows.append([ibtn("📩 Ambil kode login", f"shc:{oid}", "primary"), ibtn("🆘 Komplain", f"shx:{oid}", "danger")])
    return ikb(rows) if rows else None


async def finalize(bot, o, kind, text):
    """Selesaikan order sekali saja: kirim hasil, atau refund saldo."""
    uid = o["user_id"]
    if kind == "success":
        if not finish_order(o["id"], "success", text):
            return
        o = get_order(o["id"])
        m = get_meta(o)
        await say(bot, uid,
                  f"✅ <b>PESANAN BERHASIL</b>\n{DIV}\n"
                  + receipt("STRUK", [("No", f"#{o['id']}"), ("Produk", o["title"]),
                                      ("Tujuan", o["target"]), ("Harga", rp(o["price"]))])
                  + f"<u>Hasil:</u>\n{block(m.get('block', 'pre'), text)}\n\n"
                    "<i>Terima kasih sudah berbelanja 🙏</i>", "party", reply_markup=after_buttons(o))
    else:
        if not finish_order(o["id"], "refunded", text):
            return
        credit(uid, o["price"])
        await say(bot, uid,
                  f"↩️ <b>PESANAN DIBATALKAN</b> <code>#{o['id']}</code>\n{DIV}\n"
                  f"<blockquote expandable>{esc(text)}</blockquote>\n"
                  f"💰 <s>Pembayaran</s> dikembalikan ke saldo: <b>{rp(o['price'])}</b>", "down")


def rewatch(oid, last):
    """Pantau lagi order yang sudah sukses (resend / kode baru) selama 5 menit."""
    set_order(oid, status="processing")
    set_meta(oid, last=last, rw_at=int(time.time()))


async def poll_cancel(bot, o, auto=False):
    """Batalkan order tipe OTP / email / Telegram-WA. None = sukses, selain itu pesan error."""
    try:
        await ditz("/cancel", id=o["ext_id"])
    except ApiError as e:
        return str(e)
    await finalize(bot, o, "failed", "OTP tidak masuk dalam batas waktu." if auto else "Dibatalkan oleh kamu.")
    return None


async def owa_cancel(bot, o, reason, auto=False):
    try:
        await ditz("/otpwa-cancel", id=o["ext_id"], reason=reason)
    except ApiError as e:
        return str(e)
    await finalize(bot, o, "failed", "Dibatalkan." if not auto else "Kode tidak masuk dalam batas waktu.")
    return None


async def check_order(bot, o):
    m = get_meta(o)
    p = m.get("poll") or {}
    t, ext = p.get("type"), o["ext_id"]
    if not t or not ext:
        return
    last, rw = m.get("last"), m.get("rw_at")
    age = time.time() - o["created_at"]
    if t == "tp":
        rows = as_list(await ditz("/tp-orders", limit=30))
        res = next((r for r in rows if str(pick(r, "id", "order_id")) == ext), None)
        kind, text = eval_ap(res) if res is not None else ("wait", None)
    elif t == "ap":
        kind, text = eval_ap(unwrap(await ditz("/ap-status", k=p["k"], id=ext)))
    elif t == "smm":
        rows = as_list(await ditz("/smm-orders", limit=50))
        res = next((r for r in rows if str(pick(r, "id", "order_id", "service_order_id")) == ext), None)
        kind, text = eval_smm(res) if res is not None else ("wait", None)
    elif t == "otp":
        kind, text = eval_otp(unwrap(await ditz("/status", id=ext)), last)
    elif t == "owa":
        rows = as_list(await ditz("/otpwa-orders"))
        res = next((r for r in rows if str(pick(r, "id", "order_id")) == ext), None)
        if res is None:
            return
        number = pick(res, "number", "phone", "nomor")
        if number and not m.get("num_sent"):
            set_meta(o["id"], num_sent=True)
            set_order(o["id"], target=str(number))
            await say(bot, o["user_id"],
                      f"📱 <b>NOMOR SIAP</b> <code>#{o['id']}</code>\n{DIV}\n"
                      f"<blockquote>📦 {esc(o['title'])}\n📱 <code>{esc(number)}</code></blockquote>\n"
                      "<blockquote>1️⃣ Masukkan nomor di aplikasi tujuan\n"
                      "2️⃣ Setelah aplikasi mengirim kode lewat WhatsApp, tekan <b>Minta kode</b></blockquote>",
                      "up", reply_markup=ikb([[ibtn("📩 Minta kode", f"owc:{o['id']}", "success")],
                                              [ibtn("❌ Batalkan", f"owx:{o['id']}", "danger")]]))
        code = pick(res, "code", "otp")
        if code and fmt_data(code) != last:
            kind, text = "success", fmt_data(code)
        elif norm_status(pick(res, "status")) in FAILED:
            kind, text = "failed", fmt_data(pick(res, "message", "note", default="Dibatalkan"))
        else:
            kind, text = "wait", None
            if age > 1800 and not rw:
                await owa_cancel(bot, o, "changed_mind", auto=True)
                return
    else:
        return
    if kind != "wait":
        await finalize(bot, o, kind, text)
        return
    if rw and time.time() - rw > 300:                  # resend / kode baru tidak datang: kembali ke 'berhasil'
        set_order(o["id"], status="success")
        set_meta(o["id"], rw_at=None)
        return
    if t == "otp" and not rw and age > p.get("timeout", OTP_TIMEOUT):
        await poll_cancel(bot, o, auto=True)


async def poll_orders(bot):
    while True:
        try:
            for o in open_orders():
                try:
                    await check_order(bot, o)
                except ApiError:
                    pass
                except Exception:
                    log.exception("cek order %s", o["id"])
        except Exception:
            log.exception("poll_orders")
        await asyncio.sleep(8)


# ============================ MENU UTAMA ============================

def welcome_text(uid, first_name):
    u = get_user(uid)
    return (f"✦ <b>{esc(STORE.upper())}</b> ✦\n<i>Toko digital otomatis • buka 24 jam</i>\n{DIV}\n"
            f"👋 Halo, <b>{esc(first_name)}</b>\n"
            "<blockquote>"
            f"💎 Saldo       <b>{rp(balance(uid))}</b>\n"
            f"🛍 Transaksi   <b>{count_success(uid)}</b> sukses\n"
            f"📅 Member      sejak <b>{tgl(u['created_at'] if u else None)}</b></blockquote>\n"
            "<blockquote>⚡ Proses otomatis 24 jam\n🔒 Gagal = <b>refund otomatis</b>\n💳 Isi saldo via <b>QRIS</b></blockquote>\n"
            "<blockquote expandable><b>📖 Cara order</b>\n1️⃣ Deposit saldo lewat <b>➕ Deposit</b>\n"
            "2️⃣ Buka <b>🛍 Katalog Produk</b>, pilih layanan\n3️⃣ Bayar pakai saldo, hasil dikirim otomatis</blockquote>\n"
            "<tg-spoiler>🎁 Tips: simpan nomor pesanan (#id) bila ada kendala</tg-spoiler>\n\n"
            "<i>Pilih menu di bawah 👇</i>")


@router.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    touch_user(m.from_user.id, m.from_user.username)
    await say(m.bot, m.chat.id, welcome_text(m.from_user.id, m.from_user.first_name), "fire",
              reply_markup=main_menu(m.from_user.id))


@router.message(F.text == BTN_BATAL)
async def cmd_batal(m: Message, state: FSMContext):
    await state.clear()
    _multi.pop(m.from_user.id, None)
    await m.answer("<s>Input</s> dibatalkan ✔️\n<i>Kembali ke menu utama 👇</i>", reply_markup=main_menu(m.from_user.id))


@router.message(F.text == BTN_KATALOG)
@router.message(Command("menu"))
async def menu_katalog(m: Message, state: FSMContext):
    await state.clear()
    touch_user(m.from_user.id, m.from_user.username)
    await m.answer(head("🛍", "KATALOG PRODUK", f"{len(ENABLED)} kategori layanan digital")
                   + "<blockquote>⚡ Proses otomatis 24 jam\n🔒 Gagal = refund otomatis\n💎 Bayar pakai saldo</blockquote>\n"
                     "<i>Pilih kategori 👇</i>", reply_markup=catalog_kb())


@router.message(F.text == BTN_SALDO)
async def menu_saldo(m: Message, state: FSMContext):
    await state.clear()
    touch_user(m.from_user.id, m.from_user.username)
    await m.answer(head("💎", "SALDO KAMU")
                   + f"<blockquote><b>{rp(balance(m.from_user.id))}</b></blockquote>\n"
                     "<i>Isi saldo dengan memilih nominal 👇</i>", reply_markup=deposit_kb())


@router.message(F.text == BTN_DEPOSIT)
@router.message(Command("deposit"))
async def menu_deposit(m: Message, state: FSMContext):
    await state.clear()
    touch_user(m.from_user.id, m.from_user.username)
    await m.answer(head("➕", "DEPOSIT SALDO", "Bayar via QRIS")
                   + f"<blockquote>💳 Semua e-wallet &amp; m-banking\n📉 Minimal <b>{rp(MIN_DEP)}</b></blockquote>\n"
                     "<i>Pilih nominal 👇</i>", reply_markup=deposit_kb())


@router.message(F.text == BTN_RIWAYAT)
async def menu_riwayat(m: Message, state: FSMContext):
    await state.clear()
    rows = user_orders(m.from_user.id, 10)
    if not rows:
        await m.answer(head("📜", "RIWAYAT") + "<blockquote>Belum ada transaksi.</blockquote>")
        return
    lines = [f"{ICON.get(o['status'], '•')} <code>#{o['id']}</code> {esc(o['title'])} — <b>{rp(o['price'])}</b>"
             for o in rows]
    await m.answer(head("📜", "RIWAYAT", "10 transaksi terakhir")
                   + "<blockquote expandable>" + "\n".join(lines) + "</blockquote>\n"
                   "<i>Ketuk kotak untuk membuka daftar lengkap.</i>")


@router.message(F.text == BTN_BANTUAN)
async def menu_bantuan(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(
        head("ℹ️", "BANTUAN", STORE)
        + "<blockquote>1️⃣ Deposit saldo lewat <b>➕ Deposit</b> (QRIS)\n"
          "2️⃣ Buka <b>🛍 Katalog Produk</b>, pilih layanan, isi data\n"
          "3️⃣ Bayar pakai saldo, hasil dikirim otomatis</blockquote>\n"
          "<blockquote expandable><b>❓ Pertanyaan umum</b>\n"
          "• <b>Pesanan gagal?</b> Saldo otomatis dikembalikan.\n"
          "• <b>OTP tidak masuk?</b> Batalkan setelah 2 menit (Server 4: kapan saja), saldo kembali.\n"
          "• <b>Akun Gmail?</b> Tidak bisa dibatalkan &amp; tanpa komplain.\n"
          "• <b>Cek status?</b> Buka menu <b>📜 Riwayat</b>.</blockquote>\n"
          "<b>Format data tujuan:</b>\n"
          '<pre><code class="language-text">Pulsa/Data : 081234567890\n'
          "Topup Game : ID Game + Zone/Server\n"
          "Premium    : email akun\n"
          'Sosmed     : link / username</code></pre>\n'
          "<i>Kendala? Hubungi admin dan sertakan nomor pesanan</i> <code>#id</code>")


# ============================ ADMIN (SEMUA LEWAT TOMBOL) ============================

API_CHECKS = [
    ("🎮 Produk Topup", "/tp-products", {}), ("🎮 Daftar Game", "/tp-games", {}),
    ("📱 Pulsa & Data", "/ap-products", {"k": "pd"}), ("👑 Aplikasi Premium", "/ap-products", {"k": "ap"}),
    ("🎟 Voucher", "/ap-products", {"k": "vc"}), ("🧾 Tagihan", "/ap-products", {"k": "bl"}),
    ("📞 OTP Negara (S1)", "/countries", {"server": "1"}),
    ("📞 OTP Layanan (S1)", "/services", {"server": "1", "country": "6"}),
    ("📧 Domain Email", "/mail-domains", {"site": "tiktok.com"}), ("📮 Stok Gmail", "/gmail-stock", {}),
    ("📈 Platform Sosmed", "/smm-platforms", {}), ("✈️ Telegram Siap Pakai", "/tg-countries", {"app": "telegram"}),
    ("🛍 Shopee", "/shopee-countries", {}), ("💬 OTP WhatsApp", "/otpwa-services", {}),
    ("⭐ Favorit Pulsa", "/pd-favorites", {}), ("📌 Tagihan Tersimpan", "/bl-saved", {}),
]
BACK_ROW = [ibtn("🔙 Panel Admin", "adm:home", "danger")]


def panel_text():
    s = stats()
    run = _one("SELECT COUNT(*) n FROM orders WHERE status='processing'")["n"]
    return (head("🛠", "PANEL ADMIN", STORE)
            + '<pre><code class="language-yaml">'
              f"user           : {s['users']}\n"
              f"saldo_user     : {rp(s['saldo_user'])}\n"
              f"order_sukses   : {s['orders']}\n"
              f"omzet          : {rp(s['omzet'])}\n"
              f"untung         : {rp(s['untung'])}\n"
              f"sedang_diproses: {run}\n"
              f"deposit_tunggu : {len(pending_deposits())}"
              "</code></pre>\n<i>Semua pengaturan lewat tombol di bawah 👇</i>")


def admin_kb():
    return ikb([[ibtn("📊 Segarkan Statistik", "adm:stats", "primary"), ibtn("💼 Modal Ditznesia", "adm:modal", "primary")],
                [ibtn("➕ Isi Modal", "adm:fill", "success"), ibtn("🏦 Dipay", "adm:dipay", "primary")],
                [ibtn("👥 Ubah Saldo User", "adm:users", "success"), ibtn("🧾 Order Tertahan", "adm:stuck", "danger")],
                [ibtn("🔍 Cek Respons API", "adm:api", "primary")],
                [ibtn("✖️ Tutup", "adm:close", "danger")]])


def user_card(uid):
    u = get_user(uid)
    if not u:
        return None
    return (head("👤", "USER", f"ID {uid}")
            + receipt("AKUN", [("Username", "@" + u["username"] if u["username"] else "-"), ("Saldo", rp(u["balance"])),
                               ("Transaksi", f"{count_success(uid)} sukses"), ("Gabung", tgl(u["created_at"]))]))


def user_kb(uid):
    return ikb([[ibtn("➕ 10.000", f"adm:bal:{uid}:10000", "success"), ibtn("➕ 50.000", f"adm:bal:{uid}:50000", "success"),
                 ibtn("➕ 100.000", f"adm:bal:{uid}:100000", "success")],
                [ibtn("➖ 10.000", f"adm:bal:{uid}:-10000", "danger"), ibtn("➖ 50.000", f"adm:bal:{uid}:-50000", "danger")],
                [ibtn("✏️ Jumlah lain", f"adm:balc:{uid}")],
                [ibtn("🔙 Daftar User", "adm:users", "danger")]])


@router.message(F.text == BTN_ADMIN, ADMIN)
@router.message(Command("admin"), ADMIN)
async def open_admin(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(panel_text(), reply_markup=admin_kb())


async def adm_users(c):
    kb = [[ibtn((("@" + r["username"]) if r["username"] else str(r["id"])) + f" • {rp(r['balance'])}"[:60],
                f"adm:u:{r['id']}", "primary")] for r in recent_users(8)]
    kb += [[ibtn("🔎 Cari berdasarkan ID", "adm:find", "success")], BACK_ROW]
    await render(c, head("👥", "UBAH SALDO USER", "8 user terbaru")
                 + "<blockquote>Pilih user, atau cari dengan ID Telegram.</blockquote>", ikb(kb))


async def adm_stuck(c):
    rows = stuck_orders(1800, 8)
    if not rows:
        await render(c, head("🧾", "ORDER TERTAHAN", "Diproses lebih dari 30 menit")
                     + "<blockquote>Tidak ada pesanan tertahan 🎉</blockquote>", ikb([BACK_ROW]))
        return
    lines = [f"<code>#{o['id']}</code> {esc(o['title'])} • {rp(o['price'])} • {int((time.time() - o['created_at']) / 60)} mnt"
             f" • uid <code>{o['user_id']}</code>" for o in rows]
    kb = [[ibtn(f"↩️ Refund #{o['id']}", f"adm:rf:{o['id']}", "danger")] for o in rows] + [BACK_ROW]
    await render(c, head("🧾", "ORDER TERTAHAN", "Diproses lebih dari 30 menit")
                 + "<blockquote expandable>" + "\n".join(lines) + "</blockquote>\n"
                   "<i>Refund = saldo user dikembalikan. Pastikan pesanan memang gagal.</i>", ikb(kb))


async def admin_fill(bot, chat_id, n):
    try:
        r = unwrap(await ditz("/deposit/create", nominal=n))
    except ApiError as e:
        await say(bot, chat_id, f"❌ <b>Gagal membuat tagihan</b>\n<blockquote>{esc(e)}</blockquote>", "down")
        return
    dep = pick(r, "id", "deposit_id", "invoice_id", "trx_id")
    cap = head("💼", "ISI MODAL DITZNESIA", rp(n)) + f'<pre><code class="language-json">{jdump(r, 500)}</code></pre>'
    kb = ikb([[ibtn("🔄 Cek status", f"adm:dst:{dep}", "primary"), ibtn("🗑 Batalkan", f"adm:dcx:{dep}", "danger")],
              BACK_ROW]) if dep else ikb([BACK_ROW])
    img = pick(r, "qris_image", "qris", "qr", "image", "qr_url")
    try:
        img = str(img)
        raw = await fetch_bytes(img) if img.startswith("http") else base64.b64decode(
            img.split(",", 1)[1] if img.startswith("data:") else img)
        await bot.send_photo(chat_id, BufferedInputFile(raw, filename="qris.png"), caption=cap[:1000], reply_markup=kb)
    except Exception:
        await say(bot, chat_id, cap, reply_markup=kb)


@router.callback_query(F.data.startswith("adm:"), ADMIN)
async def adm_cb(c: CallbackQuery, state: FSMContext):
    parts = c.data.split(":")
    act = parts[1]
    if act in ("home", "stats"):
        await state.clear()
        await render(c, panel_text(), admin_kb())
    elif act == "close":
        await c.answer()
        try:
            await c.message.delete()
        except TelegramBadRequest:
            pass
    elif act == "modal":
        try:
            data = await ditz("/profile")
        except ApiError as e:
            await c.answer(str(e)[:190], show_alert=True)
            return
        await render(c, head("💼", "MODAL DITZNESIA", "Saldo reseller")
                     + f'<pre><code class="language-json">{jdump(data)}</code></pre>',
                     ikb([[ibtn("🔄 Segarkan", "adm:modal", "primary"), ibtn("➕ Isi Modal", "adm:fill", "success")], BACK_ROW]))
    elif act == "fill":
        await render(c, head("➕", "ISI MODAL DITZNESIA", "Bayar via QRIS")
                     + "<blockquote>Isi saldo akun Ditznesia (modal belanja bot). Pilih nominal 👇</blockquote>",
                     ikb([[ibtn(rp(20000), "adm:fillgo:20000", "primary"), ibtn(rp(50000), "adm:fillgo:50000", "primary")],
                          [ibtn(rp(100000), "adm:fillgo:100000", "success"), ibtn(rp(200000), "adm:fillgo:200000", "success")],
                          [ibtn("✏️ Nominal lain", "adm:fillc")], [ibtn("📜 Riwayat isi modal", "adm:dh", "primary")], BACK_ROW]))
    elif act == "fillgo":
        await c.answer()
        await admin_fill(c.bot, c.message.chat.id, int(parts[2]))
    elif act == "fillc":
        await state.set_state(AdminS.fill)
        await c.answer()
        await c.message.answer(head("✏️", "NOMINAL ISI MODAL") + "<blockquote>Ketik angka saja (min <b>Rp10.000</b>)</blockquote>",
                               reply_markup=input_kb("Contoh: 50000"))
    elif act in ("dst", "dcx"):
        try:
            r = unwrap(await ditz("/deposit/status" if act == "dst" else "/deposit/cancel", id=":".join(parts[2:])))
        except ApiError as e:
            await c.answer(str(e)[:190], show_alert=True)
            return
        await c.answer(("Status: " if act == "dst" else "Dibatalkan. Status: ") + str(pick(r, "status", "state", default="ok")),
                       show_alert=True)
    elif act == "dh":
        try:
            data = await ditz("/deposit/history", limit=5)
        except ApiError as e:
            await c.answer(str(e)[:190], show_alert=True)
            return
        await render(c, head("📜", "RIWAYAT ISI MODAL", "5 terakhir")
                     + f'<pre><code class="language-json">{jdump(data)}</code></pre>',
                     ikb([[ibtn("🔙 Isi Modal", "adm:fill", "danger")]]))
    elif act == "dipay":
        try:
            prof = await dipay("/profile")
            inv = await dipay("/invoices", limit=5)
        except ApiError as e:
            await c.answer(str(e)[:190], show_alert=True)
            return
        await render(c, head("🏦", "DIPAY", "Saldo & tagihan terbaru")
                     + f'<pre><code class="language-json">{jdump(prof, 1200)}</code></pre>\n'
                       f'<pre><code class="language-json">{jdump(inv, 1800)}</code></pre>',
                     ikb([[ibtn("🔄 Segarkan", "adm:dipay", "primary")], BACK_ROW]))
    elif act == "users":
        await state.clear()
        await adm_users(c)
    elif act == "find":
        await state.set_state(AdminS.uid)
        await c.answer()
        await c.message.answer(head("🔎", "CARI USER") + "<blockquote>Kirim <b>ID Telegram</b> user</blockquote>",
                               reply_markup=input_kb("Contoh: 123456789"))
    elif act == "u":
        card = user_card(int(parts[2]))
        if not card:
            await c.answer("User tidak ditemukan.", show_alert=True)
            return
        await render(c, card, user_kb(int(parts[2])))
    elif act == "bal":
        uid, delta = int(parts[2]), int(parts[3])
        if delta < 0 and not debit(uid, -delta):
            await c.answer("Saldo user tidak cukup untuk dikurangi.", show_alert=True)
            return
        if delta > 0:
            credit(uid, delta)
            await say(c.bot, uid, f"💎 <b>Saldo bertambah</b>\n<blockquote>➕ <b>{rp(delta)}</b> dari admin</blockquote>\n"
                                  f"Saldo sekarang: <b>{rp(balance(uid))}</b>", "heart")
        await render(c, user_card(uid) + f"\n✅ Saldo diubah <b>{'+' if delta > 0 else '−'}{rp(abs(delta))}</b>", user_kb(uid))
    elif act == "balc":
        await state.set_state(AdminS.amt)
        await state.update_data(uid=int(parts[2]))
        await c.answer()
        await c.message.answer(head("✏️", "JUMLAH SALDO") + "<blockquote>Ketik jumlah. Pakai tanda minus untuk mengurangi.</blockquote>\n"
                               "<i>Contoh:</i> <code>25000</code> atau <code>-5000</code>", reply_markup=input_kb("25000 atau -5000"))
    elif act == "stuck":
        await adm_stuck(c)
    elif act == "rf":
        o = get_order(int(parts[2]))
        if o and o["status"] == "processing":
            await finalize(c.bot, o, "failed", "Dibatalkan oleh admin.")
            await c.answer("Direfund ke saldo user.", show_alert=True)
        else:
            await c.answer("Pesanan sudah selesai.", show_alert=True)
        await adm_stuck(c)
    elif act == "api":
        rows = [[ibtn(API_CHECKS[i][0], f"adm:apiq:{i}", "primary") for i in range(j, min(j + 2, len(API_CHECKS)))]
                for j in range(0, len(API_CHECKS), 2)]
        rows.append(BACK_ROW)
        await render(c, head("🔍", "CEK RESPONS API", "Tampilan data mentah Ditznesia")
                     + "<blockquote>Pilih layanan. Dipakai untuk memastikan data produk terbaca benar.</blockquote>", ikb(rows))
    elif act == "apiq":
        label, path, params = API_CHECKS[int(parts[2])]
        try:
            data = await ditz(path, **params)
        except ApiError as e:
            await c.answer(str(e)[:190], show_alert=True)
            return
        await render(c, head("🔍", label.upper(), path)
                     + f'<pre><code class="language-json">{jdump(data)}</code></pre>',
                     ikb([[ibtn("🔙 Daftar API", "adm:api", "danger")]]))
    else:
        await c.answer()


@router.message(AdminS.fill, F.text, ADMIN)
async def adm_fill_amount(m: Message, state: FSMContext):
    n = to_int(m.text, 0)
    if n < 10000 or n > 5_000_000:
        await m.answer("⚠️ Nominal harus antara <b>Rp10.000</b> dan <b>Rp5.000.000</b>.")
        return
    await state.clear()
    await m.answer("⏳ <i>Membuat tagihan QRIS Ditznesia…</i>", reply_markup=main_menu(m.from_user.id))
    await admin_fill(m.bot, m.chat.id, n)


@router.message(AdminS.uid, F.text, ADMIN)
async def adm_find_user(m: Message, state: FSMContext):
    t = m.text.strip()
    card = user_card(int(t)) if t.isdigit() else None
    if not card:
        await m.answer("⚠️ User tidak ditemukan (harus pernah memakai bot). Kirim ID lain, atau ❌ Batal.")
        return
    await state.clear()
    await m.answer("✅ <i>User ditemukan.</i>", reply_markup=main_menu(m.from_user.id))
    await m.answer(card, reply_markup=user_kb(int(t)))


@router.message(AdminS.amt, F.text, ADMIN)
async def adm_custom_amount(m: Message, state: FSMContext):
    d = await state.get_data()
    t = m.text.strip().replace(".", "")
    if not re.fullmatch(r"-?\d{1,9}", t) or int(t) == 0 or not d.get("uid"):
        await m.answer("⚠️ Kirim angka saja, contoh <code>25000</code> atau <code>-5000</code>.")
        return
    uid, delta = d["uid"], int(t)
    if delta < 0 and not debit(uid, -delta):
        await m.answer("⚠️ Saldo user tidak cukup untuk dikurangi.")
        return
    await state.clear()
    if delta > 0:
        credit(uid, delta)
        await say(m.bot, uid, f"💎 <b>Saldo bertambah</b>\n<blockquote>➕ <b>{rp(delta)}</b> dari admin</blockquote>\n"
                              f"Saldo sekarang: <b>{rp(balance(uid))}</b>", "heart")
    await m.answer(f"✅ Saldo diubah <b>{'+' if delta > 0 else '−'}{rp(abs(delta))}</b>", reply_markup=main_menu(m.from_user.id))
    await m.answer(user_card(uid), reply_markup=user_kb(uid))


# ============================ KATEGORI: PINTU MASUK ============================

@router.callback_query(F.data == "noop")
async def cb_noop(c: CallbackQuery):
    await c.answer()


@router.callback_query(F.data == "cat:menu")
async def cb_cat_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await render(c, head("🛍", "KATALOG PRODUK", f"{len(ENABLED)} kategori layanan digital")
                 + "<i>Pilih kategori 👇</i>", catalog_kb())


@router.callback_query(F.data.startswith("cat:"))
async def cb_cat(c: CallbackQuery, state: FSMContext):
    await state.clear()
    cat = c.data[4:]
    if cat not in ENABLED:
        await c.answer()
        return
    await open_category(c, cat)


async def open_category(t, cat):
    if cat == "otp":
        await show_servers(t)
    elif cat == "mail":
        await render(t, head("📧", "EMAIL & GMAIL", "Kode verifikasi situs & akun Gmail")
                     + "<blockquote>📩 <b>Sewa Email</b> — terima kode verifikasi (aktif 20 menit)\n"
                       "📮 <b>Akun Gmail</b> — siap pakai, tanpa komplain</blockquote>",
                     ikb([[ibtn("📩 Sewa Email", "mail:rent", "primary")],
                          [ibtn("📮 Beli Akun Gmail", "mail:gmail", "success")],
                          [ibtn("🔙 Kembali", "cat:menu", "danger")]]))
    elif cat == "smm":
        await show_platforms(t)
    elif cat == "tgw":
        await render(t, head("✈️", "TELEGRAM & WA SIAP PAKAI", "Nomor sudah terdaftar")
                     + "<blockquote>Kode login dikirim lewat <b>email</b> dan muncul otomatis di chat ini.</blockquote>",
                     ikb([[ibtn("✈️ Telegram", "tg:telegram", "primary"), ibtn("💬 WhatsApp", "tg:whatsapp", "success")],
                          [ibtn("🔙 Kembali", "cat:menu", "danger")]]))
    else:
        await show_groups(t, cat if cat != "mail" else "gmail", 0)


# ---------- Nomor OTP: server -> negara -> layanan ----------

async def show_servers(t):
    rows, cur = [], []
    for n in SERVERS:
        cur.append(ibtn(f"S{n} • {SERVERS[n]}", f"os:{n}", "success" if int(n) % 2 else "primary"))
        if len(cur) == 2:
            rows.append(cur)
            cur = []
    rows.append([ibtn("🔙 Kembali", "cat:menu", "danger")])
    await render(t, head("📞", "NOMOR OTP", "Pilih server")
                 + "<blockquote>Setiap server punya stok &amp; harga berbeda. Coba server lain bila stok habis.</blockquote>\n"
                   "<blockquote expandable><b>Keterangan</b>\n"
                   "S1 pilih operator • S2/5/7 pilih varian harga • S3 praktis\n"
                   "S4 bisa dibatalkan kapan saja • S6 harga + operator\n"
                   "S8 WhatsApp siap pakai • S9 1 nomor untuk 2–5 layanan\n"
                   "S10 menampilkan rate sukses OTP</blockquote>", ikb(rows))


@router.callback_query(F.data.startswith("os:"))
async def cb_server(c: CallbackQuery):
    s = c.data[3:]
    if s == "menu":
        await show_servers(c)
    elif s in ("8", "9"):
        _multi.pop(c.from_user.id, None)
        await (show_multi(c) if s == "9" else show_groups(c, "otp-8-0", 0))
    elif s in SERVERS:
        await show_countries(c, s, 0)
    else:
        await c.answer()


async def show_countries(t, server, page=0):
    try:
        rows = await countries(server)
    except ApiError as e:
        await render(t, f"❌ <blockquote>{esc(e)}</blockquote>", ikb([[ibtn("🔙 Kembali", "os:menu", "danger")]]))
        return
    if not rows:
        await render(t, "😕 <i>Belum ada negara tersedia.</i>", ikb([[ibtn("🔙 Kembali", "os:menu", "danger")]]))
        return
    kb = pager([(n, c) for c, n in rows], page, lambda v: f"ctr:{server}:{v}", lambda p: f"ctrp:{server}:{p}",
               back="os:menu")
    await render(t, head("📞", f"SERVER {server}", "Pilih negara")
                 + f"<blockquote>🌍 <b>{len(rows)}</b> negara tersedia</blockquote>", kb)


@router.callback_query(F.data.startswith("ctrp:"))
async def cb_ctr_page(c: CallbackQuery):
    _, server, page = c.data.split(":")
    await show_countries(c, server, int(page))


@router.callback_query(F.data.startswith("ctr:"))
async def cb_ctr(c: CallbackQuery):
    _, server, code = c.data.split(":")
    await show_items(c, f"otp-{server}-{code}", 0, 0)


# ---------- Server 9: 1 nomor untuk 2-5 layanan ----------

async def show_multi(t, page=None):
    items = await load_or_err(t, "otp-9-0")
    if items is None:
        return
    st = _multi.setdefault(t.from_user.id, {"sel": [], "page": 0})
    if page is not None:
        st["page"] = page
    rows = [(("✅ " if n in st["sel"] else "▫️ ") + f"{i['name']} • {rp(i['price'])}", n) for n, i in enumerate(items)]
    kb = pager(rows, st["page"], lambda v: f"ms:{v}", lambda p: f"msp:{p}", back="os:menu",
               extra=[[ibtn(f"✅ Lanjut ({len(st['sel'])} dipilih)", "msg:go", "success")]])
    await render(t, head("📞", "SERVER 9", "1 nomor untuk 2–5 layanan")
                 + "<blockquote>Ketuk layanan untuk memilih / membatalkan pilihan, lalu tekan <b>Lanjut</b>.</blockquote>", kb)


@router.callback_query(F.data.startswith("msp:"))
async def cb_multi_page(c: CallbackQuery):
    await show_multi(c, int(c.data[4:]))


@router.callback_query(F.data.startswith("ms:"))
async def cb_multi_toggle(c: CallbackQuery):
    st = _multi.setdefault(c.from_user.id, {"sel": [], "page": 0})
    n = int(c.data[3:])
    if n in st["sel"]:
        st["sel"].remove(n)
    elif len(st["sel"]) >= 5:
        await c.answer("Maksimal 5 layanan.", show_alert=True)
        return
    else:
        st["sel"].append(n)
    await show_multi(c)


@router.callback_query(F.data == "msg:go")
async def cb_multi_go(c: CallbackQuery, state: FSMContext):
    st = _multi.get(c.from_user.id, {"sel": []})
    if not 2 <= len(st["sel"]) <= 5:
        await c.answer("Pilih 2 sampai 5 layanan.", show_alert=True)
        return
    items = await load_or_err(c, "otp-9-0")
    if items is None:
        return
    chosen = [items[n] for n in st["sel"] if n < len(items)]
    base = dict(chosen[0])
    cost = sum(i["cost"] for i in chosen)
    base.update(name=" + ".join(i["name"] for i in chosen)[:80], code=",".join(i["code"] for i in chosen),
                cost=cost, price=sell_price("otp", cost),
                call={"path": "/order-multi", "params": {"produk": ",".join(i["code"] for i in chosen)}})
    _multi.pop(c.from_user.id, None)
    await c.answer()
    await start_draft(c.message, state, base, "otp-9-0", c.from_user.id)


# ---------- Email: situs -> domain ----------

@router.callback_query(F.data == "mail:rent")
async def cb_mail_rent(c: CallbackQuery, state: FSMContext):
    await state.set_state(MailS.site)
    await c.answer()
    rows = [[ibtn(s, f"mls:{s}", "primary") for s in SITES[i:i + 2]] for i in range(0, len(SITES), 2)]
    await c.message.answer(head("📩", "SEWA EMAIL", "Untuk situs apa?")
                           + "<blockquote>Pilih situs di bawah, atau ketik domain situsnya.</blockquote>"
                             "<i>Contoh:</i> <code>tiktok.com</code>", reply_markup=ikb(rows))
    await c.message.answer("✏️ <i>Ketik domain situs…</i>", reply_markup=input_kb("Contoh: tiktok.com"))


@router.callback_query(F.data.startswith("mls:"))
async def cb_mail_site(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await c.message.answer("⏳ <i>Mencari domain email tersedia…</i>", reply_markup=main_menu(c.from_user.id))
    await show_groups(c.message, f"mail-{c.data[4:]}", 0)


@router.message(MailS.site, F.text)
async def got_site(m: Message, state: FSMContext):
    site = m.text.strip().lower().replace("https://", "").replace("http://", "").split("/")[0]
    if not re.fullmatch(r"[a-z0-9.-]{3,40}", site) or "." not in site:
        await m.answer("⚠️ <i>Domain tidak valid. Contoh:</i> <code>tiktok.com</code>")
        return
    await state.clear()
    await m.answer("⏳ <i>Mencari domain email tersedia…</i>", reply_markup=main_menu(m.from_user.id))
    await show_groups(m, f"mail-{site}", 0)


@router.callback_query(F.data == "mail:gmail")
async def cb_gmail(c: CallbackQuery):
    await show_groups(c, "gmail", 0)


# ---------- Suntik sosmed: platform -> jenis -> layanan ----------

async def show_platforms(t):
    try:
        pl = await smm_platforms()
    except ApiError as e:
        await render(t, f"❌ <blockquote>{esc(e)}</blockquote>", ikb([[ibtn("🔙 Kembali", "cat:menu", "danger")]]))
        return
    if not pl:
        await render(t, "😕 <i>Layanan sosmed belum tersedia.</i>", ikb([[ibtn("🔙 Kembali", "cat:menu", "danger")]]))
        return
    kb = pager([(n, k) for k, n, _ in pl], 0, lambda v: f"sp:{v}", lambda p: "noop", back="cat:menu", style="success")
    await render(t, head("📈", "SUNTIK SOSMED", "Followers, likes, views & lainnya")
                 + "<blockquote>Pilih platform tujuan 👇</blockquote>", kb)


@router.callback_query(F.data.startswith("sp:"))
async def cb_platform(c: CallbackQuery):
    pkey = c.data[3:]
    pl = {k: (n, t) for k, n, t in await smm_platforms()}
    if pkey not in pl:
        await c.answer("Daftar diperbarui, buka menu lagi.", show_alert=True)
        return
    name, types = pl[pkey]
    rows = [[ibtn(tn, f"st:{pkey}:{tk}", "primary")] for tk, tn in types]
    rows.append([ibtn("🔙 Kembali", "cat:smm", "danger")])
    await render(c, head("📈", name.upper(), "Pilih jenis layanan") + "<i>Pilih jenis 👇</i>", ikb(rows))


@router.callback_query(F.data.startswith("st:"))
async def cb_smm_type(c: CallbackQuery):
    _, pkey, tkey = c.data.split(":", 2)
    await show_groups(c, f"smm-{pkey}-{tkey}", 0)


# ---------- Telegram & WhatsApp siap pakai ----------

@router.callback_query(F.data.startswith("tg:"))
async def cb_tgw(c: CallbackQuery):
    await show_groups(c, f"tgw-{c.data[3:]}", 0)


# ============================ DAFTAR PRODUK ============================

async def load_or_err(t, key):
    try:
        return await load(key)
    except ApiError as e:
        await render(t, f"❌ <b>Gagal mengambil produk</b>\n<blockquote>{esc(e)}</blockquote>",
                     ikb([[ibtn("🔙 Kembali", back_for(key), "danger")]]))
        return None


def back_for(key):
    cat = key.split("-")[0]
    if cat == "otp":
        parts = key.split("-")
        return "os:menu" if parts[1] in ("8", "9") else f"os:{parts[1]}"
    if cat == "smm":
        return f"sp:{key.split('-', 2)[1]}"
    if cat in ("mail", "gmail"):
        return "cat:mail"
    if cat == "tgw":
        return "cat:tgw"
    return "cat:menu"


def extras_for(cat):
    if cat == "pd":
        return [[ibtn("⭐ Nomor Favorit", "fav", "success")]]
    if cat == "bl":
        return [[ibtn("📌 Tagihan Tersimpan", "bls", "success")]]
    return None


def cat_of(key):
    c = key.split("-")[0]
    return "mail" if c == "gmail" else c


async def show_groups(t, key, page=0):
    items = await load_or_err(t, key)
    if items is None:
        return
    gs = groups(items)
    if not gs:
        await render(t, "😕 <b>Produk kosong</b> / sedang maintenance.\n<i>Coba lagi nanti.</i>",
                     ikb([[ibtn("🔙 Kembali", back_for(key), "danger")]]))
        return
    if len(gs) == 1:
        await show_items(t, key, 0, 0)
        return
    cat = cat_of(key)
    kb = pager([(f"{n} ({c})", i) for i, (n, c) in enumerate(gs)], page,
               lambda v: f"g:{key}:{v}:0", lambda p: f"gp:{key}:{p}", back=back_for(key),
               style="success", extra=extras_for(cat))
    await render(t, head(title(cat).split(" ", 1)[0], title(cat).split(" ", 1)[1].upper(), "Pilih kategori")
                 + f"<blockquote>🗂 <b>{len(gs)}</b> kategori • 📦 <b>{len(items)}</b> produk</blockquote>", kb)


async def show_items(t, key, gi=0, page=0):
    items = await load_or_err(t, key)
    if items is None:
        return
    gs = groups(items)
    if not gs:
        await render(t, "😕 <b>Produk kosong</b> / sedang maintenance.\n<i>Coba lagi nanti.</i>",
                     ikb([[ibtn("🔙 Kembali", back_for(key), "danger")]]))
        return
    gi = min(gi, len(gs) - 1)
    name = gs[gi][0]
    cat = cat_of(key)
    mine = [(n, i) for n, i in enumerate(items) if i["group"] == name]
    rows = [(f"{i['name']} • {rp(i['price'])}{i['extra'].get('suffix', '')}", n) for n, i in mine]
    back = f"gp:{key}:0" if len(gs) > 1 else back_for(key)
    kb = pager(rows, page, lambda v: f"i:{key}:{v}", lambda p: f"g:{key}:{gi}:{p}", back, extra=extras_for(cat))
    ico, nm = title(cat).split(" ", 1)
    low = min(i["price"] for _, i in mine)
    await render(t, head(ico, nm.upper(), name)
                 + f"<blockquote>📦 <b>{len(mine)}</b> produk • mulai dari <b>{rp(low)}</b>"
                   f"{esc(mine[0][1]['extra'].get('suffix', ''))}</blockquote>\n<i>Pilih produk 👇</i>", kb)


@router.callback_query(F.data.startswith("gp:"))
async def cb_group_page(c: CallbackQuery):
    _, key, page = c.data.split(":")
    await show_groups(c, key, int(page))


@router.callback_query(F.data.startswith("g:"))
async def cb_group(c: CallbackQuery):
    _, key, gi, page = c.data.split(":")
    await show_items(c, key, int(gi), int(page))


# ============================ ALUR BELI ============================

async def start_draft(m, state, item, key, uid, vals=None):
    d = {**item, "key": key, "cat": key.split("-")[0], "uid": uid, "vals": dict(vals or {}),
         "need": [f for f in item["fields"] if f not in (vals or {})], "qty": 1,
         "qty_done": not (item["max_qty"] > 1 and item.get("qty_param"))}
    await state.set_data(d)
    await m.answer(f"✅ <b>Dipilih</b>\n<blockquote>📦 {esc(item['name'])}\n💵 <b>{rp(item['price'])}</b>"
                   f"{esc(item['extra'].get('suffix', ''))}</blockquote>")
    await next_step(m, state)


@router.callback_query(F.data.startswith("i:"))
async def cb_pick_item(c: CallbackQuery, state: FSMContext):
    _, key, idx = c.data.split(":")
    items = await load_or_err(c, key)
    if items is None:
        return
    try:
        item = items[int(idx)]
    except (IndexError, ValueError):
        await c.answer("Daftar sudah diperbarui, buka menu lagi.", show_alert=True)
        return
    await c.answer()
    await start_draft(c.message, state, item, key, c.from_user.id)


def field_prompt(d, f):
    ex = d["extra"]
    if f == "quantity":
        return (f"Kirim <b>jumlah</b> ({ex.get('min', 1):,}–{ex.get('max', 0):,})".replace(",", "."),
                "Contoh: 100", "100")
    if f == "comments":
        return (f"Kirim <b>daftar komentar</b>, 1 baris = 1 komentar ({ex.get('min', 1)}–{ex.get('max', 0)} baris)",
                "Satu komentar per baris…", "Keren banget!\nMantap kak")
    if f == "zone":
        return "Kirim <b>Zone / Server ID</b>", "Masukkan Zone / Server ID…", "1234"
    if f == "app_name":
        return "Kirim <b>nama aplikasi</b> tujuan", "Masukkan nama aplikasi…", EXAMPLE["owa"]
    if f == "target":
        lab = {"smm": "<b>link / username</b> target", "ap": "<b>email / ID akun</b> tujuan"}.get(d["cat"], "<b>nomor / ID tujuan</b>")
        return f"Kirim {lab}", "Masukkan data tujuan…", EXAMPLE.get(d["cat"], "")
    return f"Kirim <b>{esc(f)}</b>", f"Ketik {f}…", ""


async def next_step(m, state):
    d = await state.get_data()
    ex = d["extra"]
    # 1) operator seluler (Server 1 & 6)
    if ex.get("op_step") and "operator" not in d["vals"]:
        try:
            rows = as_list(await ditz("/operators", server=ex["server"], country=ex["country"]))
        except ApiError:
            rows = []
        ops = []
        for r in rows:
            code = pick(r, "code", "id", "operator", "name") if isinstance(r, dict) else r
            if code and str(code) != "any":
                ops.append((str(code), str(pick(r, "name", "label", default=code)) if isinstance(r, dict) else str(r)))
        kb = [[ibtn("🎲 Acak (semua operator)", "op:any", "success")]]
        kb += [[ibtn(n[:40], f"op:{k}"[:60], "primary")] for k, n in ops[:12]]
        kb.append([ibtn("❌ Batal", "buy:no", "danger")])
        await m.answer(head("📶", "OPERATOR", "Pilih operator seluler")
                       + "<blockquote>Pilih <b>Acak</b> bila tidak ada preferensi.</blockquote>", reply_markup=ikb(kb))
        return
    # 2) isian data
    if d["need"]:
        await state.set_state(Buy.field)
        f = d["need"][0]
        text, hint, example = field_prompt(d, f)
        await m.answer(head("✏️", "DATA PESANAN") + f"<blockquote>{text}</blockquote>"
                       + (f"\n<i>Contoh:</i>\n<code>{esc(example)}</code>" if example else "")
                       + "\n\n<i>Ketuk ❌ Batal untuk membatalkan.</i>", reply_markup=input_kb(hint))
        if d["cat"] == "pd" and f == "target":
            await offer_favorites(m)
        return
    # 3) jumlah
    if not d["qty_done"]:
        mx = min(d["max_qty"], 10)
        rows = [[ibtn(f"{n}x", f"q:{n}", "primary") for n in range(i, min(i + 5, mx + 1))] for i in range(1, mx + 1, 5)]
        rows.append([ibtn("❌ Batal", "buy:no", "danger")])
        await m.answer(head("🔢", "JUMLAH", f"Maksimal {mx} per pesanan") + "<i>Pilih jumlah 👇</i>", reply_markup=ikb(rows))
        return
    # 4) cek akun / pelanggan
    if d["validate"] and not d.get("account") and d["vals"].get("target"):
        try:
            if d["cat"] == "tp":
                r = await ditz("/tp-check", code=d["code"], target=d["vals"]["target"], zone=d["vals"].get("zone"))
            else:
                r = await ditz("/ap-validate", k=d["cat"], code=d["code"], target=d["vals"]["target"])
            r = unwrap(r)
            d["account"] = str(pick(r, "name", "nickname", "username", "account_name", default="-"))
            d["amount"] = to_int(pick(r, "amount"))
            d["period"] = str(pick(r, "period", default=""))
            await state.set_data(d)
        except ApiError as e:
            d["vals"], d["need"] = {}, list(d["fields"])
            await state.set_data(d)
            await m.answer(f"❌ <b>Data tidak ditemukan</b>\n<blockquote>{esc(e)}</blockquote><i>Periksa lagi data tujuan.</i>")
            await next_step(m, state)
            return
    await show_confirm(m, state)


@router.callback_query(F.data.startswith("op:"))
async def cb_operator(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d:
        await c.answer("Sesi kedaluwarsa, mulai lagi.", show_alert=True)
        return
    d["vals"]["operator"] = c.data[3:]
    await state.set_data(d)
    await c.answer()
    await next_step(c.message, state)


@router.callback_query(F.data.startswith("q:"))
async def cb_qty(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d:
        await c.answer("Sesi kedaluwarsa, mulai lagi.", show_alert=True)
        return
    d["qty"], d["qty_done"] = max(1, min(int(c.data[2:]), d["max_qty"])), True
    await state.set_data(d)
    await c.answer()
    await next_step(c.message, state)


def check_field(d, f, raw):
    """Kembalikan pesan error, atau None kalau valid."""
    ex = d["extra"]
    if f == "quantity":
        n = to_int(raw, -1)
        if not ex.get("min", 1) <= n <= ex.get("max", 10**9):
            return f"⚠️ Jumlah harus antara <b>{ex.get('min', 1)}</b> dan <b>{ex.get('max')}</b>."
    elif f == "comments":
        n = len([x for x in raw.splitlines() if x.strip()])
        if not ex.get("min", 1) <= n <= ex.get("max", 10**9):
            return f"⚠️ Jumlah baris komentar harus <b>{ex.get('min', 1)}–{ex.get('max')}</b> (sekarang {n})."
    elif f == "target" and d["cat"] == "pd":
        if not re.fullmatch(r"\+?\d{8,15}", raw):
            return "⚠️ Nomor HP tidak valid. Contoh: <code>081234567890</code>"
    elif not 1 <= len(raw) <= (300 if f == "target" else 80):
        return "⚠️ Data tidak valid, coba kirim lagi."
    return None


@router.message(Buy.field, F.text)
async def got_field(m: Message, state: FSMContext):
    d = await state.get_data()
    if not d or not d.get("need"):
        return
    f, raw = d["need"][0], m.text.strip()
    err = check_field(d, f, raw)
    if err:
        await m.answer(err)
        return
    if f == "comments":
        lines = [x.strip() for x in raw.splitlines() if x.strip()]
        d["vals"]["comments"], d["vals"]["quantity"] = "\n".join(lines), str(len(lines))
    else:
        d["vals"][f] = raw
    d["need"] = d["need"][1:]
    await state.set_data(d)
    if not d["need"]:
        await say(m.bot, m.chat.id, "✅ <i>Data diterima.</i>", "up", reply_markup=main_menu(m.from_user.id))
    await next_step(m, state)


def describe(d):
    v = d["vals"]
    rows = [("Produk", d["name"])]
    if v.get("target"):
        rows.append(("Tujuan", v["target"] + (f" ({v['zone']})" if v.get("zone") else "")))
    if v.get("app_name"):
        rows.append(("Aplikasi", v["app_name"]))
    if v.get("operator"):
        rows.append(("Operator", "Acak" if v["operator"] == "any" else v["operator"]))
    if d.get("pricing") == "per1000" and v.get("quantity"):
        rows.append(("Jumlah", f"{to_int(v['quantity']):,}".replace(",", ".")))
    elif d["qty"] > 1:
        rows.append(("Jumlah", f"{d['qty']}x"))
    if v.get("comments"):
        rows.append(("Komentar", f"{len(v['comments'].splitlines())} baris"))
    if d.get("account") and d["account"] != "-":
        rows.append(("Akun", d["account"]))
    if d.get("amount"):
        rows.append(("Tagihan", rp(d["amount"])))
    if d.get("period"):
        rows.append(("Periode", d["period"]))
    return rows


def target_text(d):
    v = d["vals"]
    t = v.get("target") or v.get("app_name") or "-"
    return t + (f" / {v['zone']}" if v.get("zone") else "")


async def show_confirm(m, state):
    d = await state.get_data()
    await state.set_state(Buy.confirm)
    cost, price = quote(d)
    d["cost_total"], d["price_total"] = cost, price
    await state.set_data(d)
    bal = balance(d["uid"])
    rows = describe(d) + [("Harga", rp(price)), ("Saldo", rp(bal))]
    kb = []
    if bal >= price:
        kb.append([ibtn("✅ Bayar dengan saldo", "buy:ok", "success")])
        foot = "<i>Pastikan data sudah benar sebelum membayar.</i>"
    else:
        kb.append([ibtn("➕ Deposit", "dep:menu", "primary")])
        foot = f"⚠️ Saldo kurang <b>{rp(price - bal)}</b>. <i>Deposit dulu ya 👇</i>"
    if d["cat"] == "bl" and d["vals"].get("target"):
        kb.append([ibtn("💾 Simpan tagihan ini", "bss", "primary")])
    kb.append([ibtn("❌ Batal", "buy:no", "danger")])
    await m.answer(head("🧾", "KONFIRMASI PESANAN") + receipt("DETAIL", rows) + foot, reply_markup=ikb(kb))


@router.callback_query(F.data == "buy:no")
async def cb_buy_no(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer("Dibatalkan")
    try:
        await c.message.edit_text("❌ <s>Pesanan</s> dibatalkan.")
    except TelegramBadRequest:
        pass


async def place(d):
    call = d["call"]
    params = dict(call.get("params", {}))
    for f, v in d["vals"].items():
        params[f] = v
    qp = d.get("qty_param")
    if qp and (d["qty"] > 1 or not d.get("qty_gt1")):
        params[qp] = d["qty"]
    return await ditz(call["path"], **params)


@router.callback_query(Buy.confirm, F.data == "buy:ok")
async def cb_buy_ok(c: CallbackQuery, state: FSMContext):
    uid = c.from_user.id
    d = await state.get_data()
    if uid in _busy or not d:
        await c.answer("Sedang diproses…")
        return
    _busy.add(uid)
    try:
        price, cost, qty = d["price_total"], d["cost_total"], d["qty"]
        if not debit(uid, price):
            await c.answer("Saldo tidak cukup. Silakan deposit dulu.", show_alert=True)
            return
        await state.clear()
        await c.answer()
        meta = {"poll": d["poll"], "extra": d["extra"], "block": d["block"], "qty": qty}
        oid = add_order(uid, d["cat"], d["name"], target_text(d), price, cost, meta)
        await c.message.edit_text("⏳ <b>Memproses pesanan…</b>")
        try:
            res = unwrap(await place(d))
        except ApiError as e:
            finish_order(oid, "failed", str(e), ("pending",))
            credit(uid, price)
            await c.message.edit_text("❌ <b>Pesanan gagal</b>")
            await say(c.bot, uid, f"❌ <b>PESANAN GAGAL</b> <code>#{oid}</code>\n{DIV}\n<blockquote>{esc(e)}</blockquote>\n"
                                  f"💰 Saldo dikembalikan <b>{rp(price)}</b>", "down")
            return
        except Exception:
            log.exception("order %s error", oid)
            await c.message.edit_text(f"⚠️ Terjadi kesalahan pada pesanan <code>#{oid}</code>. Hubungi admin.")
            return

        results = [res]
        if isinstance(res, dict) and isinstance(res.get("orders"), list) and res["orders"]:
            results = [unwrap(x) for x in res["orders"]]
        unit_price, unit_cost = price, cost
        if d["cat"] == "otp" and qty > 1:
            unit_price, unit_cost = price // qty, cost // qty
            if len(results) < qty:                                      # sebagian gagal: refund selisih
                back = price - unit_price * len(results)
                credit(uid, back)
                await say(c.bot, uid, f"↩️ <b>{qty - len(results)}</b> nomor gagal dibuat.\n"
                                      f"💰 Saldo dikembalikan <b>{rp(back)}</b>.", "down")
        if unit_price != price:
            set_order(oid, price=unit_price, cost=unit_cost)
        ids = [oid] + [add_order(uid, d["cat"], d["name"], target_text(d), unit_price, unit_cost, meta)
                       for _ in results[1:]]
        await c.message.edit_text(f"✅ <b>Pesanan dibuat</b> <code>#{oid}</code>")
        for rid, r in zip(ids, results):
            await after_place(c.bot, uid, rid, d, r)
    finally:
        _busy.discard(uid)


async def after_place(bot, uid, oid, d, res):
    ext = pick(res, "id", "order_id", "trx_id")
    set_order(oid, ext_id=str(ext) if ext else None, status="processing")
    o = get_order(oid)
    t = d["poll"].get("type") if d["poll"] else None
    if d["instant"]:
        await finalize(bot, o, "success", instant_text(res))
        return
    if t == "otp":
        number = str(pick(res, "number", "phone", "nomor", "email", "mail", "address", default="-"))
        set_order(oid, target=number)
        ex = d["extra"]
        mail = ex.get("mail")
        btns = [[ibtn("❌ Batalkan & refund", f"oc:{oid}", "danger")]]
        if ex.get("rc"):
            btns.insert(0, [ibtn("📲 Minta kode 6 digit", f"rc:{oid}", "success")])
        steps = ("1️⃣ Gunakan email ini di situs tujuan\n2️⃣ Kode verifikasi muncul di sini otomatis"
                 if mail else
                 "1️⃣ Masukkan nomor di aplikasi tujuan\n2️⃣ Kode OTP muncul di sini otomatis")
        if ex.get("rc"):
            steps = ("1️⃣ Masukkan nomor di WhatsApp sampai layar <b>Gunakan ponsel lain</b>\n"
                     "2️⃣ Tekan <b>Minta kode 6 digit</b> (maks 5 menit setelah order)\n3️⃣ Kode muncul di sini ±3 menit")
        wait = (MAIL_TIMEOUT if mail else OTP_TIMEOUT) // 60
        await say(bot, uid,
                  f"{'📧' if mail else '📞'} <b>{'EMAIL SIAP' if mail else 'NOMOR SIAP'}</b> <code>#{oid}</code>\n{DIV}\n"
                  f"<blockquote>📦 {esc(d['name'])}\n{'📧' if mail else '📱'} <code>{esc(number)}</code></blockquote>\n"
                  f"<blockquote>{steps}</blockquote>\n"
                  f"⏱ <i>Batas waktu {wait} menit. Batal bisa setelah 2 menit"
                  f"{' (Server 4: kapan saja)' if ex.get('server') else ''}.</i>", "up",
                  reply_markup=ikb(btns))
        return
    if t == "owa":
        await say(bot, uid, f"⏳ <b>MENUNGGU NOMOR</b> <code>#{oid}</code>\n{DIV}\n"
                            f"<blockquote>📦 {esc(d['name'])}</blockquote>\n<i>Nomor akan dikirim otomatis ke chat ini.</i>", "up")
        return
    kind, text = (eval_smm if t == "smm" else eval_ap)(res)
    if kind == "wait":
        await say(bot, uid, f"⏳ <b>PESANAN DIPROSES</b> <code>#{oid}</code>\n{DIV}\n"
                            f"<blockquote>📦 {esc(d['name'])}\n🎯 <code>{esc(o['target'])}</code></blockquote>\n"
                            "<i>Hasil dikirim otomatis ke chat ini.</i>", "up")
    else:
        await finalize(bot, o, kind, text)


# ============================ AKSI SETELAH ORDER ============================

def own_order(c):
    o = get_order(int(c.data.split(":")[1]))
    return o if o and o["user_id"] == c.from_user.id else None


@router.callback_query(F.data.startswith("oc:"))
async def cb_otp_cancel(c: CallbackQuery):
    o = own_order(c)
    if not o or o["status"] != "processing":
        await c.answer("Pesanan sudah selesai.", show_alert=True)
        return
    err = await poll_cancel(c.bot, o)
    await c.answer(err or "Dibatalkan, saldo dikembalikan.", show_alert=bool(err))


@router.callback_query(F.data.startswith("rc:"))
async def cb_request_code(c: CallbackQuery):
    o = own_order(c)
    if not o or o["status"] != "processing":
        await c.answer("Pesanan sudah selesai.", show_alert=True)
        return
    try:
        await ditz("/request-code", id=o["ext_id"])
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    await c.answer("Kode diminta, tunggu ±3 menit.", show_alert=True)


@router.callback_query(F.data.startswith("rs:"))
async def cb_resend(c: CallbackQuery):
    o = own_order(c)
    if not o or o["status"] != "success":
        await c.answer("Resend hanya untuk pesanan berhasil.", show_alert=True)
        return
    try:
        await ditz("/resend", id=o["ext_id"])
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    rewatch(o["id"], o["result"])
    await c.answer("Permintaan terkirim.")
    await c.message.answer("📨 <b>Menunggu SMS baru…</b>\n<i>Resend tidak memotong saldo. Kode baru muncul di sini.</i>")


@router.callback_query(F.data.startswith("ra:"))
async def cb_reactivate(c: CallbackQuery):
    o = own_order(c)
    uid = c.from_user.id
    if not o or o["status"] != "success" or uid in _busy:
        await c.answer("Tidak bisa beli ulang.", show_alert=True)
        return
    _busy.add(uid)
    try:
        if not debit(uid, o["price"]):
            await c.answer("Saldo tidak cukup. Silakan deposit dulu.", show_alert=True)
            return
        try:
            res = unwrap(await ditz("/reactivate", id=o["ext_id"]))
        except ApiError as e:
            credit(uid, o["price"])
            await c.answer(str(e)[:190], show_alert=True)
            return
        await c.answer("Pesanan baru dibuat.")
        nid = add_order(uid, o["cat"], o["title"], o["target"], o["price"], o["cost"], get_meta(o))
        await after_place(c.bot, uid, nid, {"poll": get_meta(o)["poll"], "extra": get_meta(o)["extra"],
                                            "instant": False, "name": o["title"]}, res)
    finally:
        _busy.discard(uid)


@router.callback_query(F.data.startswith("owc:"))
async def cb_owa_code(c: CallbackQuery):
    o = own_order(c)
    if not o or o["status"] not in ("processing", "success"):
        await c.answer("Pesanan sudah selesai.", show_alert=True)
        return
    try:
        await ditz("/otpwa-code", id=o["ext_id"])
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    if o["status"] == "success":
        rewatch(o["id"], o["result"])
    await c.answer("Kode diminta.")
    await c.message.answer("📩 <b>Menunggu kode…</b>\n<i>Kode muncul di sini otomatis.</i>")


@router.callback_query(F.data.startswith("owf:"))
async def cb_owa_confirm(c: CallbackQuery):
    o = own_order(c)
    if not o:
        await c.answer("Pesanan tidak ditemukan.", show_alert=True)
        return
    try:
        await ditz("/otpwa-confirm", id=o["ext_id"])
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    await c.answer("Ditandai sudah dipakai.", show_alert=True)


@router.callback_query(F.data.startswith("owx:"))
async def cb_owa_cancel_menu(c: CallbackQuery):
    o = own_order(c)
    if not o or o["status"] != "processing":
        await c.answer("Pesanan sudah selesai.", show_alert=True)
        return
    await c.answer()
    await c.message.answer(head("❌", "BATALKAN PESANAN", "Pilih alasan")
                           + "<blockquote>Pembatalan hanya bisa bila kode belum diterima.</blockquote>",
                           reply_markup=ikb([[ibtn("Nomor sudah terdaftar", f"owxr:{o['id']}:registered", "primary")],
                                             [ibtn("Tidak ada opsi WhatsApp", f"owxr:{o['id']}:no_wa_option", "primary")],
                                             [ibtn("Berubah pikiran", f"owxr:{o['id']}:changed_mind", "success")]]))


@router.callback_query(F.data.startswith("owxr:"))
async def cb_owa_cancel(c: CallbackQuery):
    _, oid, reason = c.data.split(":")
    o = get_order(int(oid))
    if not o or o["user_id"] != c.from_user.id or o["status"] != "processing":
        await c.answer("Pesanan sudah selesai.", show_alert=True)
        return
    err = await owa_cancel(c.bot, o, reason)
    await c.answer(err or "Dibatalkan, saldo dikembalikan.", show_alert=bool(err))


@router.callback_query(F.data.startswith("shc:"))
async def cb_shopee_code(c: CallbackQuery):
    o = own_order(c)
    if not o:
        await c.answer("Pesanan tidak ditemukan.", show_alert=True)
        return
    try:
        r = unwrap(await ditz("/shopee-code", id=o["ext_id"]))
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    code = pick(r, "code")
    await c.answer()
    await c.message.answer(f"📩 <b>KODE LOGIN</b> <code>#{o['id']}</code>\n{DIV}\n"
                           + (f"<blockquote><code>{esc(code)}</code></blockquote>" if code
                              else "<blockquote>Belum ada kode masuk. Coba lagi beberapa saat.</blockquote>")
                           + "\n<i>Kode berlaku 24 jam.</i>")


@router.callback_query(F.data.startswith("shx:"))
async def cb_shopee_complain(c: CallbackQuery, state: FSMContext):
    o = own_order(c)
    if not o:
        await c.answer("Pesanan tidak ditemukan.", show_alert=True)
        return
    await state.set_state(Cmp.msg)
    await state.update_data(oid=o["id"])
    await c.answer()
    await c.message.answer(head("🆘", "KOMPLAIN AKUN", f"Pesanan #{o['id']}")
                           + "<blockquote>Tulis masalahnya (5–1000 karakter).</blockquote>",
                           reply_markup=input_kb("Contoh: Akun tidak bisa login"))


@router.message(Cmp.msg, F.text)
async def got_complaint(m: Message, state: FSMContext):
    d = await state.get_data()
    msg = m.text.strip()
    if not 5 <= len(msg) <= 1000:
        await m.answer("⚠️ Pesan harus 5–1000 karakter.")
        return
    o = get_order(d.get("oid", 0))
    await state.clear()
    if not o or o["user_id"] != m.from_user.id:
        await m.answer("Pesanan tidak ditemukan.", reply_markup=main_menu(m.from_user.id))
        return
    try:
        await ditz("/shopee-complain", id=o["ext_id"], message=msg)
    except ApiError as e:
        await m.answer(f"❌ <blockquote>{esc(e)}</blockquote>", reply_markup=main_menu(m.from_user.id))
        return
    await m.answer("✅ <b>Komplain terkirim.</b>\n<i>Admin akan memeriksa pesananmu.</i>", reply_markup=main_menu(m.from_user.id))


# ============================ FAVORIT PULSA & TAGIHAN TERSIMPAN ============================

async def offer_favorites(m):
    try:
        rows = as_list(await ditz("/pd-favorites"))
    except ApiError:
        return
    kb = [[ibtn(f"⭐ {pick(r, 'name', 'nick', default='Favorit')} • {pick(r, 'phone', 'target', 'number', default='')}"[:60],
                f"fvs:{pick(r, 'phone', 'target', 'number', default='')}", "success")]
          for r in rows[:6] if pick(r, "phone", "target", "number")]
    if kb:
        await m.answer("⭐ <b>Nomor favorit</b>\n<i>Ketuk untuk memakai nomor tersimpan 👇</i>", reply_markup=ikb(kb))


@router.callback_query(F.data.startswith("fvs:"))
async def cb_fav_use(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d or not d.get("need") or d["need"][0] != "target":
        await c.answer("Sesi kedaluwarsa.", show_alert=True)
        return
    d["vals"]["target"], d["need"] = c.data[4:], d["need"][1:]
    await state.set_data(d)
    await c.answer()
    if not d["need"]:
        await c.message.answer("✅ <i>Nomor dipilih.</i>", reply_markup=main_menu(c.from_user.id))
    await next_step(c.message, state)


@router.callback_query(F.data == "fav")
async def cb_fav(c: CallbackQuery):
    try:
        rows = as_list(await ditz("/pd-favorites"))
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    kb = [[ibtn(f"🗑 {pick(r, 'name', 'nick', default='Favorit')} • {pick(r, 'phone', 'target', 'number', default='')}"[:60],
                f"fvd:{pick(r, 'id')}", "danger")] for r in rows if pick(r, "id")]
    kb.append([ibtn("➕ Tambah favorit", "fva", "success")])
    kb.append([ibtn("🔙 Kembali", "cat:pd", "danger")])
    await render(c, head("⭐", "NOMOR FAVORIT", "Tersimpan di akun toko")
                 + ("<blockquote>Ketuk nomor untuk menghapus.</blockquote>" if rows else "<blockquote>Belum ada nomor favorit.</blockquote>"),
                 ikb(kb))


@router.callback_query(F.data.startswith("fvd:"))
async def cb_fav_del(c: CallbackQuery):
    try:
        await ditz("/pd-favorite-delete", id=c.data[4:])
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    await c.answer("Dihapus.")
    await cb_fav(c)


@router.callback_query(F.data == "fva")
async def cb_fav_add(c: CallbackQuery, state: FSMContext):
    await state.set_state(Fav.phone)
    await c.answer()
    await c.message.answer(head("⭐", "TAMBAH FAVORIT") + "<blockquote>Kirim <b>nomor HP</b> (10–14 digit)</blockquote>",
                           reply_markup=input_kb("Contoh: 081234567890"))


@router.message(Fav.phone, F.text)
async def got_fav_phone(m: Message, state: FSMContext):
    p = m.text.strip()
    if not re.fullmatch(r"\d{10,14}", p):
        await m.answer("⚠️ Nomor harus 10–14 digit angka.")
        return
    await state.update_data(phone=p)
    await state.set_state(Fav.name)
    await m.answer("✏️ Kirim <b>nama</b> untuk nomor ini", reply_markup=input_kb("Contoh: Nomor Ibu"))


@router.message(Fav.name, F.text)
async def got_fav_name(m: Message, state: FSMContext):
    d = await state.get_data()
    await state.clear()
    try:
        await ditz("/pd-favorite-save", phone=d["phone"], name=m.text.strip()[:40])
    except ApiError as e:
        await m.answer(f"❌ <blockquote>{esc(e)}</blockquote>", reply_markup=main_menu(m.from_user.id))
        return
    await m.answer("✅ <b>Favorit tersimpan.</b>", reply_markup=main_menu(m.from_user.id))


@router.callback_query(F.data == "bls")
async def cb_bills(c: CallbackQuery):
    try:
        rows = as_list(await ditz("/bl-saved"))
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    kb, lines = [], []
    for r in rows[:10]:
        rid = pick(r, "id")
        if not rid:
            continue
        nick = pick(r, "nick", "name", default=pick(r, "code", default="Tagihan"))
        lines.append(f"• <b>{esc(nick)}</b> <code>{esc(pick(r, 'target', default=''))}</code>"
                     f" — ingat: {esc(pick(r, 'remind', default='-'))}")
        kb.append([ibtn(f"💳 Bayar {nick}"[:40], f"bsp:{rid}", "success"), ibtn("🗑", f"bsd:{rid}", "danger")])
    kb.append([ibtn("🔙 Kembali", "cat:bl", "danger")])
    await render(c, head("📌", "TAGIHAN TERSIMPAN", "Pengingat bulanan")
                 + ("<blockquote>" + "\n".join(lines) + "</blockquote>" if lines else "<blockquote>Belum ada tagihan tersimpan.</blockquote>"),
                 ikb(kb))


@router.callback_query(F.data.startswith("bsd:"))
async def cb_bill_del(c: CallbackQuery):
    try:
        await ditz("/bl-saved-delete", id=c.data[4:])
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    await c.answer("Dihapus.")
    await cb_bills(c)


@router.callback_query(F.data.startswith("bsp:"))
async def cb_bill_pay(c: CallbackQuery, state: FSMContext):
    try:
        rows = as_list(await ditz("/bl-saved"))
        saved = next((r for r in rows if str(pick(r, "id")) == c.data[4:]), None)
        items = await load("bl")
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    item = next((i for i in items if saved and i["code"] == str(pick(saved, "code"))), None)
    if not item:
        await c.answer("Produk tagihan ini sedang tidak tersedia.", show_alert=True)
        return
    await c.answer()
    await start_draft(c.message, state, item, "bl", c.from_user.id, {"target": str(pick(saved, "target"))})


@router.callback_query(F.data == "bss")
async def cb_bill_save(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d or d.get("cat") != "bl":
        await c.answer("Sesi kedaluwarsa.", show_alert=True)
        return
    try:
        await ditz("/bl-saved-save", code=d["code"], target=d["vals"]["target"], nick=d["name"][:30])
    except ApiError as e:
        await c.answer(str(e)[:190], show_alert=True)
        return
    await c.answer("Tagihan tersimpan (maks 20).", show_alert=True)


# ============================ DEPOSIT QRIS ============================

@router.callback_query(F.data == "dep:menu")
async def cb_dep_menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer()
    await c.message.answer(head("➕", "DEPOSIT SALDO", "Bayar via QRIS")
                           + f"<blockquote>📉 Minimal <b>{rp(MIN_DEP)}</b></blockquote>\n<i>Pilih nominal 👇</i>",
                           reply_markup=deposit_kb())


@router.callback_query(F.data == "dep:custom")
async def cb_dep_custom(c: CallbackQuery, state: FSMContext):
    await state.set_state(Dep.amount)
    await c.answer()
    await c.message.answer(head("✏️", "NOMINAL DEPOSIT")
                           + f"<blockquote>Ketik angka saja (min <b>{rp(MIN_DEP)}</b>)</blockquote>\n"
                             "<i>Contoh:</i> <code>25000</code>", reply_markup=input_kb("Contoh: 25000"))


@router.callback_query(F.data.regexp(r"^dep:\d+$"))
async def cb_dep_amount(c: CallbackQuery):
    await c.answer()
    await create_deposit(c.bot, c.message.chat.id, c.from_user.id, int(c.data[4:]))


@router.message(Dep.amount, F.text)
async def got_dep_amount(m: Message, state: FSMContext):
    n = to_int(m.text, 0)
    if n < MIN_DEP or n > MAX_DEP:
        await m.answer(f"⚠️ Nominal harus antara <b>{rp(MIN_DEP)}</b> dan <b>{rp(MAX_DEP)}</b>.")
        return
    await state.clear()
    await m.answer("⏳ <i>Membuat tagihan QRIS…</i>", reply_markup=main_menu(m.from_user.id))
    await create_deposit(m.bot, m.chat.id, m.from_user.id, n)


async def create_deposit(bot, chat_id, uid, amount):
    touch_user(uid, None)
    try:
        r = unwrap(await dipay("/create", amount=amount, ref=f"DEP{uid}-{int(time.time())}",
                               note=f"Deposit {STORE}", fee_by=FEE_BY))
    except ApiError as e:
        await say(bot, chat_id, f"❌ <b>Gagal membuat tagihan</b>\n<blockquote>{esc(e)}</blockquote>", "down")
        return
    inv = pick(r, "id", "invoice_id")
    if not inv:
        await say(bot, chat_id, "❌ Respons Dipay tidak dikenali. Hubungi admin.")
        log.error("respons /create tanpa id: %s", list(r) if isinstance(r, dict) else type(r))
        return
    total = to_int(pick(r, "total"), amount)
    add_deposit(str(inv), uid, amount, total)
    caption = (f"💳 <b>DEPOSIT QRIS</b>\n{DIV}\n"
               + receipt("TAGIHAN", [("ID", inv), ("Saldo masuk", rp(amount)), ("Total bayar", rp(total))])
               + "<blockquote expandable><b>Cara bayar</b>\n1️⃣ Buka e-wallet / m-banking\n2️⃣ Scan QR ini\n"
                 "3️⃣ Bayar sesuai <b>total</b> (termasuk kode unik)</blockquote>\n"
                 "⏱ <i>Berlaku 10 menit. Saldo masuk otomatis setelah dibayar.</i>")
    img = pick(r, "qris_image", "qris", "image")
    try:
        img = str(img)
        raw = await fetch_bytes(img) if img.startswith("http") else base64.b64decode(
            img.split(",", 1)[1] if img.startswith("data:") else img)
        await bot.send_photo(chat_id, BufferedInputFile(raw, filename="qris.png"), caption=caption)
    except Exception:
        log.exception("gagal kirim gambar QRIS")
        await say(bot, chat_id, caption + f"\n\nQR: {esc(img)}")


async def poll_deposits(bot):
    while True:
        try:
            for d in pending_deposits():
                age = time.time() - d["created_at"]
                try:
                    st = norm_status(pick(unwrap(await dipay("/status", id=d["id"])), "status"))
                except ApiError:
                    st = ""
                if st == "paid":
                    if close_deposit(d["id"], "paid"):
                        credit(d["user_id"], d["amount"])
                        await say(bot, d["user_id"],
                                  f"✅ <b>DEPOSIT BERHASIL</b>\n{DIV}\n"
                                  f"<blockquote>➕ <b>{rp(d['amount'])}</b> masuk ke saldo</blockquote>\n"
                                  f"💎 Saldo sekarang: <b>{rp(balance(d['user_id']))}</b>", "heart")
                elif st == "expired" or (st == "pending" and age > 900) or age > 86400:
                    if close_deposit(d["id"], "expired"):
                        await say(bot, d["user_id"], "⌛ <s>Tagihan deposit</s> <b>kedaluwarsa</b>.\n"
                                                     "<i>Buat deposit baru bila perlu.</i>")
        except Exception:
            log.exception("poll_deposits")
        await asyncio.sleep(8)


# ============================ FALLBACK & START ============================

@router.message(F.text)
async def fallback(m: Message):
    await m.answer("🤔 <i>Pilih menu di bawah ya 👇</i>", reply_markup=main_menu(m.from_user.id))


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not (BOT_TOKEN and DITZ_KEY and DIPAY_KEY):
        raise SystemExit("Isi BOT_TOKEN, DITZ_APIKEY, dan DIPAY_APIKEY di file .env")
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)
    tasks = [asyncio.create_task(poll_deposits(bot)), asyncio.create_task(poll_orders(bot))]
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        for t in tasks:
            t.cancel()
        if _session is not None and not _session.closed:
            await _session.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
