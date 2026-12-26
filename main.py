import asyncio
import base64
from datetime import datetime, timedelta
import json
import os
import re
import secrets
import sqlite3
import subprocess
import time
from typing import List, Optional
import urllib.request
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, "bar_pos.db")
BAR_TZ = ZoneInfo("America/New_York")
UTC_TZ = ZoneInfo("UTC")

load_dotenv(os.path.join(BASE_DIR, ".env"))

app = FastAPI()
security = HTTPBasic()

active_event = {"id": None, "type": None, "expires": 0, "meta": None}
tunnel_process = None
active_game_status = "Checking schedule..."
active_team = "none"


def _utc_to_eastern_dt(ts_utc_str: Optional[str]) -> Optional[datetime]:
    if not ts_utc_str:
        return None
    try:
        return datetime.strptime(ts_utc_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC_TZ).astimezone(BAR_TZ)
    except Exception:
        return None


def _utc_to_eastern_str(ts_utc_str: Optional[str], fmt: str = "%m/%d %H:%M") -> str:
    dt = _utc_to_eastern_dt(ts_utc_str)
    return dt.strftime(fmt) if dt else ""


def _utc_to_eastern_date_label(ts_utc_str: Optional[str]) -> Optional[str]:
    dt = _utc_to_eastern_dt(ts_utc_str)
    if not dt:
        return None
    return dt.strftime("%b %d, %Y").replace(" 0", " ")


def _eastern_date_bounds_utc(date_str: Optional[str]):
    """Convert YYYY-MM-DD in America/New_York to (start_utc_str, end_utc_str) inclusive/exclusive."""
    if not date_str:
        return None, None
    clean = date_str.strip()[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", clean):
        return None, None
    try:
        d = datetime.strptime(clean, "%Y-%m-%d")
        start_local = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=BAR_TZ)
        end_local = start_local + timedelta(days=1)
        return (
            start_local.astimezone(UTC_TZ).strftime("%Y-%m-%d %H:%M:%S"),
            end_local.astimezone(UTC_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        )
    except Exception:
        return None, None


def _is_bartender_request(request: Request) -> bool:
    auth_header = request.headers.get("authorization", "")
    if not auth_header.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(auth_header.split(" ", 1)[1].strip()).decode("utf-8")
        username, _, password = decoded.partition(":")
        ok_u = secrets.compare_digest(username, os.getenv("BARTENDER_USER", "admin"))
        ok_p = secrets.compare_digest(password, os.getenv("BARTENDER_PASS", "password"))
        return ok_u and ok_p
    except Exception:
        return False


# --- Centralized Database Helper with WAL & Timeout ---
def get_db():
    conn = sqlite3.connect(DB_FILE, timeout=10.0)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def get_setting(cursor, key: str, default: str = "") -> str:
    cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cursor.fetchone()
    return row[0] if (row and row[0] is not None) else default


def set_setting(cursor, key: str, value: str):
    cursor.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def init_db():
    conn = get_db()
    cursor = conn.cursor()

    # Enable Write-Ahead Logging for fast concurrent reads & writes
    cursor.execute("PRAGMA journal_mode = WAL")
    cursor.execute("PRAGMA synchronous = NORMAL")

    cursor.execute(
        "CREATE TABLE IF NOT EXISTS guests ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, device_id TEXT UNIQUE)"
    )
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS menu ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, item_name TEXT, category TEXT)"
    )
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS orders ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, guest_id INTEGER, menu_id INTEGER, "
        "status TEXT DEFAULT 'pending', timestamp DATETIME DEFAULT CURRENT_TIMESTAMP, "
        "FOREIGN KEY(guest_id) REFERENCES guests(id), FOREIGN KEY(menu_id) REFERENCES menu(id))"
    )
    cursor.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
    cursor.execute("CREATE TABLE IF NOT EXISTS banned_ips (ip TEXT PRIMARY KEY)")
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS keg_history ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "menu_id INTEGER, "
        "item_name TEXT NOT NULL, "
        "category TEXT, "
        "abv TEXT, "
        "calories TEXT, "
        "notes TEXT, "
        "max_pours INTEGER, "
        "pours_remaining INTEGER, "
        "pours_served INTEGER DEFAULT 0, "
        "tracked_orders INTEGER DEFAULT 0, "
        "tapped_at DATETIME, "
        "kicked_at DATETIME DEFAULT CURRENT_TIMESTAMP, "
        "top_drinker TEXT, "
        "top_drinker_count INTEGER DEFAULT 0, "
        "last_pour_guest TEXT)"
    )

    # Schema migrations
    migrations = [
        "ALTER TABLE orders ADD COLUMN custom_item TEXT",
        "ALTER TABLE orders ADD COLUMN reject_reason TEXT",
        "ALTER TABLE orders ADD COLUMN order_note TEXT",
        "ALTER TABLE orders ADD COLUMN custom_abv TEXT",
        "ALTER TABLE orders ADD COLUMN custom_calories TEXT",
        "ALTER TABLE orders ADD COLUMN item_name_snapshot TEXT",
        "ALTER TABLE orders ADD COLUMN abv_snapshot TEXT",
        "ALTER TABLE orders ADD COLUMN calories_snapshot TEXT",
        "ALTER TABLE orders ADD COLUMN keg_history_id INTEGER",
        "ALTER TABLE orders ADD COLUMN round_id TEXT",
        "ALTER TABLE orders ADD COLUMN ordered_by_guest_id INTEGER",
        "ALTER TABLE guests ADD COLUMN is_cut_off INTEGER DEFAULT 0",
        "ALTER TABLE guests ADD COLUMN ip_address TEXT",
        "ALTER TABLE guests ADD COLUMN location TEXT",
        "ALTER TABLE guests ADD COLUMN user_agent TEXT",
        "ALTER TABLE guests ADD COLUMN aliases TEXT DEFAULT ''",
        "ALTER TABLE guests ADD COLUMN real_name TEXT DEFAULT ''",
        "ALTER TABLE menu ADD COLUMN abv TEXT",
        "ALTER TABLE menu ADD COLUMN calories TEXT",
        "ALTER TABLE menu ADD COLUMN notes TEXT",
        "ALTER TABLE menu ADD COLUMN container TEXT",
        "ALTER TABLE menu ADD COLUMN max_pours INTEGER",
        "ALTER TABLE menu ADD COLUMN current_pours INTEGER",
        "ALTER TABLE menu ADD COLUMN is_special INTEGER DEFAULT 0",
        "ALTER TABLE menu ADD COLUMN tapped_at DATETIME",
        "ALTER TABLE menu ADD COLUMN is_archived INTEGER DEFAULT 0",
        "ALTER TABLE menu ADD COLUMN is_secret INTEGER DEFAULT 0",
        "ALTER TABLE orders ADD COLUMN is_secret INTEGER DEFAULT 0",
    ]
    for sql in migrations:
        try:
            cursor.execute(sql)
        except sqlite3.OperationalError:
            pass

    # Backfill tapped_at for existing Draft kegs using their earliest order (or current time)
    cursor.execute(
        """
        UPDATE menu
        SET tapped_at = COALESCE(
            (SELECT MIN(timestamp) FROM orders WHERE orders.menu_id = menu.id AND orders.keg_history_id IS NULL),
            CURRENT_TIMESTAMP
        )
        WHERE container = 'Draft' AND tapped_at IS NULL
        """
    )

    # Table mapping merged/secondary browser device_ids to a canonical guest
    cursor.execute(
        "CREATE TABLE IF NOT EXISTS guest_devices ("
        "device_id TEXT PRIMARY KEY, "
        "guest_id INTEGER NOT NULL, "
        "FOREIGN KEY(guest_id) REFERENCES guests(id))"
    )

    # Performance indexes for frequent polling queries
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_guest_id ON orders(guest_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_menu_id ON orders(menu_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_keg_history_id ON orders(keg_history_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_round_id ON orders(round_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_guests_device_id ON guests(device_id)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_guest_devices_guest_id ON guest_devices(guest_id)")

    # Migrate legacy .txt files into SQLite settings if present
    default_title = "🎄 Ugly Sweater Party Specials"
    title_file = os.path.join(BASE_DIR, "specials_title.txt")
    if os.path.exists(title_file):
        try:
            with open(title_file, "r") as f:
                default_title = f.read().strip() or default_title
            os.remove(title_file)
        except Exception:
            pass

    default_theme = "auto"
    theme_file = os.path.join(BASE_DIR, "theme_mode.txt")
    if os.path.exists(theme_file):
        try:
            with open(theme_file, "r") as f:
                default_theme = f.read().strip() or default_theme
            os.remove(theme_file)
        except Exception:
            pass

    defaults = {
        "daily_code": "",
        "bar_status": "open",
        "tunnel_mode": "auto",
        "specials_title": default_title,
        "theme_mode": default_theme,
        "daily_reset_hour": "5",
        "session_reset_at": "",
        "secret_menu_enabled": "on",
        "secret_menu_code": "420",
    }
    for k, v in defaults.items():
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    cursor.execute("SELECT COUNT(*) FROM menu")
    if cursor.fetchone()[0] == 0:
        default_drinks = [
            ("Labatt Blue", "Beer"),
            ("Southern Tier IPA", "Beer"),
            ("Fattey Beer House Lager", "Beer"),
            ("Vodka Cranberry", "Cocktail"),
            ("Old Fashioned", "Cocktail"),
        ]
        cursor.executemany("INSERT INTO menu (item_name, category) VALUES (?, ?)", default_drinks)

    conn.commit()
    conn.close()


init_db()


# --- Background Game Schedule & Cloudflare Tunnel Manager ---
def _start_tunnel():
    global tunnel_process
    if tunnel_process is not None and tunnel_process.poll() is None:
        return True
    try:
        print("Activating Cloudflare Tunnel...")
        tunnel_process = subprocess.Popen(
            [
                "/usr/local/bin/cloudflared",
                "tunnel",
                "run",
                "--url",
                "http://localhost:80",
                "mafiabasementbar",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception as e:
        print("Failed to start Cloudflare Tunnel:", e)
        tunnel_process = None
        return False


def _stop_tunnel():
    global tunnel_process
    if tunnel_process is not None and tunnel_process.poll() is None:
        try:
            print("Deactivating Cloudflare Tunnel...")
            tunnel_process.terminate()
            tunnel_process.wait(timeout=5)
        except Exception as e:
            print("Error stopping Cloudflare Tunnel:", e)
            try:
                tunnel_process.kill()
            except Exception:
                pass
        finally:
            tunnel_process = None


def _fetch_espn_schedule_sync(now_local: datetime):
    bills_game = False
    sabres_time = None

    try:
        req = urllib.request.Request(
            "https://site.api.espn.com/apis/site/v2/sports/football/nfl/teams/BUF/schedule",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode())
            for event in data.get("events", []):
                game_time = (
                    datetime.strptime(event["date"], "%Y-%m-%dT%H:%MZ")
                    .replace(tzinfo=UTC_TZ)
                    .astimezone(BAR_TZ)
                )
                if game_time.date() == now_local.date():
                    bills_game = True
                    break
    except Exception as e:
        print("Bills API error:", e)

    try:
        req = urllib.request.Request(
            "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/teams/BUF/schedule",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=5) as response:
            data = json.loads(response.read().decode())
            for event in data.get("events", []):
                game_time = (
                    datetime.strptime(event["date"], "%Y-%m-%dT%H:%MZ")
                    .replace(tzinfo=UTC_TZ)
                    .astimezone(BAR_TZ)
                )
                if game_time.date() == now_local.date():
                    sabres_time = game_time
                    break
    except Exception as e:
        print("Sabres API error:", e)

    return bills_game, sabres_time


async def manage_tunnel_schedule():
    global active_game_status, active_team

    while True:
        try:
            now = datetime.now(BAR_TZ)
            bills_game, sabres_time = await asyncio.to_thread(_fetch_espn_schedule_sync, now)

            should_run = False
            status_msg = "No games scheduled today."
            current_team = "none"

            if bills_game:
                current_team = "bills"
                status_msg = "🏈 Bills Game Today"
                if now.hour >= 8:
                    should_run = True
            elif sabres_time:
                current_team = "sabres"
                puck_drop = sabres_time.strftime("%I:%M %p").lstrip("0")
                status_msg = f"🏒 Sabres Game Today ({puck_drop})"
                start_time = sabres_time - timedelta(hours=1)
                end_time = sabres_time + timedelta(hours=5)
                if start_time <= now <= end_time:
                    should_run = True

            active_game_status = status_msg
            active_team = current_team

            conn_db = get_db()
            tunnel_mode = get_setting(conn_db.cursor(), "tunnel_mode", "auto")
            conn_db.close()

            if tunnel_mode == "on":
                should_run = True
            elif tunnel_mode == "off":
                should_run = False

            if should_run:
                await asyncio.to_thread(_start_tunnel)
            else:
                await asyncio.to_thread(_stop_tunnel)

        except Exception as e:
            print("Scheduler loop error:", e)

        await asyncio.sleep(300)


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(manage_tunnel_schedule())


@app.on_event("shutdown")
def shutdown_event():
    _stop_tunnel()


# --- Authentication ---
def verify_bartender(credentials: HTTPBasicCredentials = Depends(security)):
    correct_username = secrets.compare_digest(
        credentials.username, os.getenv("BARTENDER_USER", "admin")
    )
    correct_password = secrets.compare_digest(
        credentials.password, os.getenv("BARTENDER_PASS", "password")
    )
    if not (correct_username and correct_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


# --- Pydantic Models ---
class OrderRequest(BaseModel):
    guest_name: str
    real_name: Optional[str] = None
    device_id: str
    menu_id: Optional[int] = None
    addon_menu_id: Optional[int] = None
    custom_item: Optional[str] = None
    order_note: Optional[str] = None
    custom_abv: Optional[str] = None
    custom_calories: Optional[str] = None
    access_code: Optional[str] = None
    secret_code: Optional[str] = None


class RoundOrderRequest(BaseModel):
    guest_name: str
    real_name: Optional[str] = None
    device_id: str
    menu_id: int
    include_self: bool = True
    guest_ids: List[int] = []
    extra_count: int = 0
    order_note: Optional[str] = None
    access_code: Optional[str] = None


class BartenderRoundRequest(BaseModel):
    menu_id: int
    guest_ids: List[int] = []
    extra_count: int = 0
    order_note: Optional[str] = None


class MenuItemRequest(BaseModel):
    item_name: str
    category: str
    abv: Optional[str] = None
    calories: Optional[str] = None
    notes: Optional[str] = None
    container: Optional[str] = None
    inventory: Optional[int] = None
    max_inventory: Optional[int] = None
    is_secret: Optional[bool] = None


class SecretMenuSettingsRequest(BaseModel):
    enabled: Optional[bool] = None
    code: Optional[str] = None


class RestoreMenuItemRequest(BaseModel):
    inventory: Optional[int] = None
    max_inventory: Optional[int] = None
    reset_full: bool = False


class RejectRequest(BaseModel):
    reason: Optional[str] = None


class NameUpdateRequest(BaseModel):
    new_name: Optional[str] = None
    real_name: Optional[str] = None


class MergeGuestsRequest(BaseModel):
    source_device_id: str
    target_device_id: str


def _resolve_guest_by_device(cursor, device_id: Optional[str]):
    """Resolve a guest by primary device_id or a merged secondary device_id in guest_devices.
    Returns (id, name, primary_device_id, is_cut_off, ip_address, location, user_agent, aliases, real_name) or None.
    """
    if not device_id:
        return None
    cursor.execute(
        "SELECT id, name, device_id, COALESCE(is_cut_off, 0), ip_address, location, user_agent, "
        "COALESCE(aliases, ''), COALESCE(real_name, '') "
        "FROM guests WHERE device_id = ?",
        (device_id,),
    )
    row = cursor.fetchone()
    if row:
        return row
    cursor.execute(
        "SELECT g.id, g.name, g.device_id, COALESCE(g.is_cut_off, 0), g.ip_address, g.location, g.user_agent, "
        "COALESCE(g.aliases, ''), COALESCE(g.real_name, '') "
        "FROM guest_devices gd JOIN guests g ON gd.guest_id = g.id WHERE gd.device_id = ?",
        (device_id,),
    )
    return cursor.fetchone()


class CodeRequest(BaseModel):
    code: str


class StatusRequest(BaseModel):
    bar_status: Optional[str] = None
    tunnel_mode: Optional[str] = None


class AdjustInventoryRequest(BaseModel):
    delta: int


class SpecialsTitleRequest(BaseModel):
    title: str


class ThemeModeRequest(BaseModel):
    theme: str


class SwapKegRequest(BaseModel):
    mode: str = "new"  # "new" | "same" | "retire"
    item_name: Optional[str] = None
    category: Optional[str] = None
    abv: Optional[str] = None
    calories: Optional[str] = None
    notes: Optional[str] = None
    max_inventory: Optional[int] = None
    inventory: Optional[int] = None
    keep_special: bool = False


class ManualKegRequest(BaseModel):
    source: str = "manual"  # "manual" | "tap" | "deleted"
    item_name: str
    category: Optional[str] = "Beer"
    abv: Optional[str] = None
    calories: Optional[str] = None
    notes: Optional[str] = None
    max_pours: Optional[int] = None
    pours_served: Optional[int] = None
    tapped_date: Optional[str] = None  # YYYY-MM-DD
    kicked_date: Optional[str] = None  # YYYY-MM-DD
    top_drinker: Optional[str] = None
    top_drinker_count: Optional[int] = None
    last_pour_guest: Optional[str] = None
    source_menu_id: Optional[int] = None
    source_custom_item: Optional[str] = None


class SessionSettingsRequest(BaseModel):
    daily_reset_hour: int


# --- HTML & Static File Routes ---
@app.get("/")
def serve_phone_menu():
    return FileResponse(os.path.join(BASE_DIR, "menu.html"))


@app.get("/dashboard")
def serve_dashboard():
    return FileResponse(os.path.join(BASE_DIR, "dashboard.html"))


@app.get("/board")
def serve_board():
    return FileResponse(os.path.join(BASE_DIR, "board.html"))


@app.get("/bartender")
def serve_bartender(user: str = Depends(verify_bartender)):
    return FileResponse(os.path.join(BASE_DIR, "bartender.html"))


@app.get("/qrcode_mafiabasementbar.com.png")
def serve_qr():
    return FileResponse(os.path.join(BASE_DIR, "qrcode_mafiabasementbar.com.png"))


def _trigger_shot_time_event(count: int, item_name: str, recipients: List[str], extra_count: int):
    """Flash a celebratory SHOT TIME! overlay on the TV dashboard for rounds of 3+ shots."""
    if count < 3:
        return
    # Never interrupt an active Sabres Goal or Bills Touchdown celebration
    if time.time() < active_event["expires"] and active_event["type"] in ("goal", "touchdown"):
        return
    active_event["id"] = str(time.time())
    active_event["type"] = "shot_time"
    active_event["expires"] = time.time() + 8
    active_event["meta"] = {
        "count": count,
        "item_name": item_name,
        "recipients": recipients,
        "extra_count": extra_count,
    }


# --- Event, Theme & Settings Routes ---
@app.get("/api/event/current")
def get_current_event():
    conn = get_db()
    theme_override = get_setting(conn.cursor(), "theme_mode", "auto")
    conn.close()

    effective_team = active_team if theme_override == "auto" else theme_override
    resp = {"event": None, "id": None, "team": effective_team, "meta": None}
    if time.time() < active_event["expires"]:
        resp["event"] = active_event["type"]
        resp["id"] = active_event["id"]
        resp["meta"] = active_event.get("meta")
    return resp


@app.get("/api/event/trigger/{event_type}")
def trigger_event(event_type: str, user: str = Depends(verify_bartender)):
    active_event["id"] = str(time.time())
    active_event["type"] = event_type
    active_event["expires"] = time.time() + 60
    active_event["meta"] = None
    try:
        url = None
        if event_type == "goal":
            url = os.getenv("SABRES_WEBHOOK_URL")
        elif event_type == "touchdown":
            url = os.getenv("BILLS_WEBHOOK_URL")
        if url:
            urllib.request.urlopen(url, timeout=3)
    except Exception as e:
        print("Webhook failed:", e)
    return {"status": "success", "event": event_type}


@app.get("/api/tunnel/status")
def get_tunnel_status(user: str = Depends(verify_bartender)):
    is_open = tunnel_process is not None and tunnel_process.poll() is None
    return {"is_open": is_open, "message": active_game_status}


@app.get("/api/settings/code")
def get_code(request: Request):
    # Allow direct local LAN displays (/dashboard, /board) without auth,
    # but block public internet Cloudflare Tunnel callers unless authenticated as bartender
    if request.headers.get("cf-connecting-ip") and not _is_bartender_request(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Passcode is only visible on local bar displays")
    conn = get_db()
    code = get_setting(conn.cursor(), "daily_code", "")
    conn.close()
    return {"code": code}


@app.put("/api/settings/code")
def update_code(req: CodeRequest, user: str = Depends(verify_bartender)):
    conn = get_db()
    set_setting(conn.cursor(), "daily_code", req.code.strip())
    conn.commit()
    conn.close()
    return {"status": "success"}


@app.post("/api/verify_code")
def verify_code(req: CodeRequest):
    conn = get_db()
    real_code = get_setting(conn.cursor(), "daily_code", "")
    conn.close()
    if not real_code or req.code.strip().lower() == real_code.lower():
        return {"valid": True}
    return {"valid": False}


@app.get("/api/settings/status")
def get_status():
    conn = get_db()
    rows = (
        conn.cursor()
        .execute("SELECT key, value FROM settings WHERE key IN ('bar_status', 'tunnel_mode')")
        .fetchall()
    )
    conn.close()
    return {r[0]: r[1] for r in rows}


@app.put("/api/settings/status")
def update_status(req: StatusRequest, user: str = Depends(verify_bartender)):
    conn = get_db()
    c = conn.cursor()
    if req.bar_status:
        set_setting(c, "bar_status", req.bar_status)
    if req.tunnel_mode:
        set_setting(c, "tunnel_mode", req.tunnel_mode)
        if req.tunnel_mode == "on":
            _start_tunnel()
        elif req.tunnel_mode == "off":
            _stop_tunnel()
    conn.commit()
    conn.close()
    return {"status": "success"}


@app.get("/api/settings/specials_title")
def get_specials_title():
    conn = get_db()
    title = get_setting(conn.cursor(), "specials_title", "🎄 Ugly Sweater Party Specials")
    conn.close()
    return {"title": title or "⭐ Bartender's Specials"}


@app.put("/api/settings/specials_title")
def set_specials_title(req: SpecialsTitleRequest, user: str = Depends(verify_bartender)):
    clean_title = req.title.strip() or "⭐ Bartender's Specials"
    conn = get_db()
    set_setting(conn.cursor(), "specials_title", clean_title)
    conn.commit()
    conn.close()
    return {"status": "success", "title": clean_title}


def _check_secret_code(cursor, candidate: Optional[str]) -> bool:
    if get_setting(cursor, "secret_menu_enabled", "on") != "on":
        return False
    real_secret = (get_setting(cursor, "secret_menu_code", "420") or "").strip().lower()
    cand = (candidate or "").strip().lower()
    if not real_secret or not cand:
        return False
    return secrets.compare_digest(cand, real_secret)


@app.get("/api/settings/secret_menu")
def get_secret_menu_settings(request: Request):
    conn = get_db()
    cursor = conn.cursor()
    enabled = get_setting(cursor, "secret_menu_enabled", "on") == "on"
    cursor.execute("SELECT COUNT(*) FROM menu WHERE COALESCE(is_secret, 0) = 1 AND COALESCE(is_archived, 0) = 0")
    has_items = (cursor.fetchone()[0] or 0) > 0
    resp = {"enabled": enabled, "has_items": has_items}
    if _is_bartender_request(request):
        resp["code"] = get_setting(cursor, "secret_menu_code", "420")
    conn.close()
    return resp


@app.put("/api/settings/secret_menu")
def update_secret_menu_settings(req: SecretMenuSettingsRequest, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    if req.enabled is not None:
        set_setting(cursor, "secret_menu_enabled", "on" if req.enabled else "off")
    if req.code is not None:
        clean_code = req.code.strip()
        if not clean_code:
            conn.close()
            raise HTTPException(status_code=400, detail="Secret menu code cannot be blank")
        set_setting(cursor, "secret_menu_code", clean_code)
    conn.commit()
    enabled = get_setting(cursor, "secret_menu_enabled", "on") == "on"
    code = get_setting(cursor, "secret_menu_code", "420")
    conn.close()
    return {"status": "success", "enabled": enabled, "code": code}


@app.post("/api/secret_menu/unlock")
def unlock_secret_menu(req: CodeRequest):
    conn = get_db()
    cursor = conn.cursor()
    if get_setting(cursor, "secret_menu_enabled", "on") != "on":
        conn.close()
        return {"valid": False, "message": "The back room is closed tonight."}
    if not _check_secret_code(cursor, req.code):
        conn.close()
        return {"valid": False, "message": "Wrong word. Nothing to see here..."}

    cursor.execute(
        "SELECT id, item_name, category, abv, calories, notes, container, "
        "current_pours, max_pours, is_special, tapped_at, COALESCE(is_archived, 0), COALESCE(is_secret, 0) "
        "FROM menu WHERE COALESCE(is_secret, 0) = 1 AND COALESCE(is_archived, 0) = 0 "
        "ORDER BY item_name ASC"
    )
    items = [
        {
            "id": row[0],
            "item_name": row[1],
            "category": row[2],
            "abv": row[3],
            "calories": row[4],
            "notes": row[5],
            "container": row[6],
            "current_pours": row[7],
            "max_pours": row[8],
            "is_special": False,
            "tapped_at": _utc_to_eastern_date_label(row[10]),
            "is_archived": bool(row[11]),
            "is_secret": True,
        }
        for row in cursor.fetchall()
    ]
    conn.close()
    return {"valid": True, "items": items}


@app.get("/api/settings/theme")
def get_theme_setting():
    conn = get_db()
    theme = get_setting(conn.cursor(), "theme_mode", "auto")
    conn.close()
    return {"theme": theme}


@app.put("/api/settings/theme")
def set_theme_setting(req: ThemeModeRequest, user: str = Depends(verify_bartender)):
    clean = req.theme.strip().lower()
    if clean not in ("auto", "christmas", "bills", "sabres", "bluejays", "none"):
        clean = "auto"
    conn = get_db()
    set_setting(conn.cursor(), "theme_mode", clean)
    conn.commit()
    conn.close()
    return {"status": "success", "theme": clean}


# --- Bar Day & Session Reset Helpers (America/New_York) ---
def _get_session_info(cursor, now_utc: Optional[datetime] = None):
    raw_hour = get_setting(cursor, "daily_reset_hour", "5")
    try:
        reset_hour = int(raw_hour)
        if not (0 <= reset_hour <= 23):
            reset_hour = 5
    except (ValueError, TypeError):
        reset_hour = 5

    now_local = (now_utc.astimezone(BAR_TZ) if now_utc else datetime.now(BAR_TZ))
    cutoff_today = now_local.replace(hour=reset_hour, minute=0, second=0, microsecond=0)
    bar_day_start_local = cutoff_today if now_local >= cutoff_today else (cutoff_today - timedelta(days=1))
    bar_day_start_utc = bar_day_start_local.astimezone(UTC_TZ).strftime("%Y-%m-%d %H:%M:%S")

    manual_reset_utc = get_setting(cursor, "session_reset_at", "").strip()
    is_manual = False
    effective_start_utc = bar_day_start_utc
    effective_start_local_dt = bar_day_start_local

    if manual_reset_utc and len(manual_reset_utc) >= 19 and manual_reset_utc > bar_day_start_utc:
        try:
            manual_dt = datetime.strptime(manual_reset_utc[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC_TZ)
            effective_start_utc = manual_reset_utc[:19]
            effective_start_local_dt = manual_dt.astimezone(BAR_TZ)
            is_manual = True
        except ValueError:
            pass

    effective_label = effective_start_local_dt.strftime("%b %d, %I:%M %p %Z").replace(" 0", " ")
    return {
        "daily_reset_hour": reset_hour,
        "bar_day_start_utc": bar_day_start_utc,
        "session_reset_at": manual_reset_utc or None,
        "effective_start_utc": effective_start_utc,
        "effective_start_local": effective_label,
        "is_manual_session": is_manual,
    }


@app.get("/api/settings/session")
def get_session_settings():
    conn = get_db()
    info = _get_session_info(conn.cursor())
    conn.close()
    return info


@app.put("/api/settings/session")
def update_session_settings(req: SessionSettingsRequest, user: str = Depends(verify_bartender)):
    if not (0 <= req.daily_reset_hour <= 23):
        raise HTTPException(status_code=400, detail="Reset hour must be between 0 and 23")
    conn = get_db()
    cursor = conn.cursor()
    set_setting(cursor, "daily_reset_hour", str(req.daily_reset_hour))
    conn.commit()
    info = _get_session_info(cursor)
    conn.close()
    return {"status": "success", **info}


@app.post("/api/settings/session/reset")
def reset_tonight_session(user: str = Depends(verify_bartender)):
    now_utc_str = datetime.now(UTC_TZ).strftime("%Y-%m-%d %H:%M:%S")
    conn = get_db()
    cursor = conn.cursor()
    set_setting(cursor, "session_reset_at", now_utc_str)
    conn.commit()
    info = _get_session_info(cursor)
    conn.close()
    return {"status": "success", **info}


# --- Keg Helper Utilities ---
def _format_local_date(ts_str: Optional[str]) -> Optional[str]:
    if not ts_str:
        return None
    try:
        dt = datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%b %d, %Y").replace(" 0", " ")
    except Exception:
        return ts_str


def _calc_days_between(start_str: Optional[str], end_str: Optional[str]) -> Optional[int]:
    if not start_str or not end_str:
        return None
    try:
        t1 = datetime.strptime(start_str[:19], "%Y-%m-%d %H:%M:%S")
        t2 = datetime.strptime(end_str[:19], "%Y-%m-%d %H:%M:%S")
        days = int((t2 - t1).total_seconds() // 86400)
        return max(0, days)
    except Exception:
        return None


def _compute_active_keg_stats(cursor, item_id: int, max_pours, current_pours, tapped_at):
    cursor.execute(
        """
        SELECT COUNT(*)
        FROM orders
        WHERE menu_id = ? AND keg_history_id IS NULL AND status = 'served'
        """,
        (item_id,),
    )
    tracked_orders = cursor.fetchone()[0] or 0

    cursor.execute(
        """
        SELECT guests.name, COUNT(orders.id) as cnt
        FROM orders
        JOIN guests ON orders.guest_id = guests.id
        WHERE orders.menu_id = ? AND orders.keg_history_id IS NULL AND orders.status = 'served'
        GROUP BY guests.id
        ORDER BY cnt DESC, MAX(orders.timestamp) ASC
        LIMIT 1
        """,
        (item_id,),
    )
    top_row = cursor.fetchone()
    top_drinker = top_row[0] if top_row else None
    top_drinker_count = top_row[1] if top_row else 0

    cursor.execute(
        """
        SELECT guests.name
        FROM orders
        JOIN guests ON orders.guest_id = guests.id
        WHERE orders.menu_id = ? AND orders.keg_history_id IS NULL AND orders.status = 'served'
        ORDER BY orders.timestamp DESC, orders.id DESC
        LIMIT 1
        """,
        (item_id,),
    )
    last_row = cursor.fetchone()
    last_pour_guest = last_row[0] if last_row else None

    effective_tapped_at = tapped_at
    if not effective_tapped_at:
        cursor.execute(
            "SELECT MIN(timestamp) FROM orders WHERE menu_id = ? AND keg_history_id IS NULL",
            (item_id,),
        )
        min_row = cursor.fetchone()
        effective_tapped_at = min_row[0] if (min_row and min_row[0]) else None

    pours_by_level = 0
    if max_pours is not None and current_pours is not None:
        pours_by_level = max(0, max_pours - current_pours)
    pours_served = max(tracked_orders, pours_by_level)

    return {
        "tracked_orders": tracked_orders,
        "pours_served": pours_served,
        "top_drinker": top_drinker,
        "top_drinker_count": top_drinker_count,
        "last_pour_guest": last_pour_guest,
        "tapped_at_utc": effective_tapped_at,
    }


# --- Menu & Inventory Routes ---
@app.get("/menu")
def get_menu(request: Request, include_archived: bool = False):
    is_bartender = _is_bartender_request(request)
    conn = get_db()
    cursor = conn.cursor()
    conditions = []
    if not include_archived:
        conditions.append("COALESCE(is_archived, 0) = 0")
    if not is_bartender:
        conditions.append("COALESCE(is_secret, 0) = 0")
    where_sql = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    cursor.execute(
        "SELECT id, item_name, category, abv, calories, notes, container, "
        "current_pours, max_pours, is_special, tapped_at, COALESCE(is_archived, 0), COALESCE(is_secret, 0) "
        "FROM menu" + where_sql
    )
    drinks = [
        {
            "id": row[0],
            "item_name": row[1],
            "category": row[2],
            "abv": row[3],
            "calories": row[4],
            "notes": row[5],
            "container": row[6],
            "current_pours": row[7],
            "max_pours": row[8],
            "is_special": bool(row[9]) if row[9] else False,
            "tapped_at": _utc_to_eastern_date_label(row[10]),
            "is_archived": bool(row[11]),
            "is_secret": bool(row[12]),
        }
        for row in cursor.fetchall()
    ]
    conn.close()
    return {"menu": drinks}


@app.post("/api/menu")
def add_menu_item(item: MenuItemRequest, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    max_p = item.max_inventory if item.max_inventory is not None else item.inventory
    curr_p = item.inventory if item.inventory is not None else max_p
    is_sec = 1 if (item.is_secret if item.is_secret is not None else (item.category == "THC")) else 0
    if item.container == "Draft":
        cursor.execute(
            "INSERT INTO menu (item_name, category, abv, calories, notes, container, max_pours, current_pours, is_secret, tapped_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)",
            (item.item_name, item.category, item.abv, item.calories, item.notes, item.container, max_p, curr_p, is_sec),
        )
    else:
        cursor.execute(
            "INSERT INTO menu (item_name, category, abv, calories, notes, container, max_pours, current_pours, is_secret) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (item.item_name, item.category, item.abv, item.calories, item.notes, item.container, max_p, curr_p, is_sec),
        )
    conn.commit()
    conn.close()
    return {"message": "Menu item added"}


@app.put("/api/menu/{item_id}")
def edit_menu_item(item_id: int, item: MenuItemRequest, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT max_pours, current_pours, tapped_at, COALESCE(is_secret, 0), COALESCE(is_special, 0) FROM menu WHERE id=?", (item_id,))
    row = cursor.fetchone()
    existing_max = row[0] if row else None
    existing_curr = row[1] if row else None
    existing_tapped = row[2] if row else None
    existing_secret = row[3] if row else 0
    existing_special = row[4] if row else 0
    is_sec = (1 if item.is_secret else 0) if item.is_secret is not None else existing_secret
    is_spec = 0 if is_sec else existing_special

    if item.inventory is not None or item.max_inventory is not None:
        max_p = (
            item.max_inventory
            if item.max_inventory is not None
            else (existing_max if existing_max is not None else item.inventory)
        )
        curr_p = (
            item.inventory
            if item.inventory is not None
            else (existing_curr if existing_curr is not None else max_p)
        )
        if item.container in ("Can", "Bottle", "Edible") and curr_p is not None and max_p is not None and curr_p > max_p:
            max_p = curr_p
        if item.container == "Draft" and not existing_tapped:
            cursor.execute(
                "UPDATE menu SET item_name=?, category=?, abv=?, calories=?, notes=?, "
                "container=?, max_pours=?, current_pours=?, is_secret=?, is_special=?, tapped_at=CURRENT_TIMESTAMP WHERE id=?",
                (item.item_name, item.category, item.abv, item.calories, item.notes, item.container, max_p, curr_p, is_sec, is_spec, item_id),
            )
        else:
            cursor.execute(
                "UPDATE menu SET item_name=?, category=?, abv=?, calories=?, notes=?, "
                "container=?, max_pours=?, current_pours=?, is_secret=?, is_special=? WHERE id=?",
                (item.item_name, item.category, item.abv, item.calories, item.notes, item.container, max_p, curr_p, is_sec, is_spec, item_id),
            )
    else:
        cursor.execute(
            "UPDATE menu SET item_name=?, category=?, abv=?, calories=?, notes=?, container=?, is_secret=?, is_special=? WHERE id=?",
            (item.item_name, item.category, item.abv, item.calories, item.notes, item.container, is_sec, is_spec, item_id),
        )
    conn.commit()
    conn.close()
    return {"message": "Menu item updated"}


@app.post("/api/menu/{item_id}/toggle_secret")
def toggle_secret_menu_item(item_id: int, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT COALESCE(is_secret, 0) FROM menu WHERE id = ?", (item_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Menu item not found")
    new_val = 0 if row[0] else 1
    if new_val:
        cursor.execute("UPDATE menu SET is_secret = 1, is_special = 0 WHERE id = ?", (item_id,))
    else:
        cursor.execute("UPDATE menu SET is_secret = 0 WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"status": "success", "is_secret": bool(new_val)}


@app.delete("/api/menu/{item_id}")
def delete_menu_item(item_id: int, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT item_name, abv, calories FROM menu WHERE id = ?", (item_id,))
    row = cursor.fetchone()
    if row:
        cursor.execute(
            """
            UPDATE orders
            SET item_name_snapshot = COALESCE(item_name_snapshot, ?),
                abv_snapshot = COALESCE(abv_snapshot, ?),
                calories_snapshot = COALESCE(calories_snapshot, ?)
            WHERE menu_id = ? AND custom_item IS NULL
            """,
            (row[0], row[1], row[2], item_id),
        )
    cursor.execute("DELETE FROM menu WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"message": "Menu item deleted"}


@app.post("/api/menu/{item_id}/archive")
def archive_menu_item(item_id: int, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id FROM menu WHERE id = ?", (item_id,))
    if not cursor.fetchone():
        conn.close()
        raise HTTPException(status_code=404, detail="Menu item not found")
    cursor.execute("UPDATE menu SET is_archived = 1, is_special = 0 WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"status": "success", "is_archived": True}


@app.post("/api/menu/{item_id}/restore")
def restore_menu_item(
    item_id: int,
    req: Optional[RestoreMenuItemRequest] = None,
    user: str = Depends(verify_bartender),
):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT current_pours, max_pours, container FROM menu WHERE id = ?", (item_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Menu item not found")

    curr_p, max_p, container = row[0], row[1], row[2]
    if req is not None:
        if req.max_inventory is not None:
            max_p = max(0, req.max_inventory)
        if req.reset_full and max_p is not None:
            curr_p = max_p
        elif req.inventory is not None:
            curr_p = max(0, req.inventory)
            if max_p is None or (container in ("Can", "Bottle") and curr_p > max_p):
                max_p = curr_p
            elif max_p is not None and curr_p > max_p:
                max_p = curr_p

    cursor.execute(
        "UPDATE menu SET is_archived = 0, current_pours = ?, max_pours = ? WHERE id = ?",
        (curr_p, max_p, item_id),
    )
    conn.commit()
    conn.close()
    return {"status": "success", "is_archived": False, "current_pours": curr_p, "max_pours": max_p}


@app.post("/api/menu/{item_id}/reset_keg")
def reset_keg(item_id: int, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE menu SET current_pours = max_pours WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return {"message": "Keg reset"}


@app.get("/api/menu/{item_id}/keg_stats")
def get_active_keg_stats(item_id: int, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, item_name, category, abv, calories, notes, container, max_pours, current_pours, "
        "tapped_at, strftime('%Y-%m-%d %H:%M:%S', tapped_at, 'localtime'), "
        "strftime('%Y-%m-%d %H:%M:%S', CURRENT_TIMESTAMP, 'localtime') "
        "FROM menu WHERE id = ?",
        (item_id,),
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Menu item not found")

    stats = _compute_active_keg_stats(cursor, item_id, row[7], row[8], row[9])
    tapped_local = row[10]
    if not tapped_local and stats["tapped_at_utc"]:
        cursor.execute("SELECT strftime('%Y-%m-%d %H:%M:%S', ?, 'localtime')", (stats["tapped_at_utc"],))
        tapped_local = cursor.fetchone()[0]
    now_local = row[11]
    conn.close()

    return {
        "id": row[0],
        "item_name": row[1],
        "category": row[2],
        "abv": row[3],
        "calories": row[4],
        "notes": row[5],
        "container": row[6],
        "max_pours": row[7],
        "current_pours": row[8],
        "tracked_orders": stats["tracked_orders"],
        "pours_served": stats["pours_served"],
        "top_drinker": stats["top_drinker"],
        "top_drinker_count": stats["top_drinker_count"],
        "last_pour_guest": stats["last_pour_guest"],
        "tapped_at": _format_local_date(tapped_local),
        "days_on_tap": _calc_days_between(tapped_local, now_local),
    }


@app.post("/api/menu/{item_id}/swap_keg")
def swap_keg(item_id: int, req: SwapKegRequest, user: str = Depends(verify_bartender)):
    mode = (req.mode or "new").strip().lower()
    if mode not in ("new", "same", "retire"):
        raise HTTPException(status_code=400, detail="Invalid swap mode")
    if mode == "new" and (not req.item_name or not req.item_name.strip()):
        raise HTTPException(status_code=400, detail="New beer name is required")

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT item_name, category, abv, calories, notes, container, max_pours, current_pours, tapped_at, is_special "
        "FROM menu WHERE id = ?",
        (item_id,),
    )
    row = cursor.fetchone()
    if not row:
        conn.close()
        raise HTTPException(status_code=404, detail="Menu item not found")

    old_name, old_cat, old_abv, old_cal, old_notes, old_container, old_max, old_curr, old_tapped, old_special = row
    stats = _compute_active_keg_stats(cursor, item_id, old_max, old_curr, old_tapped)
    tapped_utc = stats["tapped_at_utc"]

    # 1. Archive the outgoing keg into keg_history
    cursor.execute(
        """
        INSERT INTO keg_history (
            menu_id, item_name, category, abv, calories, notes,
            max_pours, pours_remaining, pours_served, tracked_orders,
            tapped_at, kicked_at, top_drinker, top_drinker_count, last_pour_guest
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), CURRENT_TIMESTAMP, ?, ?, ?)
        """,
        (
            item_id,
            old_name,
            old_cat,
            old_abv,
            old_cal,
            old_notes,
            old_max,
            old_curr,
            stats["pours_served"],
            stats["tracked_orders"],
            tapped_utc,
            stats["top_drinker"],
            stats["top_drinker_count"],
            stats["last_pour_guest"],
        ),
    )
    archived_id = cursor.lastrowid

    # 2. Freeze historical orders from this keg run so they permanently keep old name/ABV/calories
    cursor.execute(
        """
        UPDATE orders
        SET item_name_snapshot = COALESCE(item_name_snapshot, ?),
            abv_snapshot = COALESCE(abv_snapshot, ?),
            calories_snapshot = COALESCE(calories_snapshot, ?),
            keg_history_id = ?
        WHERE menu_id = ? AND keg_history_id IS NULL
        """,
        (old_name, old_abv, old_cal, archived_id, item_id),
    )

    # 3. Update or retire the menu slot
    if mode == "retire":
        cursor.execute("DELETE FROM menu WHERE id = ?", (item_id,))
    elif mode == "same":
        new_max = req.max_inventory if req.max_inventory is not None else old_max
        new_curr = req.inventory if req.inventory is not None else new_max
        cursor.execute(
            "UPDATE menu SET max_pours = ?, current_pours = ?, tapped_at = CURRENT_TIMESTAMP WHERE id = ?",
            (new_max, new_curr, item_id),
        )
    else:
        new_name = req.item_name.strip()
        new_cat = (req.category or old_cat or "Beer").strip()
        new_max = req.max_inventory if req.max_inventory is not None else (req.inventory if req.inventory is not None else old_max)
        new_curr = req.inventory if req.inventory is not None else new_max
        new_special = 1 if req.keep_special else 0
        cursor.execute(
            """
            UPDATE menu
            SET item_name = ?, category = ?, abv = ?, calories = ?, notes = ?,
                container = 'Draft', max_pours = ?, current_pours = ?,
                is_special = ?, tapped_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                new_name,
                new_cat,
                req.abv.strip() if req.abv else None,
                req.calories.strip() if req.calories else None,
                req.notes.strip() if req.notes else None,
                new_max,
                new_curr,
                new_special,
                item_id,
            ),
        )

    conn.commit()
    conn.close()
    return {
        "status": "success",
        "mode": mode,
        "archived_keg_id": archived_id,
        "archived_name": old_name,
        "pours_served": stats["pours_served"],
    }


@app.get("/api/kegs/history")
def get_keg_history():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, item_name, category, abv, calories, notes,
               max_pours, pours_remaining, pours_served, tracked_orders,
               strftime('%Y-%m-%d %H:%M:%S', tapped_at, 'localtime'),
               strftime('%Y-%m-%d %H:%M:%S', kicked_at, 'localtime'),
               top_drinker, top_drinker_count, last_pour_guest
        FROM keg_history
        ORDER BY kicked_at DESC, id DESC
        """
    )
    rows = cursor.fetchall()

    kegs = []
    total_pours = 0
    kicker_counts = {}
    for r in rows:
        pours = r[8] or 0
        total_pours += pours
        if r[14]:
            kicker_counts[r[14]] = kicker_counts.get(r[14], 0) + 1
        kegs.append(
            {
                "id": r[0],
                "item_name": r[1],
                "category": r[2],
                "abv": r[3],
                "calories": r[4],
                "notes": r[5],
                "max_pours": r[6],
                "pours_remaining": r[7],
                "pours_served": pours,
                "tracked_orders": r[9] or 0,
                "tapped_at": _format_local_date(r[10]),
                "kicked_at": _format_local_date(r[11]),
                "days_on_tap": _calc_days_between(r[10], r[11]),
                "top_drinker": r[12],
                "top_drinker_count": r[13] or 0,
                "last_pour_guest": r[14],
            }
        )

    # All-time archived draft MVP across retired kegs
    cursor.execute(
        """
        SELECT guests.name, COUNT(orders.id) as cnt
        FROM orders
        JOIN guests ON orders.guest_id = guests.id
        WHERE orders.keg_history_id IS NOT NULL AND orders.status = 'served'
        GROUP BY guests.id
        ORDER BY cnt DESC
        LIMIT 1
        """
    )
    mvp_row = cursor.fetchone()
    mvp_drinker = {"name": mvp_row[0], "pours": mvp_row[1]} if mvp_row else None
    if not mvp_drinker and kegs:
        manual_mvp = {}
        for k in kegs:
            if k["top_drinker"] and k["top_drinker_count"]:
                manual_mvp[k["top_drinker"]] = manual_mvp.get(k["top_drinker"], 0) + k["top_drinker_count"]
        if manual_mvp:
            m_name, m_cnt = max(manual_mvp.items(), key=lambda x: x[1])
            mvp_drinker = {"name": m_name, "pours": m_cnt}

    top_kicker = None
    if kicker_counts:
        k_name, k_cnt = max(kicker_counts.items(), key=lambda x: x[1])
        top_kicker = {"name": k_name, "kicks": k_cnt}

    conn.close()
    return {
        "kegs": kegs,
        "summary": {
            "total_kegs": len(kegs),
            "total_pours": total_pours,
            "mvp_drinker": mvp_drinker,
            "top_kicker": top_kicker,
        },
    }


def _date_to_utc_ts(cursor, date_str: Optional[str]) -> Optional[str]:
    if not date_str:
        return None
    clean = date_str.strip()[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", clean):
        return None
    # Use local noon so timezone conversion never shifts the calendar date
    cursor.execute("SELECT datetime(?, 'utc')", (f"{clean} 12:00:00",))
    row = cursor.fetchone()
    return row[0] if row else None


def _compute_backfill_stats(
    cursor,
    source: str,
    menu_id: Optional[int],
    custom_item: Optional[str],
    start_date: Optional[str],
    end_date: Optional[str],
):
    where_parts = ["orders.keg_history_id IS NULL"]
    params = []

    if source == "tap":
        if menu_id is None:
            return None
        where_parts.append("orders.menu_id = ?")
        params.append(menu_id)
    elif source == "deleted":
        if not custom_item:
            return None
        where_parts.append("orders.custom_item = ?")
        params.append(custom_item)
    else:
        return None

    if start_date and re.match(r"^\d{4}-\d{2}-\d{2}$", start_date.strip()[:10]):
        where_parts.append("DATE(orders.timestamp, 'localtime') >= ?")
        params.append(start_date.strip()[:10])
    if end_date and re.match(r"^\d{4}-\d{2}-\d{2}$", end_date.strip()[:10]):
        where_parts.append("DATE(orders.timestamp, 'localtime') <= ?")
        params.append(end_date.strip()[:10])

    where_sql = " AND ".join(where_parts)
    served_where = where_sql + " AND orders.status = 'served'"

    cursor.execute(
        f"SELECT COUNT(*), MIN(orders.timestamp), MAX(orders.timestamp), "
        f"MIN(DATE(orders.timestamp, 'localtime')), MAX(DATE(orders.timestamp, 'localtime')) "
        f"FROM orders WHERE {served_where}",
        params,
    )
    cnt, min_ts, max_ts, first_date, last_date = cursor.fetchone()
    cnt = cnt or 0

    cursor.execute(
        f"""
        SELECT guests.name, COUNT(orders.id) as cnt
        FROM orders
        JOIN guests ON orders.guest_id = guests.id
        WHERE {served_where}
        GROUP BY guests.id
        ORDER BY cnt DESC, MAX(orders.timestamp) ASC
        LIMIT 1
        """,
        params,
    )
    top_row = cursor.fetchone()

    cursor.execute(
        f"""
        SELECT guests.name
        FROM orders
        JOIN guests ON orders.guest_id = guests.id
        WHERE {served_where}
        ORDER BY orders.timestamp DESC, orders.id DESC
        LIMIT 1
        """,
        params,
    )
    last_row = cursor.fetchone()

    return {
        "where_sql": where_sql,
        "params": params,
        "tracked_orders": cnt,
        "min_ts_utc": min_ts,
        "max_ts_utc": max_ts,
        "first_date": first_date,
        "last_date": last_date,
        "top_drinker": top_row[0] if top_row else None,
        "top_drinker_count": top_row[1] if top_row else 0,
        "last_pour_guest": last_row[0] if last_row else None,
    }


@app.get("/api/kegs/backfill_sources")
def get_keg_backfill_sources(user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()

    # Active Draft taps with unarchived pour breakdown by date
    cursor.execute(
        "SELECT id, item_name, max_pours, current_pours FROM menu WHERE container = 'Draft' ORDER BY id ASC"
    )
    taps = []
    for m_id, m_name, m_max, m_curr in cursor.fetchall():
        cursor.execute(
            """
            SELECT DATE(timestamp, 'localtime') as d, COUNT(*) as cnt
            FROM orders
            WHERE menu_id = ? AND keg_history_id IS NULL AND status = 'served'
            GROUP BY d
            ORDER BY d ASC
            """,
            (m_id,),
        )
        day_rows = cursor.fetchall()
        days = [{"date": r[0], "pours": r[1]} for r in day_rows if r[0]]
        total_unarchived = sum(d["pours"] for d in days)
        taps.append(
            {
                "id": m_id,
                "item_name": m_name,
                "max_pours": m_max,
                "current_pours": m_curr,
                "unarchived_pours": total_unarchived,
                "first_date": days[0]["date"] if days else None,
                "last_date": days[-1]["date"] if days else None,
                "days": days,
            }
        )

    # Deleted / custom_item drinks in orders that aren't linked to any archived keg yet
    cursor.execute(
        """
        SELECT custom_item, COUNT(*) as cnt,
               MIN(DATE(timestamp, 'localtime')) as first_d,
               MAX(DATE(timestamp, 'localtime')) as last_d
        FROM orders
        WHERE custom_item IS NOT NULL AND TRIM(custom_item) != ''
          AND keg_history_id IS NULL AND status = 'served'
        GROUP BY custom_item
        ORDER BY cnt DESC, first_d ASC
        """
    )
    deleted_drinks = [
        {"name": r[0], "pours": r[1], "first_date": r[2], "last_date": r[3]}
        for r in cursor.fetchall()
    ]

    conn.close()
    return {"taps": taps, "deleted_drinks": deleted_drinks}


@app.get("/api/kegs/backfill_preview")
def preview_keg_backfill(
    source: str,
    menu_id: Optional[int] = None,
    custom_item: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    user: str = Depends(verify_bartender),
):
    conn = get_db()
    cursor = conn.cursor()
    stats = _compute_backfill_stats(cursor, source, menu_id, custom_item, start_date, end_date)
    conn.close()
    if not stats:
        return {
            "tracked_orders": 0,
            "first_date": None,
            "last_date": None,
            "top_drinker": None,
            "top_drinker_count": 0,
            "last_pour_guest": None,
        }
    return {
        "tracked_orders": stats["tracked_orders"],
        "first_date": stats["first_date"],
        "last_date": stats["last_date"],
        "top_drinker": stats["top_drinker"],
        "top_drinker_count": stats["top_drinker_count"],
        "last_pour_guest": stats["last_pour_guest"],
    }


@app.post("/api/kegs/history")
def log_past_keg(req: ManualKegRequest, user: str = Depends(verify_bartender)):
    clean_name = (req.item_name or "").strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Beer name is required")

    source = (req.source or "manual").strip().lower()
    if source not in ("manual", "tap", "deleted"):
        raise HTTPException(status_code=400, detail="Invalid source")

    conn = get_db()
    cursor = conn.cursor()

    clean_cat = (req.category or "Beer").strip() or "Beer"
    clean_abv = req.abv.strip() if req.abv else None
    clean_cal = req.calories.strip() if req.calories else None
    clean_notes = req.notes.strip() if req.notes else None

    tapped_utc = _date_to_utc_ts(cursor, req.tapped_date)
    kicked_utc = _date_to_utc_ts(cursor, req.kicked_date)

    tracked_orders = 0
    top_drinker = req.top_drinker.strip() if req.top_drinker else None
    top_drinker_count = req.top_drinker_count or 0
    last_pour_guest = req.last_pour_guest.strip() if req.last_pour_guest else None
    backfill_stats = None

    if source in ("tap", "deleted"):
        backfill_stats = _compute_backfill_stats(
            cursor,
            source,
            req.source_menu_id,
            req.source_custom_item,
            req.tapped_date,
            req.kicked_date,
        )
        if not backfill_stats or backfill_stats["tracked_orders"] == 0:
            conn.close()
            raise HTTPException(
                status_code=400,
                detail="No matching unarchived served orders found for that selection/date range.",
            )
        tracked_orders = backfill_stats["tracked_orders"]
        if not tapped_utc:
            tapped_utc = backfill_stats["min_ts_utc"]
        if not kicked_utc:
            kicked_utc = backfill_stats["max_ts_utc"]
        if not top_drinker:
            top_drinker = backfill_stats["top_drinker"]
            top_drinker_count = backfill_stats["top_drinker_count"]
        if not last_pour_guest:
            last_pour_guest = backfill_stats["last_pour_guest"]

    pours_served = req.pours_served if req.pours_served is not None else (
        tracked_orders if tracked_orders > 0 else (req.max_pours or 0)
    )
    max_pours = req.max_pours
    pours_remaining = max(0, max_pours - pours_served) if (max_pours is not None and max_pours >= pours_served) else 0

    cursor.execute(
        """
        INSERT INTO keg_history (
            menu_id, item_name, category, abv, calories, notes,
            max_pours, pours_remaining, pours_served, tracked_orders,
            tapped_at, kicked_at, top_drinker, top_drinker_count, last_pour_guest
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), COALESCE(?, CURRENT_TIMESTAMP), ?, ?, ?)
        """,
        (
            req.source_menu_id if source == "tap" else None,
            clean_name,
            clean_cat,
            clean_abv,
            clean_cal,
            clean_notes,
            max_pours,
            pours_remaining,
            pours_served,
            tracked_orders,
            tapped_utc,
            kicked_utc,
            top_drinker,
            top_drinker_count,
            last_pour_guest,
        ),
    )
    new_keg_id = cursor.lastrowid

    # Retroactively link & snapshot matching historical orders
    if source == "tap" and backfill_stats:
        cursor.execute(
            f"""
            UPDATE orders
            SET item_name_snapshot = ?,
                abv_snapshot = COALESCE(?, abv_snapshot),
                calories_snapshot = COALESCE(?, calories_snapshot),
                keg_history_id = ?
            WHERE {backfill_stats['where_sql']}
            """,
            [clean_name, clean_abv, clean_cal, new_keg_id] + backfill_stats["params"],
        )
        # Refresh the active tap's tapped_at to its earliest remaining unarchived order
        cursor.execute(
            """
            UPDATE menu
            SET tapped_at = COALESCE(
                (SELECT MIN(timestamp) FROM orders WHERE orders.menu_id = menu.id AND orders.keg_history_id IS NULL),
                tapped_at
            )
            WHERE id = ?
            """,
            (req.source_menu_id,),
        )
    elif source == "deleted" and backfill_stats:
        cursor.execute(
            f"""
            UPDATE orders
            SET item_name_snapshot = ?,
                abv_snapshot = COALESCE(?, abv_snapshot),
                calories_snapshot = COALESCE(?, calories_snapshot),
                custom_item = NULL,
                keg_history_id = ?
            WHERE {backfill_stats['where_sql']}
            """,
            [clean_name, clean_abv, clean_cal, new_keg_id] + backfill_stats["params"],
        )

    conn.commit()
    conn.close()
    return {
        "status": "success",
        "keg_id": new_keg_id,
        "item_name": clean_name,
        "tracked_orders": tracked_orders,
        "pours_served": pours_served,
    }


@app.delete("/api/kegs/history/{keg_id}")
def delete_keg_history(keg_id: int, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    # Detach archived orders from the tap's menu_id so they keep their snapshots without leaking into the current keg
    cursor.execute(
        "UPDATE orders SET menu_id = NULL, keg_history_id = NULL WHERE keg_history_id = ?",
        (keg_id,),
    )
    cursor.execute("DELETE FROM keg_history WHERE id = ?", (keg_id,))
    conn.commit()
    conn.close()
    return {"status": "success", "message": "Keg history entry deleted"}


@app.post("/api/menu/{item_id}/adjust")
def adjust_inventory(item_id: int, req: AdjustInventoryRequest, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT current_pours, max_pours, container, category FROM menu WHERE id = ?", (item_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return {"status": "error", "message": "Item not found"}
    curr_p, max_p, container, category = row
    curr_p = curr_p if curr_p is not None else 0
    new_curr = max(0, curr_p + req.delta)

    is_capped = container in ("Draft", "Liquor") or category in ("Wine", "Liquor", "Shot")
    if is_capped and max_p is not None and max_p > 0:
        new_curr = min(max_p, new_curr)
    elif max_p is not None and new_curr > max_p:
        max_p = new_curr

    cursor.execute("UPDATE menu SET current_pours = ?, max_pours = ? WHERE id = ?", (new_curr, max_p, item_id))
    conn.commit()
    conn.close()
    return {"status": "success", "current_pours": new_curr, "max_pours": max_p}


@app.post("/api/menu/{item_id}/toggle_special")
def toggle_special(item_id: int, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT is_special, COALESCE(is_secret, 0) FROM menu WHERE id = ?", (item_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return {"status": "error", "message": "Item not found"}
    if row[1]:
        conn.close()
        return {"status": "error", "message": "Secret menu items cannot be featured in public Specials"}
    new_val = 0 if (row[0] and int(row[0]) == 1) else 1
    cursor.execute("UPDATE menu SET is_special = ? WHERE id = ?", (new_val, item_id))
    conn.commit()
    conn.close()
    return {"status": "success", "is_special": bool(new_val)}


@app.get("/api/inventory/active")
def get_active_inventory():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT item_name, max_pours, current_pours FROM menu "
        "WHERE container = 'Draft' AND current_pours IS NOT NULL "
        "AND COALESCE(is_archived, 0) = 0 AND COALESCE(is_secret, 0) = 0"
    )
    kegs = [
        {
            "name": r[0],
            "max": r[1],
            "current": r[2],
            "percent": int((r[2] / r[1]) * 100) if r[1] and r[1] > 0 else 0,
        }
        for r in cursor.fetchall()
    ]
    conn.close()
    return {"kegs": kegs}


# --- Order & Guest Routes ---
@app.post("/order")
def place_order(order: OrderRequest, request: Request):
    clean_name = (order.guest_name or "").strip()
    if not clean_name:
        return {"status": "error", "message": "Please enter your name before ordering."}

    clean_device = (order.device_id or "").strip()
    if not clean_device:
        return {"status": "error", "message": "Missing device identifier. Please refresh the page."}

    clean_custom = order.custom_item.strip() if order.custom_item else None
    clean_note = order.order_note.strip() if order.order_note else None
    clean_custom_abv = order.custom_abv.strip() if order.custom_abv else None
    clean_custom_cal = order.custom_calories.strip() if order.custom_calories else None

    if order.menu_id is None and not clean_custom:
        return {"status": "error", "message": "Please select a drink or enter a custom drink name."}

    conn = get_db()
    cursor = conn.cursor()

    ip = request.headers.get("cf-connecting-ip", request.client.host if request.client else "Local")
    country = request.headers.get("cf-ipcountry", "Local")
    ua = request.headers.get("user-agent", "Unknown Device")

    if get_setting(cursor, "bar_status", "open") == "closed":
        conn.close()
        return {"status": "error", "message": "The bar is currently closed!"}

    real_code = get_setting(cursor, "daily_code", "")
    if real_code and (not order.access_code or order.access_code.strip().lower() != real_code.lower()):
        conn.close()
        return {"status": "error", "message": "Invalid access code. Please refresh the page."}

    if ip not in ["Local", "127.0.0.1", "::1", "localhost"]:
        cursor.execute("SELECT ip FROM banned_ips WHERE ip = ?", (ip,))
        if cursor.fetchone():
            conn.close()
            return {"status": "error", "message": "Access denied. Your network has been permanently blocked."}

    # Check if primary menu item (and optional add-on shot/drink) are available and in stock
    snap_name = None
    snap_abv = None
    snap_cal = None
    primary_pours = None
    primary_is_secret = 0
    if order.menu_id is not None:
        cursor.execute(
            "SELECT item_name, current_pours, abv, calories, COALESCE(is_archived, 0), COALESCE(is_secret, 0) FROM menu WHERE id = ?",
            (order.menu_id,),
        )
        m_row = cursor.fetchone()
        if not m_row:
            conn.close()
            return {"status": "error", "message": "That drink is no longer on the menu."}
        if m_row[4]:
            conn.close()
            return {"status": "error", "message": f"Sorry, {m_row[0]} is currently off the menu!"}
        if m_row[5] and not _check_secret_code(cursor, order.secret_code):
            conn.close()
            return {"status": "error", "message": "The secret menu is currently locked."}
        if m_row[1] is not None and m_row[1] <= 0:
            conn.close()
            return {"status": "error", "message": f"Sorry, {m_row[0]} just sold out!"}
        snap_name, primary_pours, snap_abv, snap_cal, _, primary_is_secret = m_row

    addon_snap_name = None
    addon_snap_abv = None
    addon_snap_cal = None
    addon_pours = None
    addon_is_secret = 0
    if order.addon_menu_id is not None:
        cursor.execute(
            "SELECT item_name, current_pours, abv, calories, COALESCE(is_archived, 0), COALESCE(is_secret, 0) FROM menu WHERE id = ?",
            (order.addon_menu_id,),
        )
        a_row = cursor.fetchone()
        if not a_row:
            conn.close()
            return {"status": "error", "message": "That add-on drink is no longer on the menu."}
        if a_row[4]:
            conn.close()
            return {"status": "error", "message": f"Sorry, {a_row[0]} is currently off the menu!"}
        if a_row[5] and not _check_secret_code(cursor, order.secret_code):
            conn.close()
            return {"status": "error", "message": "The secret menu is currently locked."}
        needed = 2 if (order.menu_id is not None and order.addon_menu_id == order.menu_id) else 1
        if a_row[1] is not None and a_row[1] < needed:
            conn.close()
            msg = (
                f"Sorry, only {a_row[1]} {a_row[0]} left in stock!"
                if a_row[1] > 0
                else f"Sorry, {a_row[0]} just sold out!"
            )
            return {"status": "error", "message": msg}
        addon_snap_name, addon_pours, addon_snap_abv, addon_snap_cal, _, addon_is_secret = a_row

    # Guard against overselling the last unit(s) of a tracked drink while pending orders are in the queue
    if order.menu_id is not None and primary_pours is not None:
        cursor.execute(
            "SELECT COUNT(id) FROM orders WHERE menu_id = ? AND status = 'pending'",
            (order.menu_id,),
        )
        pending_same = cursor.fetchone()[0] or 0
        adding_same = 2 if order.addon_menu_id == order.menu_id else 1
        if pending_same + adding_same > primary_pours:
            conn.close()
            return {"status": "error", "message": f"Sorry, the last {snap_name} is already spoken for!"}

    if order.addon_menu_id is not None and order.addon_menu_id != order.menu_id and addon_pours is not None:
        cursor.execute(
            "SELECT COUNT(id) FROM orders WHERE menu_id = ? AND status = 'pending'",
            (order.addon_menu_id,),
        )
        pending_addon = cursor.fetchone()[0] or 0
        if pending_addon + 1 > addon_pours:
            conn.close()
            return {"status": "error", "message": f"Sorry, the last {addon_snap_name} is already spoken for!"}

    # Match by primary device_id or a merged secondary browser in guest_devices
    guest = _resolve_guest_by_device(cursor, clean_device)
    clean_real_name = (order.real_name or "").strip()

    max_pending_orders = 2
    requested_count = 2 if order.addon_menu_id is not None else 1

    if not guest:
        cursor.execute(
            "INSERT INTO guests (name, real_name, device_id, is_cut_off, ip_address, location, user_agent) "
            "VALUES (?, ?, ?, 0, ?, ?, ?)",
            (clean_name, clean_real_name, clean_device, ip, country, ua),
        )
        guest_id = cursor.lastrowid
    else:
        guest_id = guest[0]
        if clean_real_name and not (guest[8] or "").strip():
            cursor.execute(
                "UPDATE guests SET ip_address = ?, location = ?, user_agent = ?, real_name = ? WHERE id = ?",
                (ip, country, ua, clean_real_name, guest_id),
            )
        else:
            cursor.execute(
                "UPDATE guests SET ip_address = ?, location = ?, user_agent = ? WHERE id = ?",
                (ip, country, ua, guest_id),
            )
        if guest[3]:
            conn.close()
            return {"status": "error", "message": "The bartender has cut you off for the evening. 🚰"}

        cursor.execute("SELECT COUNT(id) FROM orders WHERE guest_id = ? AND status = 'pending'", (guest_id,))
        pending_count = cursor.fetchone()[0] or 0
        if pending_count + requested_count > max_pending_orders:
            conn.close()
            if pending_count >= max_pending_orders:
                return {"status": "error", "message": "Slow down! You already have 2 drinks waiting with the bartender."}
            return {
                "status": "error",
                "message": "You already have 1 drink waiting — order 1 more drink, or wait until it's served to order a combo.",
            }

    cursor.execute(
        "INSERT INTO orders (guest_id, menu_id, custom_item, order_note, custom_abv, custom_calories, "
        "item_name_snapshot, abv_snapshot, calories_snapshot, is_secret) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            guest_id,
            order.menu_id,
            clean_custom,
            clean_note,
            clean_custom_abv,
            clean_custom_cal,
            snap_name,
            snap_abv,
            snap_cal,
            1 if primary_is_secret else 0,
        ),
    )

    if order.addon_menu_id is not None:
        cursor.execute(
            "INSERT INTO orders (guest_id, menu_id, custom_item, order_note, custom_abv, custom_calories, "
            "item_name_snapshot, abv_snapshot, calories_snapshot, is_secret) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                guest_id,
                order.addon_menu_id,
                None,
                None,
                None,
                None,
                addon_snap_name,
                addon_snap_abv,
                addon_snap_cal,
                1 if addon_is_secret else 0,
            ),
        )

    conn.commit()
    conn.close()
    return {"status": "success", "message": "Combo order received!" if order.addon_menu_id is not None else "Order received!"}


@app.get("/api/guests/roster")
def get_guest_roster(device_id: Optional[str] = None):
    """PII-free roster of active/recent non-cut-off guests for tagging friends in a Round of Shots."""
    conn = get_db()
    cursor = conn.cursor()
    session_info = _get_session_info(cursor)
    session_start_utc = session_info["effective_start_utc"]

    caller = _resolve_guest_by_device(cursor, device_id) if device_id else None
    caller_id = caller[0] if caller else None

    cursor.execute(
        """
        SELECT g.id, g.name, g.device_id,
               MAX(CASE WHEN o.status != 'rejected' AND o.timestamp >= ? THEN 1 ELSE 0 END) AS here_tonight,
               MAX(o.timestamp) AS last_order_ts
        FROM guests g
        LEFT JOIN orders o ON o.guest_id = g.id
        WHERE COALESCE(g.is_cut_off, 0) = 0
        GROUP BY g.id
        ORDER BY here_tonight DESC, last_order_ts DESC, g.name ASC
        """,
        (session_start_utc,),
    )
    rows = cursor.fetchall()
    conn.close()

    tonight = []
    regulars = []
    for gid, name, dev_id, here_flag, _ in rows:
        if (caller_id is not None and gid == caller_id) or (device_id and dev_id == device_id):
            continue
        entry = {"id": gid, "name": name}
        if here_flag:
            tonight.append(entry)
        elif len(regulars) < 16:
            regulars.append(entry)

    tonight.sort(key=lambda x: (x["name"] or "").lower())
    return {"tonight": tonight, "regulars": regulars}


@app.post("/order/round")
def place_round_order(req: RoundOrderRequest, request: Request):
    clean_name = (req.guest_name or "").strip()
    if not clean_name:
        return {"status": "error", "message": "Please enter your name before ordering."}

    clean_device = (req.device_id or "").strip()
    if not clean_device:
        return {"status": "error", "message": "Missing device identifier. Please refresh the page."}

    clean_note = req.order_note.strip() if req.order_note else None
    extra_count = max(0, int(req.extra_count or 0))
    if extra_count > 12:
        return {"status": "error", "message": "Max 12 shots per round!"}

    conn = get_db()
    cursor = conn.cursor()

    ip = request.headers.get("cf-connecting-ip", request.client.host if request.client else "Local")
    country = request.headers.get("cf-ipcountry", "Local")
    ua = request.headers.get("user-agent", "Unknown Device")

    if get_setting(cursor, "bar_status", "open") == "closed":
        conn.close()
        return {"status": "error", "message": "The bar is currently closed!"}

    real_code = get_setting(cursor, "daily_code", "")
    if real_code and (not req.access_code or req.access_code.strip().lower() != real_code.lower()):
        conn.close()
        return {"status": "error", "message": "Invalid access code. Please refresh the page."}

    if ip not in ["Local", "127.0.0.1", "::1", "localhost"]:
        cursor.execute("SELECT ip FROM banned_ips WHERE ip = ?", (ip,))
        if cursor.fetchone():
            conn.close()
            return {"status": "error", "message": "Access denied. Your network has been permanently blocked."}

    cursor.execute(
        "SELECT item_name, current_pours, abv, calories, COALESCE(is_archived, 0), COALESCE(is_secret, 0) FROM menu WHERE id = ?",
        (req.menu_id,),
    )
    m_row = cursor.fetchone()
    if not m_row:
        conn.close()
        return {"status": "error", "message": "That drink is no longer on the menu."}
    snap_name, current_pours, snap_abv, snap_cal, is_archived, is_secret_item = m_row
    if is_archived or is_secret_item:
        conn.close()
        return {"status": "error", "message": f"Sorry, {snap_name} is not available for group rounds!"}

    # Lookup or create caller guest (supporting merged secondary browsers)
    caller = _resolve_guest_by_device(cursor, clean_device)
    clean_real_name = (req.real_name or "").strip()
    if not caller:
        cursor.execute(
            "INSERT INTO guests (name, real_name, device_id, is_cut_off, ip_address, location, user_agent) "
            "VALUES (?, ?, ?, 0, ?, ?, ?)",
            (clean_name, clean_real_name, clean_device, ip, country, ua),
        )
        caller_id = cursor.lastrowid
    else:
        caller_id = caller[0]
        if clean_real_name and not (caller[8] or "").strip():
            cursor.execute(
                "UPDATE guests SET ip_address = ?, location = ?, user_agent = ?, real_name = ? WHERE id = ?",
                (ip, country, ua, clean_real_name, caller_id),
            )
        else:
            cursor.execute(
                "UPDATE guests SET ip_address = ?, location = ?, user_agent = ? WHERE id = ?",
                (ip, country, ua, caller_id),
            )
        if caller[3]:
            conn.close()
            return {"status": "error", "message": "The bartender has cut you off for the evening. 🚰"}

    # Limit caller to 1 pending group round at a time to prevent accidental spam
    cursor.execute(
        "SELECT 1 FROM orders WHERE ordered_by_guest_id = ? AND round_id IS NOT NULL AND status = 'pending' LIMIT 1",
        (caller_id,),
    )
    if cursor.fetchone():
        conn.close()
        return {"status": "error", "message": "Slow down! The bartender is still pouring your last round."}

    # Validate tagged friends (deduplicate, ignore caller_id if repeated, reject cut-off friends)
    seen_ids = set()
    tagged_ids = []
    for gid in req.guest_ids or []:
        if gid == caller_id or gid in seen_ids:
            continue
        seen_ids.add(gid)
        cursor.execute("SELECT name, COALESCE(is_cut_off, 0) FROM guests WHERE id = ?", (gid,))
        g_row = cursor.fetchone()
        if not g_row:
            continue
        if g_row[1]:
            conn.close()
            return {
                "status": "error",
                "message": f"Heads up: {g_row[0]} has been cut off for the evening and can't be added to the round. 🚰",
            }
        tagged_ids.append(gid)

    recipient_guest_ids = []
    if req.include_self:
        recipient_guest_ids.append(caller_id)
    recipient_guest_ids.extend(tagged_ids)
    total_shots = len(recipient_guest_ids) + extra_count

    if total_shots < 1:
        conn.close()
        return {"status": "error", "message": "Pick at least 1 person or extra pour for the round!"}
    if total_shots > 12:
        conn.close()
        return {"status": "error", "message": "Max 12 shots per round!"}

    # Check bottle/item inventory against existing pending pours
    if current_pours is not None:
        cursor.execute(
            "SELECT COUNT(id) FROM orders WHERE menu_id = ? AND status = 'pending'",
            (req.menu_id,),
        )
        pending_for_item = cursor.fetchone()[0] or 0
        available = max(0, current_pours - pending_for_item)
        if total_shots > available:
            conn.close()
            if available == 0:
                return {"status": "error", "message": f"Sorry, {snap_name} just ran out!"}
            return {
                "status": "error",
                "message": f"Sorry, only {available} {'pour' if available == 1 else 'pours'} of {snap_name} left in stock!",
            }

    round_id = "round-" + secrets.token_hex(4)

    # Insert one order row per recipient (first row carries optional note so High Maintenance isn't multiplied)
    all_slots = list(recipient_guest_ids) + [None] * extra_count
    for idx, rec_gid in enumerate(all_slots):
        cursor.execute(
            "INSERT INTO orders (guest_id, menu_id, custom_item, order_note, custom_abv, custom_calories, "
            "item_name_snapshot, abv_snapshot, calories_snapshot, round_id, ordered_by_guest_id) "
            "VALUES (?, ?, NULL, ?, NULL, NULL, ?, ?, ?, ?, ?)",
            (
                rec_gid,
                req.menu_id,
                clean_note if idx == 0 else None,
                snap_name,
                snap_abv,
                snap_cal,
                round_id,
                caller_id,
            ),
        )

    conn.commit()
    conn.close()
    return {
        "status": "success",
        "round_id": round_id,
        "count": total_shots,
        "message": f"Round of {total_shots} {snap_name} sent!",
    }


@app.get("/api/orders/active")
def get_active_orders(request: Request):
    is_bartender = _is_bartender_request(request)
    conn = get_db()
    cursor = conn.cursor()
    secret_filter = "" if is_bartender else " AND COALESCE(orders.is_secret, 0) = 0"
    cursor.execute(
        f"""
        SELECT orders.id, guests.name,
               COALESCE(orders.custom_item, orders.item_name_snapshot, menu.item_name, 'Removed Drink'),
               orders.timestamp, orders.order_note, orders.round_id, caller.name,
               COALESCE(guests.real_name, ''), COALESCE(caller.real_name, ''),
               COALESCE(orders.is_secret, 0)
        FROM orders
        LEFT JOIN guests ON orders.guest_id = guests.id
        LEFT JOIN guests caller ON orders.ordered_by_guest_id = caller.id
        LEFT JOIN menu ON orders.menu_id = menu.id
        WHERE orders.status = 'pending'{secret_filter}
        ORDER BY orders.timestamp ASC, orders.id ASC
        """
    )
    rows = cursor.fetchall()
    conn.close()

    orders = []
    rounds_by_id = {}
    for oid, gname, item_name, ts, note, rid, caller_name, greal, caller_real, is_sec in rows:
        greal_clean = (greal or "").strip()
        caller_real_clean = (caller_real or "").strip()
        if not rid:
            item = {
                "id": oid,
                "guest_name": gname or "Guest",
                "item_name": item_name,
                "time": _utc_to_eastern_str(ts, "%m/%d %H:%M"),
                "raw_time": ts.replace(" ", "T") + "Z",
                "note": note,
                "is_round": False,
            }
            if is_bartender:
                item["guest_real_name"] = greal_clean
                item["is_secret"] = bool(is_sec)
            orders.append(item)
        else:
            if rid not in rounds_by_id:
                entry = {
                    "id": oid,
                    "is_round": True,
                    "round_id": rid,
                    "round_count": 0,
                    "ordered_by": caller_name or gname or "Guest",
                    "recipients": [],
                    "extra_count": 0,
                    "guest_name": "",
                    "item_name": item_name,
                    "time": _utc_to_eastern_str(ts, "%m/%d %H:%M"),
                    "raw_time": ts.replace(" ", "T") + "Z",
                    "note": note,
                }
                if is_bartender:
                    entry["ordered_by_real_name"] = caller_real_clean or (greal_clean if not caller_name else "")
                    entry["recipient_details"] = []
                rounds_by_id[rid] = entry
                orders.append(entry)
            entry = rounds_by_id[rid]
            entry["round_count"] += 1
            if gname:
                entry["recipients"].append(gname)
                if is_bartender:
                    entry["recipient_details"].append({"name": gname, "real_name": greal_clean})
            else:
                entry["extra_count"] += 1
            if note and not entry["note"]:
                entry["note"] = note
            entry["guest_name"] = f"🥃 ROUND OF {entry['round_count']} ({entry['ordered_by']})"

    return {"orders": orders}


@app.get("/api/orders/history")
def get_order_history(request: Request, date: Optional[str] = None):
    is_bartender = _is_bartender_request(request)
    conn = get_db()
    cursor = conn.cursor()
    secret_filter = "" if is_bartender else " AND COALESCE(orders.is_secret, 0) = 0"
    base_query = f"""
        SELECT orders.id, COALESCE(guests.name, 'Bar Guest (Round)'),
               COALESCE(orders.custom_item, orders.item_name_snapshot, menu.item_name, 'Removed Drink'),
               orders.timestamp, COALESCE(guests.real_name, ''), COALESCE(orders.is_secret, 0)
        FROM orders
        LEFT JOIN guests ON orders.guest_id = guests.id
        LEFT JOIN menu ON orders.menu_id = menu.id
        WHERE orders.status = 'served'{secret_filter}
    """
    start_utc, end_utc = _eastern_date_bounds_utc(date)
    if start_utc and end_utc:
        cursor.execute(
            base_query + " AND orders.timestamp >= ? AND orders.timestamp < ? ORDER BY orders.timestamp DESC, orders.id DESC",
            (start_utc, end_utc),
        )
    else:
        cursor.execute(base_query + " ORDER BY orders.timestamp DESC, orders.id DESC LIMIT 15")
    orders = []
    for row in cursor.fetchall():
        entry = {
            "id": row[0],
            "guest_name": row[1],
            "item_name": row[2],
            "time": _utc_to_eastern_str(row[3], "%m/%d %H:%M"),
        }
        if is_bartender:
            entry["guest_real_name"] = (row[4] or "").strip()
            entry["is_secret"] = bool(row[5])
        orders.append(entry)
    conn.close()
    return {"orders": orders}


@app.post("/api/orders/{order_id}/serve")
def serve_order(order_id: int, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("SELECT menu_id, keg_history_id FROM orders WHERE id = ? AND status = 'pending'", (order_id,))
    row = cursor.fetchone()
    if not row:
        conn.close()
        return {"message": "Order already served or not found"}

    # Atomically transition pending -> served so double-clicks can never decrement inventory twice
    cursor.execute("UPDATE orders SET status = 'served' WHERE id = ? AND status = 'pending'", (order_id,))
    if cursor.rowcount == 1 and row[0] and row[1] is None:
        cursor.execute(
            "UPDATE menu SET current_pours = current_pours - 1 "
            "WHERE id = ? AND current_pours IS NOT NULL AND current_pours > 0",
            (row[0],),
        )

    conn.commit()
    conn.close()
    return {"message": "Order served!"}


@app.post("/api/rounds/{round_id}/serve")
def serve_round(round_id: str, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        """
        SELECT orders.menu_id,
               COALESCE(orders.custom_item, orders.item_name_snapshot, menu.item_name, 'Shots'),
               guests.name,
               orders.keg_history_id
        FROM orders
        LEFT JOIN guests ON orders.guest_id = guests.id
        LEFT JOIN menu ON orders.menu_id = menu.id
        WHERE orders.round_id = ? AND orders.status = 'pending'
        ORDER BY orders.id ASC
        """,
        (round_id,),
    )
    pending_rows = cursor.fetchall()

    cursor.execute(
        "UPDATE orders SET status = 'served' WHERE round_id = ? AND status = 'pending'",
        (round_id,),
    )
    served_total = cursor.rowcount
    item_label = "Shots"
    recipients = []
    extra_cnt = 0
    if served_total > 0:
        menu_counts = {}
        for m_id, i_name, g_name, kh_id in pending_rows:
            if i_name:
                item_label = i_name
            if g_name:
                recipients.append(g_name)
            else:
                extra_cnt += 1
            if m_id and kh_id is None:
                menu_counts[m_id] = menu_counts.get(m_id, 0) + 1
        for m_id, cnt in menu_counts.items():
            cursor.execute(
                "UPDATE menu SET current_pours = MAX(0, current_pours - ?) "
                "WHERE id = ? AND current_pours IS NOT NULL",
                (cnt, m_id),
            )

    conn.commit()
    conn.close()

    if served_total >= 3:
        _trigger_shot_time_event(served_total, item_label, recipients, extra_cnt)

    return {"message": f"Round served ({served_total})!", "served": served_total}


@app.post("/api/rounds/log")
def bartender_log_round(req: BartenderRoundRequest, user: str = Depends(verify_bartender)):
    """Bartender quick-log for spontaneous group shots poured right at the bar."""
    extra_count = max(0, int(req.extra_count or 0))
    clean_note = req.order_note.strip() if req.order_note else None

    conn = get_db()
    cursor = conn.cursor()

    cursor.execute(
        "SELECT item_name, current_pours, abv, calories FROM menu WHERE id = ?",
        (req.menu_id,),
    )
    m_row = cursor.fetchone()
    if not m_row:
        conn.close()
        raise HTTPException(status_code=404, detail="Drink not found")
    snap_name, current_pours, snap_abv, snap_cal = m_row

    seen = set()
    tagged = []
    for gid in req.guest_ids or []:
        if gid in seen:
            continue
        seen.add(gid)
        cursor.execute("SELECT id, name FROM guests WHERE id = ?", (gid,))
        g_row = cursor.fetchone()
        if g_row:
            tagged.append((g_row[0], g_row[1]))

    total_shots = len(tagged) + extra_count
    if total_shots < 1:
        conn.close()
        raise HTTPException(status_code=400, detail="Pick at least 1 guest or extra pour")
    if total_shots > 20:
        conn.close()
        raise HTTPException(status_code=400, detail="Max 20 shots per logged round")

    round_id = "round-" + secrets.token_hex(4)
    all_slots = [gid for gid, _ in tagged] + [None] * extra_count
    for idx, rec_gid in enumerate(all_slots):
        cursor.execute(
            "INSERT INTO orders (guest_id, menu_id, status, custom_item, order_note, custom_abv, custom_calories, "
            "item_name_snapshot, abv_snapshot, calories_snapshot, round_id) "
            "VALUES (?, ?, 'served', NULL, ?, NULL, NULL, ?, ?, ?, ?)",
            (
                rec_gid,
                req.menu_id,
                clean_note if idx == 0 else None,
                snap_name,
                snap_abv,
                snap_cal,
                round_id,
            ),
        )

    if current_pours is not None:
        cursor.execute(
            "UPDATE menu SET current_pours = MAX(0, current_pours - ?) "
            "WHERE id = ? AND current_pours IS NOT NULL",
            (total_shots, req.menu_id),
        )

    conn.commit()
    conn.close()

    recipients = [name for _, name in tagged]
    if total_shots >= 3:
        _trigger_shot_time_event(total_shots, snap_name, recipients, extra_count)

    return {
        "status": "success",
        "round_id": round_id,
        "served": total_shots,
        "shot_time_triggered": total_shots >= 3,
        "message": f"Logged round of {total_shots}× {snap_name}!",
    }


@app.post("/api/rounds/{round_id}/reject")
def reject_round(round_id: str, req: RejectRequest, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE orders SET status = 'rejected', reject_reason = ? WHERE round_id = ? AND status = 'pending'",
        (req.reason, round_id),
    )
    conn.commit()
    conn.close()
    return {"message": "Round rejected!"}


@app.post("/api/orders/{order_id}/reject")
def reject_order(order_id: int, req: RejectRequest, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE orders SET status = 'rejected', reject_reason = ? WHERE id = ?", (req.reason, order_id))
    conn.commit()
    conn.close()
    return {"message": "Order rejected!"}


@app.delete("/api/orders/{order_id}")
def delete_order(order_id: int, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM orders WHERE id = ?", (order_id,))
    conn.commit()
    conn.close()
    return {"message": "Order deleted"}


@app.get("/api/guests")
def get_guests(user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    session_start_utc = _get_session_info(cursor)["effective_start_utc"]
    cursor.execute(
        """
        SELECT g.id, g.name, g.device_id, g.is_cut_off,
               COALESCE(g.ip_address, 'Local'),
               COALESCE(g.location, 'Local'),
               COALESCE(g.user_agent, 'Unknown'),
               COALESCE(g.aliases, ''),
               (SELECT COUNT(*) FROM orders o WHERE o.guest_id = g.id AND o.status != 'rejected') AS order_count,
               1 + (SELECT COUNT(*) FROM guest_devices gd WHERE gd.guest_id = g.id) AS device_count,
               (SELECT COUNT(*) FROM orders o WHERE o.guest_id = g.id AND o.status != 'rejected' AND o.timestamp >= ?) AS tonight_count,
               (SELECT MAX(o.timestamp) FROM orders o WHERE o.guest_id = g.id AND o.status != 'rejected') AS last_order_ts,
               COALESCE(g.real_name, '')
        FROM guests g
        ORDER BY LOWER(g.name) ASC, g.id ASC
        """,
        (session_start_utc,),
    )
    guests = [
        {
            "id": row[0],
            "name": row[1],
            "device_id": row[2],
            "is_cut_off": bool(row[3]),
            "ip": row[4],
            "loc": row[5],
            "ua": row[6],
            "aliases": row[7],
            "order_count": row[8] or 0,
            "device_count": row[9] or 1,
            "tonight_count": row[10] or 0,
            "last_order_ts": row[11] or "",
            "last_order": _utc_to_eastern_str(row[11], "%b %d, %I:%M %p") if row[11] else None,
            "real_name": (row[12] or "").strip(),
        }
        for row in cursor.fetchall()
    ]
    conn.close()
    return {"guests": guests}


@app.get("/api/guest/{device_id}/history")
def get_guest_history(
    device_id: str,
    request: Request,
    guest_name: Optional[str] = None,
    date: Optional[str] = None,
):
    conn = get_db()
    cursor = conn.cursor()

    guest = _resolve_guest_by_device(cursor, device_id)

    if not guest:
        conn.close()
        return {"status": "deleted"}

    guest_id, g_name, _, _, ip, loc, ua, _, g_real_name = guest
    ip = ip or "Local"
    loc = loc or "Local"
    ua = ua or "Unknown Device"
    g_real_name = (g_real_name or "").strip()

    session_start_utc = _get_session_info(cursor)["effective_start_utc"]
    cursor.execute(
        "SELECT COUNT(*) FROM orders WHERE guest_id = ? AND status != 'rejected' "
        "AND COALESCE(is_secret, 0) = 0 AND timestamp >= ?",
        (guest_id, session_start_utc),
    )
    today_count = cursor.fetchone()[0]

    base_query = """
        SELECT orders.id,
               COALESCE(orders.custom_item, orders.item_name_snapshot, menu.item_name, 'Removed Drink'),
               orders.timestamp, orders.status, orders.reject_reason, COALESCE(orders.is_secret, 0)
        FROM orders
        JOIN guests ON orders.guest_id = guests.id
        LEFT JOIN menu ON orders.menu_id = menu.id
        WHERE guests.id = ?
    """
    start_utc, end_utc = _eastern_date_bounds_utc(date)
    if start_utc and end_utc:
        cursor.execute(
            base_query + " AND orders.timestamp >= ? AND orders.timestamp < ? ORDER BY orders.timestamp DESC",
            (guest_id, start_utc, end_utc),
        )
    else:
        cursor.execute(base_query + " ORDER BY orders.timestamp DESC", (guest_id,))

    history = [
        {
            "id": row[0],
            "item_name": row[1],
            "time": _utc_to_eastern_str(row[2], "%m/%d %H:%M"),
            "status": row[3],
            "reject_reason": row[4],
            "is_secret": bool(row[5]),
        }
        for row in cursor.fetchall()
    ]
    conn.close()

    resp = {
        "status": "active",
        "guest_name": g_name,
        "real_name": g_real_name,
        "history": history,
        "today_count": today_count,
    }
    if _is_bartender_request(request):
        resp["ip"] = ip
        resp["location"] = loc
        resp["user_agent"] = ua
    return resp


@app.put("/api/guest/{device_id}/name")
def update_guest_name(device_id: str, req: NameUpdateRequest):
    clean_name = req.new_name.strip() if req.new_name is not None else None
    clean_real_name = req.real_name.strip() if req.real_name is not None else None
    if clean_name is not None and not clean_name:
        return {"status": "error", "message": "Name cannot be empty"}
    if clean_name is None and clean_real_name is None:
        return {"status": "error", "message": "No profile changes provided"}

    conn = get_db()
    cursor = conn.cursor()
    guest = _resolve_guest_by_device(cursor, device_id)
    if guest:
        guest_id, old_name, current_aliases, current_real_name = guest[0], guest[1], guest[7], guest[8]
        final_name = clean_name if clean_name is not None else old_name
        final_real_name = clean_real_name if clean_real_name is not None else (current_real_name or "")

        alias_list = [a.strip() for a in current_aliases.split(",") if a.strip()]
        if old_name and final_name and old_name.lower() != final_name.lower():
            if old_name.lower() not in [a.lower() for a in alias_list]:
                alias_list.append(old_name)
        alias_list = [a for a in alias_list if a.lower() != (final_name or "").lower()]
        new_aliases = ", ".join(alias_list)
        cursor.execute(
            "UPDATE guests SET name = ?, aliases = ?, real_name = ? WHERE id = ?",
            (final_name, new_aliases, final_real_name, guest_id),
        )
    conn.commit()
    conn.close()
    return {"message": "Guest profile updated"}


@app.post("/api/guest/{device_id}/toggle_cutoff")
def toggle_cutoff(device_id: str, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    guest = _resolve_guest_by_device(cursor, device_id)
    if guest:
        guest_id, is_cut, ip = guest[0], guest[3], guest[4]
        new_status = 0 if is_cut else 1
        cursor.execute("UPDATE guests SET is_cut_off = ? WHERE id = ?", (new_status, guest_id))
        if ip and ip not in ["Local", "127.0.0.1", "::1", "localhost"]:
            if new_status == 1:
                cursor.execute("INSERT OR IGNORE INTO banned_ips (ip) VALUES (?)", (ip,))
            else:
                cursor.execute("DELETE FROM banned_ips WHERE ip = ?", (ip,))
        conn.commit()
    conn.close()
    return {"message": "Cutoff status updated"}


@app.delete("/api/guest/{device_id}")
def delete_guest(device_id: str, user: str = Depends(verify_bartender)):
    conn = get_db()
    cursor = conn.cursor()
    guest = _resolve_guest_by_device(cursor, device_id)
    if guest:
        guest_id = guest[0]
        cursor.execute("DELETE FROM guest_devices WHERE guest_id = ?", (guest_id,))
        cursor.execute("UPDATE orders SET ordered_by_guest_id = NULL WHERE ordered_by_guest_id = ?", (guest_id,))
        cursor.execute("DELETE FROM orders WHERE guest_id = ?", (guest_id,))
        cursor.execute("DELETE FROM guests WHERE id = ?", (guest_id,))
        conn.commit()
    conn.close()
    return {"message": "Guest deleted"}


@app.post("/api/guests/merge")
def merge_guests(req: MergeGuestsRequest, user: str = Depends(verify_bartender)):
    """Merge a duplicate guest (source) into a primary guest (target), moving all orders
    and permanently linking source's browser device_id(s) to target so future visits from
    either browser resolve to the single guest."""
    src_dev = (req.source_device_id or "").strip()
    tgt_dev = (req.target_device_id or "").strip()
    if not src_dev or not tgt_dev:
        raise HTTPException(status_code=400, detail="Both source and target guests are required")

    conn = get_db()
    cursor = conn.cursor()
    source = _resolve_guest_by_device(cursor, src_dev)
    target = _resolve_guest_by_device(cursor, tgt_dev)

    if not source or not target:
        conn.close()
        raise HTTPException(status_code=404, detail="Guest not found")

    source_id, source_name, source_primary_dev, source_cut, _, _, _, source_aliases, source_real_name = source
    target_id, target_name, target_primary_dev, target_cut, _, _, _, target_aliases, target_real_name = target

    if source_id == target_id:
        conn.close()
        raise HTTPException(status_code=400, detail="Cannot merge a guest into themselves")

    # Reassign all orders and round host attributions
    cursor.execute("UPDATE orders SET guest_id = ? WHERE guest_id = ?", (target_id, source_id))
    moved_orders = cursor.rowcount
    cursor.execute("UPDATE orders SET ordered_by_guest_id = ? WHERE ordered_by_guest_id = ?", (target_id, source_id))

    # Re-point any already linked devices from source -> target, and link source's own device_id(s)
    cursor.execute("UPDATE guest_devices SET guest_id = ? WHERE guest_id = ?", (target_id, source_id))
    for dev_to_link in (source_primary_dev, src_dev):
        if dev_to_link and dev_to_link != target_primary_dev:
            cursor.execute(
                "INSERT OR REPLACE INTO guest_devices (device_id, guest_id) VALUES (?, ?)",
                (dev_to_link, target_id),
            )

    # Merge names/aliases (case-insensitively deduplicated, excluding target's current name)
    alias_list = []
    seen_lower = {(target_name or "").strip().lower()}
    for raw_chunk in (target_aliases, source_name, source_aliases):
        if not raw_chunk:
            continue
        for part in str(raw_chunk).split(","):
            clean_part = part.strip()
            if clean_part and clean_part.lower() not in seen_lower:
                seen_lower.add(clean_part.lower())
                alias_list.append(clean_part)
    merged_aliases = ", ".join(alias_list)

    merged_real_name = (target_real_name or "").strip() or (source_real_name or "").strip()
    merged_cut = 1 if (source_cut or target_cut) else 0
    cursor.execute(
        "UPDATE guests SET aliases = ?, is_cut_off = ?, real_name = ? WHERE id = ?",
        (merged_aliases, merged_cut, merged_real_name, target_id),
    )
    cursor.execute("DELETE FROM guests WHERE id = ?", (source_id,))

    cursor.execute("SELECT COUNT(*) FROM guest_devices WHERE guest_id = ?", (target_id,))
    device_count = 1 + (cursor.fetchone()[0] or 0)

    conn.commit()
    conn.close()
    return {
        "status": "success",
        "merged_orders": moved_orders,
        "source_name": source_name,
        "target_name": target_name,
        "device_count": device_count,
    }


# --- Stats, Awards & All-Time Records ---
def _estimate_standard_drinks(abv_val: Optional[float], container: Optional[str], category: Optional[str]) -> float:
    cont = (container or "").strip()
    cat = (category or "").strip()
    if abv_val is None or abv_val <= 0:
        # Reasonable fallback when ABV isn't filled in on a menu item
        if cat in ("Shot", "Liquor", "Cocktail", "Wine", "Beer", "Seltzer", "Cider"):
            return 1.0
        return 0.0

    if cont == "Draft":
        oz = 16.0
    elif cont in ("Can", "Bottle") and cat in ("Beer", "Seltzer", "Cider", ""):
        oz = 12.0
    elif cat == "Wine":
        oz = 5.0
    elif cont == "Liquor" or cat in ("Shot", "Liquor"):
        oz = 1.5
    elif cat == "Cocktail":
        oz = 1.5 if abv_val >= 25.0 else 8.0
    else:
        oz = 1.5 if abv_val >= 25.0 else (5.0 if abv_val >= 15.0 else 12.0)

    return (oz * (abv_val / 100.0)) / 0.6


def _format_eastern_time(ts_utc_str: Optional[str]) -> str:
    if not ts_utc_str:
        return ""
    try:
        dt = datetime.strptime(ts_utc_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC_TZ).astimezone(BAR_TZ)
        return dt.strftime("%I:%M %p").lstrip("0")
    except Exception:
        return ""


def _format_duration_human(seconds: float) -> str:
    mins = max(1, int(round(seconds / 60)))
    hrs, rem = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}h {rem:02d}m"
    return f"{mins} min"


def _format_winners(names: list) -> str:
    if len(names) == 1:
        return names[0]
    if len(names) == 2:
        return f"{names[0]} & {names[1]}"
    return f"{names[0]} + {len(names) - 1} others"


def _compute_all_time_records(cursor, reset_hour: int) -> list:
    cursor.execute(
        """
        SELECT guests.name,
               COALESCE(orders.custom_item, orders.item_name_snapshot, menu.item_name, 'Removed Drink'),
               orders.timestamp,
               orders.custom_item,
               menu.container,
               orders.keg_history_id
        FROM orders
        JOIN guests ON orders.guest_id = guests.id
        LEFT JOIN menu ON orders.menu_id = menu.id
        WHERE orders.status != 'rejected' AND COALESCE(orders.is_secret, 0) = 0
        """
    )
    rows = cursor.fetchall()
    if not rows:
        return []

    night_totals = {}
    guest_night_totals = {}
    guest_unique = {}
    guest_drafts = {}
    guest_customs = {}

    for name, drink_name, ts_str, custom_item, container, keg_hist_id in rows:
        if drink_name:
            guest_unique.setdefault(name, set()).add(drink_name.strip().lower())
        if container == "Draft" or keg_hist_id is not None:
            guest_drafts[name] = guest_drafts.get(name, 0) + 1
        if custom_item:
            guest_customs[name] = guest_customs.get(name, 0) + 1

        if ts_str:
            try:
                dt_local = (
                    datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S")
                    .replace(tzinfo=UTC_TZ)
                    .astimezone(BAR_TZ)
                )
                bar_day = (dt_local - timedelta(hours=reset_hour)).date()
                night_totals[bar_day] = night_totals.get(bar_day, 0) + 1
                key = (name, bar_day)
                guest_night_totals[key] = guest_night_totals.get(key, 0) + 1
            except Exception:
                pass

    records = []
    if guest_night_totals:
        (rec_guest, rec_day), rec_cnt = max(guest_night_totals.items(), key=lambda x: (x[1], x[0][1]))
        day_label = rec_day.strftime("%b %d, %Y").replace(" 0", " ")
        records.append(
            {
                "emoji": "🔥",
                "title": "Single-Night Record",
                "name": rec_guest,
                "desc": f"{rec_cnt} {'drink' if rec_cnt == 1 else 'drinks'} on {day_label}",
                "accent": "orange",
            }
        )

    if night_totals:
        big_day, big_cnt = max(night_totals.items(), key=lambda x: (x[1], x[0]))
        day_label = big_day.strftime("%b %d, %Y").replace(" 0", " ")
        records.append(
            {
                "emoji": "🎉",
                "title": "Biggest Party Night",
                "name": day_label,
                "desc": f"{big_cnt} total pours served",
                "accent": "amber",
            }
        )

    if guest_unique:
        exp_name, exp_set = max(guest_unique.items(), key=lambda x: len(x[1]))
        if len(exp_set) >= 2:
            records.append(
                {
                    "emoji": "🧭",
                    "title": "All-Time Explorer",
                    "name": exp_name,
                    "desc": f"{len(exp_set)} unique drinks tried",
                    "accent": "emerald",
                }
            )

    if guest_drafts:
        d_name, d_cnt = max(guest_drafts.items(), key=lambda x: x[1])
        records.append(
            {
                "emoji": "🍺",
                "title": "Draft Hall of Fame",
                "name": d_name,
                "desc": f"{d_cnt} all-time draft pours",
                "accent": "cyan",
            }
        )
    elif guest_customs:
        c_name, c_cnt = max(guest_customs.items(), key=lambda x: x[1])
        records.append(
            {
                "emoji": "🃏",
                "title": "Off-Menu Legend",
                "name": c_name,
                "desc": f"{c_cnt} custom requests ever",
                "accent": "purple",
            }
        )

    return records


@app.get("/api/stats")
def get_stats():
    conn = get_db()
    cursor = conn.cursor()
    session_info = _get_session_info(cursor)
    session_start_utc = session_info["effective_start_utc"]
    reset_hour = session_info["daily_reset_hour"]

    cursor.execute(
        """
        SELECT guests.name, COUNT(orders.id) as count
        FROM orders JOIN guests ON orders.guest_id = guests.id
        WHERE orders.status != 'rejected' AND COALESCE(orders.is_secret, 0) = 0 AND orders.timestamp >= ?
        GROUP BY guests.id ORDER BY count DESC LIMIT 5
        """,
        (session_start_utc,),
    )
    tonight = [{"name": row[0], "count": row[1]} for row in cursor.fetchall()]

    cursor.execute(
        """
        SELECT guests.name, COUNT(orders.id) as count
        FROM orders JOIN guests ON orders.guest_id = guests.id
        WHERE orders.status != 'rejected' AND COALESCE(orders.is_secret, 0) = 0
        GROUP BY guests.id ORDER BY count DESC LIMIT 5
        """
    )
    all_time = [{"name": row[0], "count": row[1]} for row in cursor.fetchall()]

    cursor.execute(
        """
        SELECT COALESCE(orders.custom_item, orders.item_name_snapshot, menu.item_name, 'Removed Drink') as drink_name,
               COUNT(orders.id) as count
        FROM orders LEFT JOIN menu ON orders.menu_id = menu.id
        WHERE orders.status != 'rejected' AND COALESCE(orders.is_secret, 0) = 0
        GROUP BY drink_name ORDER BY count DESC LIMIT 5
        """
    )
    popular = [{"name": row[0], "count": row[1]} for row in cursor.fetchall()]

    cursor.execute("SELECT name FROM guests WHERE is_cut_off = 1")
    cut_offs = [r[0] for r in cursor.fetchall()]

    cursor.execute(
        """
        SELECT guests.name, orders.reject_reason
        FROM orders JOIN guests ON orders.guest_id = guests.id
        WHERE orders.status = 'rejected' AND COALESCE(orders.is_secret, 0) = 0
          AND orders.reject_reason IS NOT NULL AND orders.reject_reason != ''
          AND orders.timestamp >= ?
        """,
        (session_start_utc,),
    )
    rejects = [{"name": r[0], "reason": r[1]} for r in cursor.fetchall()]

    cursor.execute(
        """
        SELECT guests.name, COUNT(orders.id) as cnt
        FROM orders JOIN guests ON orders.guest_id = guests.id
        WHERE orders.status = 'rejected' AND COALESCE(orders.is_secret, 0) = 0 AND orders.timestamp >= ?
        GROUP BY guests.id ORDER BY cnt DESC
        """,
        (session_start_utc,),
    )
    reject_counts = {r[0]: r[1] for r in cursor.fetchall()}

    cursor.execute(
        """
        SELECT guests.name,
               COALESCE(orders.custom_item, orders.item_name_snapshot, menu.item_name, 'Removed Drink'),
               COALESCE(orders.custom_abv, orders.abv_snapshot, menu.abv),
               COALESCE(orders.custom_calories, orders.calories_snapshot, menu.calories),
               orders.timestamp,
               orders.custom_item,
               orders.order_note,
               menu.container,
               menu.category
        FROM orders LEFT JOIN guests ON orders.guest_id = guests.id
        LEFT JOIN menu ON orders.menu_id = menu.id
        WHERE orders.status != 'rejected' AND COALESCE(orders.is_secret, 0) = 0 AND orders.timestamp >= ?
        ORDER BY orders.timestamp ASC, orders.id ASC
        """,
        (session_start_utc,),
    )
    tonight_orders = cursor.fetchall()

    total_cals = 0
    total_drinks = len(tonight_orders)
    guest_stats = {}

    for name, drink_name, abv_str, cal_str, ts, custom, order_note, container, category in tonight_orders:
        c = 0
        if cal_str:
            cal_match = re.search(r"\d+", str(cal_str))
            if cal_match:
                c = int(cal_match.group())
                total_cals += c

        if not name:
            continue

        if name not in guest_stats:
            guest_stats[name] = {
                "drinks": 0,
                "cals": 0,
                "std_drinks": 0.0,
                "first_ts": ts,
                "last_ts": ts,
                "timestamps": [],
                "customs": 0,
                "notes": 0,
                "drafts": 0,
                "shots": 0,
                "drink_counts": {},
            }

        gs = guest_stats[name]
        gs["drinks"] += 1
        gs["last_ts"] = ts
        gs["timestamps"].append(ts)
        gs["cals"] += c
        if drink_name:
            clean_drink = drink_name.strip()
            gs["drink_counts"][clean_drink] = gs["drink_counts"].get(clean_drink, 0) + 1
        if custom:
            gs["customs"] += 1
        if order_note and order_note.strip():
            gs["notes"] += 1
        if container == "Draft":
            gs["drafts"] += 1
        if category in ("Shot", "Liquor") or container == "Liquor":
            gs["shots"] += 1

        abv_val = None
        if abv_str:
            abv_match = re.search(r"[\d\.]+", str(abv_str))
            if abv_match:
                abv_val = float(abv_match.group())
        gs["std_drinks"] += _estimate_standard_drinks(abv_val, container, category)

    tonight_mvp = None
    superlatives = []

    if guest_stats:
        # 1. Tonight's MVP Hero Card (most drinks, tie-broken by standard drinks)
        mvp_name, mvp_data = max(
            guest_stats.items(),
            key=lambda x: (x[1]["drinks"], x[1]["std_drinks"]),
        )
        mvp_parts = [f"{mvp_data['drinks']} {'drink' if mvp_data['drinks'] == 1 else 'drinks'}"]
        if mvp_data["std_drinks"] > 0:
            mvp_parts.append(f"~{mvp_data['std_drinks']:.1f} std drinks")
        if mvp_data["cals"] > 0:
            mvp_parts.append(f"{mvp_data['cals']:,} cal")
        tonight_mvp = {
            "name": mvp_name,
            "drinks": mvp_data["drinks"],
            "std_drinks": round(mvp_data["std_drinks"], 1),
            "cals": mvp_data["cals"],
            "desc": " • ".join(mvp_parts),
        }

        # Pre-compute timing metrics per guest (duration + fastest back-to-back gap)
        for g, gs in guest_stats.items():
            parsed = []
            for t_str in gs["timestamps"]:
                try:
                    parsed.append(datetime.strptime(t_str[:19], "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    pass
            gs["duration_sec"] = (parsed[-1] - parsed[0]).total_seconds() if len(parsed) >= 2 else 0
            min_gap = None
            for i in range(1, len(parsed)):
                gap = (parsed[i] - parsed[i - 1]).total_seconds()
                if gap >= 60 and (min_gap is None or gap < min_gap):
                    min_gap = gap
            gs["fastest_gap_sec"] = min_gap

        # Build prioritized pool of personality awards
        candidates = []

        def add_max_award(emoji, title, accent, value_fn, min_val, desc_fn):
            scored = [(g, value_fn(d)) for g, d in guest_stats.items()]
            scored = [(g, v) for g, v in scored if v is not None and v >= min_val]
            if not scored:
                return
            best_val = max(v for _, v in scored)
            winners = [g for g, v in scored if abs(v - best_val) < 1e-9] if isinstance(best_val, float) else [g for g, v in scored if v == best_val]
            candidates.append(
                {
                    "emoji": emoji,
                    "title": title,
                    "name": _format_winners(winners),
                    "winners": set(winners),
                    "desc": desc_fn(winners, best_val),
                    "accent": accent,
                }
            )

        # Fastest back-to-back drinks (1 min to 45 min gap)
        speed_scored = [
            (g, d["fastest_gap_sec"])
            for g, d in guest_stats.items()
            if d["fastest_gap_sec"] is not None and d["fastest_gap_sec"] <= 2700
        ]
        if speed_scored:
            best_gap = min(v for _, v in speed_scored)
            winners = [g for g, v in speed_scored if v == best_gap]
            candidates.append(
                {
                    "emoji": "⚡",
                    "title": "The Speedrunner",
                    "name": _format_winners(winners),
                    "winners": set(winners),
                    "desc": f"2 drinks in {_format_duration_human(best_gap)}",
                    "accent": "cyan",
                }
            )

        # Most unique drinks tried tonight
        add_max_award(
            "🧭",
            "The Explorer",
            "emerald",
            lambda d: len(d["drink_counts"]),
            2,
            lambda w, v: f"{v} different drinks tonight",
        )

        # Most pours of the exact same drink
        habit_scored = []
        for g, d in guest_stats.items():
            if d["drink_counts"]:
                fav_drink, fav_cnt = max(d["drink_counts"].items(), key=lambda x: x[1])
                if fav_cnt >= 2:
                    habit_scored.append((g, fav_cnt, fav_drink))
        if habit_scored:
            best_cnt = max(x[1] for x in habit_scored)
            top_habits = [x for x in habit_scored if x[1] == best_cnt]
            winners = [x[0] for x in top_habits]
            drink_label = top_habits[0][2] if len(top_habits) == 1 else "their go-to"
            candidates.append(
                {
                    "emoji": "🔁",
                    "title": "Creature of Habit",
                    "name": _format_winners(winners),
                    "winners": set(winners),
                    "desc": f"{best_cnt}× {drink_label}",
                    "accent": "indigo",
                }
            )

        # True Heavyweight (Standard Drinks)
        add_max_award(
            "🥊",
            "The Heavyweight",
            "orange",
            lambda d: round(d["std_drinks"], 1),
            0.5,
            lambda w, v: f"~{v:.1f} standard drinks",
        )

        # Marathoner (Longest drinking duration > 15 min)
        add_max_award(
            "🏃",
            "The Marathoner",
            "emerald",
            lambda d: d["duration_sec"] if d["drinks"] >= 2 else 0,
            901,
            lambda w, v: f"{_format_duration_human(v)} on the tab",
        )

        # Shot Caller
        add_max_award(
            "🥃",
            "Shot Caller",
            "rose",
            lambda d: d["shots"],
            1,
            lambda w, v: f"{v} {'shot / neat pour' if v == 1 else 'shots & pours'}",
        )

        # Tap Hugger (Draft pours)
        add_max_award(
            "🍺",
            "Tap Hugger",
            "amber",
            lambda d: d["drafts"],
            2,
            lambda w, v: f"{v} draft pours tonight",
        )

        # High Maintenance (Custom order notes)
        add_max_award(
            "💬",
            "High Maintenance",
            "purple",
            lambda d: d["notes"],
            1,
            lambda w, v: f"{v} special {'instruction' if v == 1 else 'instructions'}",
        )

        # The Wildcard (Off-menu requests)
        add_max_award(
            "🃏",
            "The Wildcard",
            "purple",
            lambda d: d["customs"],
            1,
            lambda w, v: f"{v} off-menu {'request' if v == 1 else 'requests'}",
        )

        # Bartender's Headache (Rejected orders)
        if reject_counts:
            max_rej = max(reject_counts.values())
            rej_winners = [g for g, c in reject_counts.items() if c == max_rej]
            candidates.append(
                {
                    "emoji": "🚫",
                    "title": "Bartender's Headache",
                    "name": _format_winners(rej_winners),
                    "winners": set(rej_winners),
                    "desc": f"{max_rej} rejected {'order' if max_rej == 1 else 'orders'}",
                    "accent": "red",
                }
            )

        # Calorie Crusher
        add_max_award(
            "🍔",
            "Calorie Crusher",
            "rose",
            lambda d: d["cals"],
            1,
            lambda w, v: f"{v:,} liquid calories",
        )

        # Early Bird (actual first order of the session + Eastern timestamp)
        early_bird = list(guest_stats.keys())[0]
        eb_time = _format_eastern_time(guest_stats[early_bird]["first_ts"])
        candidates.append(
            {
                "emoji": "🌅",
                "title": "The Early Bird",
                "name": early_bird,
                "winners": {early_bird},
                "desc": f"First pour at {eb_time}" if eb_time else "First pour of the night",
                "accent": "gold",
            }
        )

        # Night Owl (FIXED: guest with actual most recent order last_ts!)
        night_owl, no_data = max(guest_stats.items(), key=lambda x: x[1]["last_ts"])
        if len(guest_stats) > 1 and night_owl != early_bird:
            no_time = _format_eastern_time(no_data["last_ts"])
            candidates.append(
                {
                    "emoji": "🦉",
                    "title": "The Night Owl",
                    "name": night_owl,
                    "winners": {night_owl},
                    "desc": f"Latest pour at {no_time}" if no_time else "Most recent order",
                    "accent": "indigo",
                }
            )

        # Spread-the-wealth selection (up to 6 cards in the grid)
        # Pass 1: prefer awards showcasing guests not yet highlighted (and not already the MVP when multiple guests exist)
        chosen = []
        used_titles = set()
        win_counts = {}
        multi_guest = len(guest_stats) > 1

        if multi_guest:
            for cand in candidates:
                if len(chosen) >= 6:
                    break
                # Pick awards featuring at least one guest who hasn't won yet and isn't the MVP
                fresh_non_mvp = [w for w in cand["winners"] if w != mvp_name and win_counts.get(w, 0) == 0]
                if fresh_non_mvp:
                    chosen.append(cand)
                    used_titles.add(cand["title"])
                    for w in cand["winners"]:
                        win_counts[w] = win_counts.get(w, 0) + 1

        # Pass 2: allow MVP or guests with 0 grid wins to fill remaining slots
        for cand in candidates:
            if len(chosen) >= 6:
                break
            if cand["title"] in used_titles:
                continue
            has_zero = any(win_counts.get(w, 0) == 0 for w in cand["winners"])
            if has_zero:
                chosen.append(cand)
                used_titles.add(cand["title"])
                for w in cand["winners"]:
                    win_counts[w] = win_counts.get(w, 0) + 1

        # Pass 3: fill up to 6 cards capping any single guest at 2 grid cards when multiple guests exist
        for cand in candidates:
            if len(chosen) >= 6:
                break
            if cand["title"] in used_titles:
                continue
            if multi_guest and all(win_counts.get(w, 0) >= 2 for w in cand["winners"]):
                continue
            chosen.append(cand)
            used_titles.add(cand["title"])
            for w in cand["winners"]:
                win_counts[w] = win_counts.get(w, 0) + 1

        superlatives = [
            {
                "emoji": c["emoji"],
                "title": c["title"],
                "name": c["name"],
                "desc": c["desc"],
                "accent": c["accent"],
            }
            for c in chosen
        ]

    records = _compute_all_time_records(cursor, reset_hour)

    conn.close()
    return {
        "tonight": tonight,
        "all_time": all_time,
        "popular": popular,
        "liquid_diet": {"total_cals": total_cals, "total_drinks": total_drinks},
        "tonight_mvp": tonight_mvp,
        "superlatives": superlatives,
        "records": records,
        "wall_of_shame": {"cut_offs": cut_offs, "rejects": rejects},
    }


@app.get("/api/recap")
def get_night_recap(date: Optional[str] = None, user: str = Depends(verify_bartender)):
    """Bartender End-of-Night Summary for a bar-day (defaults to current bar day) plus live restock checklist."""
    conn = get_db()
    cursor = conn.cursor()
    session_info = _get_session_info(cursor)
    reset_hour = session_info["daily_reset_hour"]

    # Default to current Eastern bar day (respecting daily_reset_hour so 1:30 AM stays on tonight's party)
    now_local = datetime.now(BAR_TZ)
    cutoff_today = now_local.replace(hour=reset_hour, minute=0, second=0, microsecond=0)
    current_bar_day = (cutoff_today if now_local >= cutoff_today else (cutoff_today - timedelta(days=1))).date()
    default_date_str = current_bar_day.strftime("%Y-%m-%d")

    target_date_str = default_date_str
    if date and re.match(r"^\d{4}-\d{2}-\d{2}$", date.strip()[:10]):
        target_date_str = date.strip()[:10]

    try:
        d_obj = datetime.strptime(target_date_str, "%Y-%m-%d").date()
    except ValueError:
        d_obj = current_bar_day
        target_date_str = default_date_str

    start_local = datetime(d_obj.year, d_obj.month, d_obj.day, reset_hour, 0, 0, tzinfo=BAR_TZ)
    end_local = start_local + timedelta(days=1)
    start_utc = start_local.astimezone(UTC_TZ).strftime("%Y-%m-%d %H:%M:%S")
    end_utc = end_local.astimezone(UTC_TZ).strftime("%Y-%m-%d %H:%M:%S")
    date_label = start_local.strftime("%A, %b %d, %Y").replace(" 0", " ")

    # Recent bar-days with pours (non-secret) for quick jumping
    cursor.execute(
        "SELECT timestamp FROM orders WHERE status != 'rejected' AND COALESCE(is_secret, 0) = 0"
    )
    day_counts = {}
    for (ts_str,) in cursor.fetchall():
        if not ts_str:
            continue
        try:
            dt_local = (
                datetime.strptime(ts_str[:19], "%Y-%m-%d %H:%M:%S")
                .replace(tzinfo=UTC_TZ)
                .astimezone(BAR_TZ)
            )
            bday = (dt_local - timedelta(hours=reset_hour)).date()
            day_counts[bday] = day_counts.get(bday, 0) + 1
        except Exception:
            pass

    recent_nights = [
        {
            "date": bday.strftime("%Y-%m-%d"),
            "label": f"{bday.strftime('%b %d, %Y').replace(' 0', ' ')} ({cnt} {'drink' if cnt == 1 else 'drinks'})",
            "count": cnt,
        }
        for bday, cnt in sorted(day_counts.items(), key=lambda x: x[0], reverse=True)[:25]
    ]

    # Orders for the selected bar-day (excluding Secret Menu items so shareable recap stays clean)
    cursor.execute(
        """
        SELECT orders.id,
               guests.name,
               COALESCE(orders.custom_item, orders.item_name_snapshot, menu.item_name, 'Removed Drink'),
               COALESCE(orders.custom_abv, orders.abv_snapshot, menu.abv),
               COALESCE(orders.custom_calories, orders.calories_snapshot, menu.calories),
               orders.timestamp,
               orders.custom_item,
               orders.round_id,
               menu.container,
               menu.category,
               orders.menu_id
        FROM orders
        LEFT JOIN guests ON orders.guest_id = guests.id
        LEFT JOIN menu ON orders.menu_id = menu.id
        WHERE orders.status != 'rejected'
          AND COALESCE(orders.is_secret, 0) = 0
          AND orders.timestamp >= ? AND orders.timestamp < ?
        ORDER BY orders.timestamp ASC, orders.id ASC
        """,
        (start_utc, end_utc),
    )
    night_rows = cursor.fetchall()

    # Private bartender-only count of secret menu pours on this night (never shown on shareable card)
    cursor.execute(
        "SELECT COUNT(*) FROM orders WHERE status != 'rejected' AND COALESCE(is_secret, 0) = 1 "
        "AND timestamp >= ? AND timestamp < ?",
        (start_utc, end_utc),
    )
    secret_pours_count = cursor.fetchone()[0] or 0

    total_drinks = len(night_rows)
    total_cals = 0
    total_std_drinks = 0.0
    draft_pours = 0
    shot_count = 0
    round_ids = set()
    hour_buckets = {}
    drink_totals = {}
    keg_night_pours = {}
    guest_stats = {}
    parsed_times = []

    for oid, gname, dname, abv_str, cal_str, ts, custom_item, rid, container, category, mid in night_rows:
        c = 0
        if cal_str:
            m = re.search(r"\d+", str(cal_str))
            if m:
                c = int(m.group())
                total_cals += c

        abv_val = None
        if abv_str:
            m = re.search(r"[\d\.]+", str(abv_str))
            if m:
                abv_val = float(m.group())
        std_d = _estimate_standard_drinks(abv_val, container, category)
        total_std_drinks += std_d

        if container == "Draft":
            draft_pours += 1
            if mid is not None:
                keg_night_pours[mid] = keg_night_pours.get(mid, 0) + 1
        if category in ("Shot", "Liquor") or container == "Liquor":
            shot_count += 1
        if rid:
            round_ids.add(rid)

        clean_drink = (dname or "Drink").strip()
        drink_totals[clean_drink] = drink_totals.get(clean_drink, 0) + 1

        if ts:
            try:
                dt_local = (
                    datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")
                    .replace(tzinfo=UTC_TZ)
                    .astimezone(BAR_TZ)
                )
                parsed_times.append(dt_local)
                hr_key = dt_local.strftime("%I %p").lstrip("0")
                hour_buckets[hr_key] = hour_buckets.get(hr_key, 0) + 1
            except Exception:
                pass

        if not gname:
            continue
        if gname not in guest_stats:
            guest_stats[gname] = {
                "drinks": 0,
                "cals": 0,
                "std_drinks": 0.0,
                "first_ts": ts,
                "last_ts": ts,
                "timestamps": [],
                "customs": 0,
                "drink_counts": {},
            }
        gs = guest_stats[gname]
        gs["drinks"] += 1
        gs["cals"] += c
        gs["std_drinks"] += std_d
        gs["last_ts"] = ts
        gs["timestamps"].append(ts)
        gs["drink_counts"][clean_drink] = gs["drink_counts"].get(clean_drink, 0) + 1
        if custom_item:
            gs["customs"] += 1

    first_pour = parsed_times[0].strftime("%I:%M %p").lstrip("0") if parsed_times else None
    last_pour = parsed_times[-1].strftime("%I:%M %p").lstrip("0") if parsed_times else None
    duration_str = None
    if len(parsed_times) >= 2:
        dur_sec = (parsed_times[-1] - parsed_times[0]).total_seconds()
        if dur_sec >= 60:
            duration_str = _format_duration_human(dur_sec)

    peak_hour = None
    if hour_buckets:
        best_hr, best_hr_cnt = max(hour_buckets.items(), key=lambda x: x[1])
        peak_hour = {"label": best_hr, "count": best_hr_cnt}

    leaderboard = [
        {"name": g, "drinks": d["drinks"], "std_drinks": round(d["std_drinks"], 1)}
        for g, d in sorted(guest_stats.items(), key=lambda x: (x[1]["drinks"], x[1]["std_drinks"]), reverse=True)[:5]
    ]
    top_drinks = [
        {"name": dn, "count": cnt}
        for dn, cnt in sorted(drink_totals.items(), key=lambda x: (-x[1], x[0].lower()))[:5]
    ]

    mvp = None
    awards = []
    if guest_stats:
        mvp_name, mvp_data = max(guest_stats.items(), key=lambda x: (x[1]["drinks"], x[1]["std_drinks"]))
        mvp_parts = [f"{mvp_data['drinks']} {'drink' if mvp_data['drinks'] == 1 else 'drinks'}"]
        if mvp_data["std_drinks"] > 0:
            mvp_parts.append(f"~{mvp_data['std_drinks']:.1f} std drinks")
        if mvp_data["cals"] > 0:
            mvp_parts.append(f"{mvp_data['cals']:,} cal")
        mvp = {
            "name": mvp_name,
            "drinks": mvp_data["drinks"],
            "std_drinks": round(mvp_data["std_drinks"], 1),
            "cals": mvp_data["cals"],
            "desc": " • ".join(mvp_parts),
        }

        for g, gs in guest_stats.items():
            parsed = []
            for t_str in gs["timestamps"]:
                try:
                    parsed.append(datetime.strptime(t_str[:19], "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    pass
            gs["duration_sec"] = (parsed[-1] - parsed[0]).total_seconds() if len(parsed) >= 2 else 0
            min_gap = None
            for i in range(1, len(parsed)):
                gap = (parsed[i] - parsed[i - 1]).total_seconds()
                if gap >= 60 and (min_gap is None or gap < min_gap):
                    min_gap = gap
            gs["fastest_gap_sec"] = min_gap

        candidates = []

        def _add_award(emoji, title, value_fn, min_val, desc_fn):
            scored = [(g, value_fn(d)) for g, d in guest_stats.items()]
            scored = [(g, v) for g, v in scored if v is not None and v >= min_val]
            if not scored:
                return
            best_v = max(v for _, v in scored)
            winners = [g for g, v in scored if abs(v - best_v) < 1e-9] if isinstance(best_v, float) else [g for g, v in scored if v == best_v]
            candidates.append({
                "emoji": emoji,
                "title": title,
                "name": _format_winners(winners),
                "winners": set(winners),
                "desc": desc_fn(best_v),
            })

        speed_scored = [(g, d["fastest_gap_sec"]) for g, d in guest_stats.items() if d["fastest_gap_sec"] is not None and d["fastest_gap_sec"] <= 2700]
        if speed_scored:
            best_gap = min(v for _, v in speed_scored)
            winners = [g for g, v in speed_scored if v == best_gap]
            candidates.append({
                "emoji": "⚡",
                "title": "Speedrunner",
                "name": _format_winners(winners),
                "winners": set(winners),
                "desc": f"2 drinks in {_format_duration_human(best_gap)}",
            })

        _add_award("🧭", "The Explorer", lambda d: len(d["drink_counts"]), 2, lambda v: f"{v} different drinks")

        habit_scored = []
        for g, d in guest_stats.items():
            if d["drink_counts"]:
                fav_d, fav_c = max(d["drink_counts"].items(), key=lambda x: x[1])
                if fav_c >= 2:
                    habit_scored.append((g, fav_c, fav_d))
        if habit_scored:
            best_c = max(x[1] for x in habit_scored)
            top_h = [x for x in habit_scored if x[1] == best_c]
            winners = [x[0] for x in top_h]
            d_label = top_h[0][2] if len(top_h) == 1 else "their go-to"
            candidates.append({
                "emoji": "🔁",
                "title": "Creature of Habit",
                "name": _format_winners(winners),
                "winners": set(winners),
                "desc": f"{best_c}× {d_label}",
            })

        _add_award("🥊", "Heavyweight", lambda d: round(d["std_drinks"], 1), 0.5, lambda v: f"~{v:.1f} std drinks")
        _add_award("🏃", "Marathoner", lambda d: d["duration_sec"], 900, lambda v: f"{_format_duration_human(v)} on the tab")
        _add_award("🃏", "Wildcard", lambda d: d["customs"], 1, lambda v: f"{v} off-menu {'request' if v == 1 else 'requests'}")

        eb = list(guest_stats.keys())[0]
        eb_time = _format_eastern_time(guest_stats[eb]["first_ts"])
        candidates.append({
            "emoji": "🌅",
            "title": "Early Bird",
            "name": eb,
            "winners": {eb},
            "desc": f"First pour {eb_time}" if eb_time else "First pour",
        })
        no_name, no_data = max(guest_stats.items(), key=lambda x: x[1]["last_ts"])
        if len(guest_stats) > 1 and no_name != eb:
            no_time = _format_eastern_time(no_data["last_ts"])
            candidates.append({
                "emoji": "🦉",
                "title": "Night Owl",
                "name": no_name,
                "winners": {no_name},
                "desc": f"Last pour {no_time}" if no_time else "Latest pour",
            })

        chosen = []
        used = set()
        wins = {}
        multi = len(guest_stats) > 1
        if multi:
            for c in candidates:
                if len(chosen) >= 4:
                    break
                if any(w != mvp_name and wins.get(w, 0) == 0 for w in c["winners"]):
                    chosen.append(c)
                    used.add(c["title"])
                    for w in c["winners"]:
                        wins[w] = wins.get(w, 0) + 1
        for c in candidates:
            if len(chosen) >= 4:
                break
            if c["title"] in used:
                continue
            chosen.append(c)
            used.add(c["title"])
        awards = [{"emoji": c["emoji"], "title": c["title"], "name": c["name"], "desc": c["desc"]} for c in chosen]

    # Live Current Restock Checklist (non-archived inventory)
    cursor.execute(
        "SELECT id, item_name, category, container, current_pours, max_pours, COALESCE(is_secret, 0) "
        "FROM menu WHERE COALESCE(is_archived, 0) = 0 AND current_pours IS NOT NULL "
        "ORDER BY current_pours ASC, item_name ASC"
    )
    out_of_stock = []
    running_low = []
    kegs_status = []
    for mid, iname, cat, cont, curr, max_p, is_sec in cursor.fetchall():
        is_pct = cont in ("Draft", "Liquor") or cat in ("Wine", "Liquor", "Shot")
        pct = int(round((curr / max_p) * 100)) if (max_p and max_p > 0) else None
        item_info = {
            "id": mid,
            "name": iname,
            "category": cat or "",
            "container": cont or "",
            "current": curr,
            "max": max_p,
            "pct": pct,
            "is_secret": bool(is_sec),
        }
        if cont == "Draft" and not is_sec:
            kegs_status.append({
                **item_info,
                "poured_on_date": keg_night_pours.get(mid, 0),
            })
        if curr <= 0:
            out_of_stock.append(item_info)
        elif (is_pct and pct is not None and pct <= 25) or (not is_pct and curr <= 5):
            running_low.append(item_info)

    conn.close()
    return {
        "date": target_date_str,
        "default_date": default_date_str,
        "date_label": date_label,
        "recent_nights": recent_nights,
        "summary": {
            "total_drinks": total_drinks,
            "unique_guests": len(guest_stats),
            "total_cals": total_cals,
            "total_std_drinks": round(total_std_drinks, 1),
            "draft_pours": draft_pours,
            "shot_count": shot_count,
            "round_count": len(round_ids),
            "first_pour": first_pour,
            "last_pour": last_pour,
            "duration": duration_str,
            "peak_hour": peak_hour,
            "mvp": mvp,
            "leaderboard": leaderboard,
            "top_drinks": top_drinks,
            "awards": awards,
        },
        "restock": {
            "out_of_stock": out_of_stock,
            "running_low": running_low,
            "kegs_status": kegs_status,
            "secret_pours_count": secret_pours_count,
        },
    }


