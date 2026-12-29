import os
import sqlite3
from datetime import date, datetime, timedelta

import httpx
import psycopg
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
ADMIN_PANEL_PASSWORD = os.getenv("ADMIN_PANEL_PASSWORD", "06071216").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DB_PATH = os.getenv("DB_PATH", "building.db")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()

app = FastAPI(title="Nib Building Manager")

USE_PG = bool(DATABASE_URL)


def _pg_conn():
    return psycopg.connect(DATABASE_URL)


def _sqlite_conn():
    return sqlite3.connect(DB_PATH)


def init_db() -> None:
    if USE_PG:
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tenants (
                        id SERIAL PRIMARY KEY,
                        full_name TEXT NOT NULL,
                        phone TEXT NOT NULL,
                        floor TEXT NOT NULL,
                        room TEXT NOT NULL,
                        area_sqm DOUBLE PRECISION NOT NULL,
                        rate_per_sqm DOUBLE PRECISION NOT NULL,
                        work_purpose TEXT NOT NULL,
                        contract_start TEXT NOT NULL,
                        contract_end TEXT NOT NULL,
                        paid_until TEXT NOT NULL,
                        electricity_due DOUBLE PRECISION NOT NULL DEFAULT 0,
                        water_due DOUBLE PRECISION NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS payments (
                        id SERIAL PRIMARY KEY,
                        tenant_id INTEGER NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
                        category TEXT NOT NULL,
                        paid_until TEXT NOT NULL,
                        amount_paid DOUBLE PRECISION NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
            conn.commit()
        return

    conn = _sqlite_conn()
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS tenants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            phone TEXT NOT NULL,
            floor TEXT NOT NULL,
            room TEXT NOT NULL,
            area_sqm REAL NOT NULL,
            rate_per_sqm REAL NOT NULL,
            work_purpose TEXT NOT NULL,
            contract_start TEXT NOT NULL,
            contract_end TEXT NOT NULL,
            paid_until TEXT NOT NULL,
            electricity_due REAL NOT NULL DEFAULT 0,
            water_due REAL NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tenant_id INTEGER NOT NULL,
            category TEXT NOT NULL,
            paid_until TEXT NOT NULL,
            amount_paid REAL NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (tenant_id) REFERENCES tenants(id)
        )
        """
    )
    conn.commit()
    conn.close()


init_db()


def verify_password(x_admin_password: str) -> None:
    if not x_admin_password or x_admin_password.strip() != ADMIN_PANEL_PASSWORD:
        raise HTTPException(status_code=403, detail="Invalid Admin password")


def parse_iso_date(raw: str) -> date:
    s = (raw or "").strip()
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid date '{raw}'. Use YYYY-MM-DD.") from exc


def months_overdue(paid_until_d: date, today_d: date) -> int:
    if today_d <= paid_until_d:
        return 0
    months = (today_d.year - paid_until_d.year) * 12 + (today_d.month - paid_until_d.month)
    if today_d.day > paid_until_d.day:
        months += 1
    return max(1, months)


def fetch_all_tenants_raw() -> list[tuple]:
    if USE_PG:
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM tenants ORDER BY floor, room, id")
                return cur.fetchall()
    conn = _sqlite_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM tenants ORDER BY floor, room, id")
    rows = cur.fetchall()
    conn.close()
    return rows


def compute_tenant_rows() -> list[dict]:
    today = date.today()
    rows = fetch_all_tenants_raw()

    out = []
    for r in rows:
        (
            tid, name, phone, floor, room, area, rate,
            work, c_start, c_end, paid_s, elec, water, updated_at
        ) = r
        try:
            paid_d = datetime.strptime(str(paid_s).strip(), "%Y-%m-%d").date()
        except ValueError:
            paid_d = today

        rem = (paid_d - today).days
        area_f = float(area or 0)
        rate_f = float(rate or 0)
        elec_f = float(elec or 0)
        water_f = float(water or 0)
        monthly_rent = area_f * rate_f

        if rem < 0:
            status = "overdue"
            overdue_from = (paid_d + timedelta(days=1)).isoformat()
            ov_months = months_overdue(paid_d, today)
            rent_due = ov_months * monthly_rent
        elif rem <= 15:
            status = "warning"
            overdue_from = None
            ov_months = 0
            rent_due = 0.0
        else:
            status = "ok"
            overdue_from = None
            ov_months = 0
            rent_due = 0.0

        total_due = rent_due + elec_f + water_f
        out.append({
            "id": tid,
            "full_name": name,
            "phone": phone,
            "floor": floor,
            "room": room,
            "area_sqm": area_f,
            "rate_per_sqm": rate_f,
            "monthly_rent": monthly_rent,
            "work_purpose": work,
            "contract_start": c_start,
            "contract_end": c_end,
            "paid_until": paid_s,
            "remaining_days": rem,
            "status": status,
            "overdue_from": overdue_from,
            "overdue_months": ov_months,
            "rent_due": rent_due,
            "electricity_due": elec_f,
            "water_due": water_f,
            "total_due": total_due,
            "updated_at": updated_at,
        })
    return out


class TenantCreate(BaseModel):
    full_name: str
    phone: str
    floor: str
    room: str
    area_sqm: float
    rate_per_sqm: float
    work_purpose: str
    contract_start: str
    contract_end: str
    paid_until: str
    electricity_due: float = 0.0
    water_due: float = 0.0


class TenantEdit(TenantCreate):
    pass


class PaymentLog(BaseModel):
    tenant_id: int
    category: str
    paid_until: str
    amount_paid: float


@app.post("/api/auth/verify")
def api_verify_admin(x_admin_password: str = Header(default="")):
    verify_password(x_admin_password)
    return {"ok": True}


@app.get("/api/tenants")
def api_tenants():
    return {"today": date.today().isoformat(), "tenants": compute_tenant_rows()}


@app.post("/api/tenants")
def api_create_tenant(payload: TenantCreate, x_admin_password: str = Header(default="")):
    verify_password(x_admin_password)
    parse_iso_date(payload.contract_start)
    parse_iso_date(payload.contract_end)
    paid_d = parse_iso_date(payload.paid_until)
    now_s = datetime.utcnow().isoformat()
    vals = (
        payload.full_name.strip(), payload.phone.strip(), payload.floor.strip(),
        payload.room.strip(), float(payload.area_sqm), float(payload.rate_per_sqm),
        payload.work_purpose.strip(), payload.contract_start.strip(),
        payload.contract_end.strip(), paid_d.isoformat(),
        float(payload.electricity_due), float(payload.water_due), now_s,
    )

    if USE_PG:
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO tenants (
                        full_name, phone, floor, room, area_sqm, rate_per_sqm,
                        work_purpose, contract_start, contract_end, paid_until,
                        electricity_due, water_due, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    vals,
                )
                tid = cur.fetchone()[0]
            conn.commit()
        return {"id": tid, "ok": True}

    conn = _sqlite_conn()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO tenants (
            full_name, phone, floor, room, area_sqm, rate_per_sqm,
            work_purpose, contract_start, contract_end, paid_until,
            electricity_due, water_due, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        vals,
    )
    conn.commit()
    tid = cur.lastrowid
    conn.close()
    return {"id": tid, "ok": True}


@app.put("/api/tenants/{tid}")
def api_update_tenant(tid: int, payload: TenantEdit, x_admin_password: str = Header(default="")):
    verify_password(x_admin_password)
    parse_iso_date(payload.contract_start)
    parse_iso_date(payload.contract_end)
    paid_d = parse_iso_date(payload.paid_until)
    now_s = datetime.utcnow().isoformat()
    vals = (
        payload.full_name.strip(), payload.phone.strip(), payload.floor.strip(),
        payload.room.strip(), float(payload.area_sqm), float(payload.rate_per_sqm),
        payload.work_purpose.strip(), payload.contract_start.strip(),
        payload.contract_end.strip(), paid_d.isoformat(),
        float(payload.electricity_due), float(payload.water_due), now_s, tid,
    )

    if USE_PG:
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE tenants SET
                        full_name=%s, phone=%s, floor=%s, room=%s, area_sqm=%s, rate_per_sqm=%s,
                        work_purpose=%s, contract_start=%s, contract_end=%s, paid_until=%s,
                        electricity_due=%s, water_due=%s, updated_at=%s
                    WHERE id=%s
                    """,
                    vals,
                )
                changed = cur.rowcount
            conn.commit()
        if not changed:
            raise HTTPException(status_code=404, detail="Tenant not found")
        return {"ok": True}

    conn = _sqlite_conn()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE tenants SET
            full_name=?, phone=?, floor=?, room=?, area_sqm=?, rate_per_sqm=?,
            work_purpose=?, contract_start=?, contract_end=?, paid_until=?,
            electricity_due=?, water_due=?, updated_at=?
        WHERE id=?
        """,
        vals,
    )
    conn.commit()
    changed = cur.rowcount
    conn.close()
    if not changed:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return {"ok": True}


@app.delete("/api/tenants/{tid}")
def api_delete_tenant(tid: int, x_admin_password: str = Header(default="")):
    verify_password(x_admin_password)
    if USE_PG:
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM payments WHERE tenant_id = %s", (tid,))
                cur.execute("DELETE FROM tenants WHERE id = %s", (tid,))
                changed = cur.rowcount
            conn.commit()
        if not changed:
            raise HTTPException(status_code=404, detail="Tenant not found")
        return {"ok": True}

    conn = _sqlite_conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM payments WHERE tenant_id = ?", (tid,))
    cur.execute("DELETE FROM tenants WHERE id = ?", (tid,))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    if not changed:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return {"ok": True}


def record_payment_db(tenant_id: int, cat: str, paid_until: str, amount_paid: float) -> None:
    now_s = datetime.utcnow().isoformat()
    if USE_PG:
        with _pg_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO payments (tenant_id, category, paid_until, amount_paid, created_at) VALUES (%s, %s, %s, %s, %s)",
                    (tenant_id, cat, paid_until, amount_paid, now_s),
                )
                if cat == "RENT":
                    cur.execute("UPDATE tenants SET paid_until = %s, updated_at = %s WHERE id = %s", (paid_until, now_s, tenant_id))
                elif cat == "ELECTRIC":
                    cur.execute("UPDATE tenants SET electricity_due = GREATEST(0, electricity_due - %s), updated_at = %s WHERE id = %s", (amount_paid, now_s, tenant_id))
                elif cat == "WATER":
                    cur.execute("UPDATE tenants SET water_due = GREATEST(0, water_due - %s), updated_at = %s WHERE id = %s", (amount_paid, now_s, tenant_id))
            conn.commit()
        return

    conn = _sqlite_conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO payments (tenant_id, category, paid_until, amount_paid, created_at) VALUES (?, ?, ?, ?, ?)",
        (tenant_id, cat, paid_until, amount_paid, now_s),
    )
    if cat == "RENT":
        cur.execute("UPDATE tenants SET paid_until = ?, updated_at = ? WHERE id = ?", (paid_until, now_s, tenant_id))
    elif cat == "ELECTRIC":
        cur.execute("UPDATE tenants SET electricity_due = MAX(0, electricity_due - ?), updated_at = ? WHERE id = ?", (amount_paid, now_s, tenant_id))
    elif cat == "WATER":
        cur.execute("UPDATE tenants SET water_due = MAX(0, water_due - ?), updated_at = ? WHERE id = ?", (amount_paid, now_s, tenant_id))
    conn.commit()
    conn.close()


@app.post("/api/payments")
def api_record_payment(payload: PaymentLog, x_admin_password: str = Header(default="")):
    verify_password(x_admin_password)
    cat = payload.category.upper().strip()
    if cat not in {"RENT", "ELECTRIC", "WATER"}:
        raise HTTPException(status_code=400, detail="Category must be RENT, ELECTRIC, or WATER")
    paid_d = parse_iso_date(payload.paid_until)
    record_payment_db(payload.tenant_id, cat, paid_d.isoformat(), float(payload.amount_paid))
    return {"ok": True}


async def send_tg_message(chat_id: int, text: str) -> None:
    if not BOT_TOKEN:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=15) as client:
        await client.post(url, json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"})


def format_tenant_status(rows: list[dict], mode: str) -> str:
    if mode == "expiring":
        filtered = [t for t in rows if 0 <= t["remaining_days"] <= 15]
        header = "🟡 <b>15 ቀን ወይም ከዚያ በታች የቀራቸው</b>\n"
    elif mode == "due":
        filtered = [t for t in rows if t["status"] == "overdue" or t["total_due"] > 0]
        header = "🔴 <b>ውዝፍ ክፍያ ያለባቸው</b>\n"
    else:
        filtered = rows
        header = "📋 <b>የሁሉም ተከራዮች ሁኔታ</b>\n"

    if not filtered:
        return header + "ምንም መረጃ አልተገኘም።"

    lines = [header]
    for t in filtered:
        if t["status"] == "overdue":
            badge = f"🔴 ያለፈበት (ከ {t['overdue_from']} ጀምሮ)"
        elif t["status"] == "warning":
            badge = f"🟡 {t['remaining_days']} ቀን ቀረው"
        else:
            badge = f"🟢 {t['remaining_days']} ቀን ቀረው"

        lines.append(
            f"• <b>#{t['id']} {t['full_name']}</b> ({t['floor']}/{t['room']}) — {badge}\n"
            f"  ኪራይ: {t['rent_due']:,.2f} | መብራት: {t['electricity_due']:,.2f} | ውሃ: {t['water_due']:,.2f} | ድምር: <b>{t['total_due']:,.2f} ETB</b>"
        )
    return "\n".join(lines)


@app.post("/webhook")
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET:
        sec = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if sec != WEBHOOK_SECRET:
            raise HTTPException(status_code=403, detail="Forbidden")

    data = await request.json()
    msg = data.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    uid = (msg.get("from") or {}).get("id")
    text = (msg.get("text") or "").strip()

    if not chat_id or (ADMIN_IDS and uid not in ADMIN_IDS):
        return {"ok": True}

    parts = text.split()
    cmd = parts[0].lower() if parts else ""

    if cmd == "/status":
        await send_tg_message(chat_id, format_tenant_status(compute_tenant_rows(), "all"))
    elif cmd == "/expiring":
        await send_tg_message(chat_id, format_tenant_status(compute_tenant_rows(), "expiring"))
    elif cmd == "/due":
        await send_tg_message(chat_id, format_tenant_status(compute_tenant_rows(), "due"))
    elif cmd == "/set_paid":
        if len(parts) != 5:
            await send_tg_message(chat_id, "አጠቃቀም: /set_paid &lt;id&gt; &lt;RENT|ELECTRIC|WATER&gt; &lt;YYYY-MM-DD&gt; &lt;amount&gt;")
            return {"ok": True}
        tid = int(parts[1])
        cat = parts[2].upper()
        paid_until = parse_iso_date(parts[3]).isoformat()
        amount = float(parts[4])
        record_payment_db(tid, cat, paid_until, amount)
        await send_tg_message(chat_id, f"✅ #{tid} ({cat}) ክፍያ ተመዝግቧል።")
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index():
    return """
<!doctype html>
<html lang="am">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Nib Building Manager</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root { --bg:#0d1021; --card:#171b33; --accent:#6d5dfc; --text:#f8fafc; --muted:#94a3b8; }
    body { margin:0; font-family:system-ui,sans-serif; background:var(--bg); color:var(--text); padding:12px; }
    .topbar { display:flex; justify-content:space-between; align-items:center; margin-bottom:12px; position:relative; }
    .menu-btn { background:#242a4d; color:#fff; border:none; border-radius:10px; padding:8px 12px; font-size:18px; cursor:pointer; }
    .dropdown { display:none; position:absolute; right:0; top:44px; background:#1f2547; border:1px solid #3b4478; border-radius:12px; padding:6px; z-index:20; min-width:190px; }
    .dropdown button { width:100%; text-align:left; background:none; color:#fff; border:none; padding:10px; border-radius:8px; cursor:pointer; }
    .dropdown button:hover { background:#2c3463; }
    .nav-grid { display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-bottom:12px; }
    .nav-btn { background:linear-gradient(135deg,#3b82f6,#6d5dfc); color:#fff; border:none; border-radius:14px; padding:13px; font-weight:700; cursor:pointer; }
    .panel { display:none; background:var(--card); border-radius:14px; padding:12px; margin-bottom:12px; }
    .panel.active { display:block; }
    .table-wrap { overflow-x:auto; border-radius:10px; border:1px solid #2b335c; }
    table { width:100%; border-collapse:collapse; font-size:12px; min-width:680px; }
    th, td { padding:8px 10px; border-bottom:1px solid #242b4e; text-align:left; }
    th { background:#101428; color:#cbd5e1; font-weight:700; }
    tr.warning { background:#3b320d; }
    tr.overdue { background:#3b0d14; }
    tr.ok { background:#0d2b1d; }
    label { display:block; font-size:12px; color:var(--muted); margin-top:8px; }
    input, select, button.submit, button.mini { width:100%; box-sizing:border-box; padding:9px; margin-top:6px; border-radius:10px; border:1px solid #3b4478; background:#0d1021; color:#fff; }
    button.submit { background:var(--accent); border:none; font-weight:700; cursor:pointer; }
    button.mini { width:auto; padding:5px 8px; font-size:11px; border:none; cursor:pointer; background:#2563eb; display:inline-block; margin-top:0; }
    .row2 { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
    .yellow { color:#fde047; font-weight:700; }
    .red { color:#fca5a5; font-weight:700; }
    .green { color:#86efac; font-weight:700; }
    .pill { display:inline-block; padding:3px 8px; border-radius:999px; background:#242a4d; font-size:12px; }
  </style>
</head>
<body>
  <div class="topbar">
    <div>
      <b>Nib Building Manager</b><br/>
      <span id="roleBadge" class="pill">View Only</span>
    </div>
    <button class="menu-btn" onclick="toggleMenu()">⋮</button>
    <div id="menuBox" class="dropdown">
      <button onclick="openAdminPanel()">🛠️ Admin Panel</button>
      <button onclick="openTab('info')">👥 Customer Information</button>
      <button onclick="openTab('pay')">💳 Customer Payment</button>
      <button id="logoutBtn" style="display:none;color:#fca5a5;" onclick="logoutAdmin()">🔒 Lock Admin</button>
    </div>
  </div>

  <div class="nav-grid">
    <button class="nav-btn" onclick="openTab('info')">Customer Information</button>
    <button class="nav-btn" onclick="openTab('pay')">Customer Payment</button>
  </div>

  <div id="tab-info" class="panel active">
    <h3>Customer Information (Table List)</h3>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>#</th>
            <th>Name</th>
            <th>Floor/Room</th>
            <th>Area</th>
            <th>Rate</th>
            <th>Contract</th>
            <th>Status / Paid Until</th>
            <th>Actions</th>
          </tr>
        </thead>
        <tbody id="infoTableBody">
          <tr><td colspan="8">በመጫን ላይ...</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <div id="tab-pay" class="panel">
    <h3>Customer Payment</h3>
    <form id="payForm">
      <label>ተከራይ ምረጥ</label>
      <select id="payTenant" name="tenant_id" required></select>
      <div class="row2">
        <div>
          <label>ክፍያ አይነት</label>
          <select name="category">
            <option value="RENT">Rent (ኪራይ)</option>
            <option value="ELECTRIC">Electric (መብራት)</option>
            <option value="WATER">Water (ውሃ)</option>
          </select>
        </div>
        <div>
          <label>Paid Until (YYYY-MM-DD)</label>
          <input name="paid_until" placeholder="2026-12-31" required />
        </div>
      </div>
      <label>Amount Paid (ETB)</label>
      <input name="amount_paid" type="number" step="0.01" placeholder="0.00" required />
      <button class="submit" type="submit">ክፍያ መዝግብ</button>
    </form>

    <h4 style="margin-top:16px;">Payment Summary Table</h4>
    <div class="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Customer</th>
            <th>Floor/Room</th>
            <th>Rent Due</th>
            <th>Electric</th>
            <th>Water</th>
            <th>Total Due</th>
            <th>Paid Until</th>
          </tr>
        </thead>
        <tbody id="payTableBody">
          <tr><td colspan="7">በመጫን ላይ...</td></tr>
        </tbody>
      </table>
    </div>
  </div>

  <div id="tab-admin" class="panel">
    <h3 id="adminFormTitle">🛠️ Admin Panel — አዲስ ተከራይ መዝግብ</h3>
    <form id="tenantForm">
      <input type="hidden" name="edit_id" id="editId" />
      <label>Name</label>
      <input name="full_name" id="fName" required />
      <label>Phone</label>
      <input name="phone" id="fPhone" required />
      <div class="row2">
        <div><label>Floor</label><input name="floor" id="fFloor" placeholder="GF" required /></div>
        <div><label>Room</label><input name="room" id="fRoom" placeholder="1" required /></div>
      </div>
      <div class="row2">
        <div><label>Area (m²)</label><input name="area_sqm" id="fArea" type="number" step="0.01" required /></div>
        <div><label>Rate per m²</label><input name="rate_per_sqm" id="fRate" type="number" step="0.01" required /></div>
      </div>
      <label>Work / Service</label>
      <input name="work_purpose" id="fWork" required />
      <div class="row2">
        <div><label>Contract Start (YYYY-MM-DD)</label><input name="contract_start" id="fStart" placeholder="2026-01-01" required /></div>
        <div><label>Contract End (YYYY-MM-DD)</label><input name="contract_end" id="fEnd" placeholder="2026-12-31" required /></div>
      </div>
      <label>Paid Until (YYYY-MM-DD)</label>
      <input name="paid_until" id="fPaidUntil" placeholder="2026-12-31" required />
      <div class="row2">
        <div><label>Electric Due</label><input name="electricity_due" id="fElec" type="number" step="0.01" value="0" /></div>
        <div><label>Water Due</label><input name="water_due" id="fWater" type="number" step="0.01" value="0" /></div>
      </div>
      <button class="submit" type="submit" id="saveTenantBtn">መዝግብ</button>
      <button type="button" class="mini" style="width:100%;margin-top:6px;background:#475569;" onclick="resetTenantForm()">Cancel Edit</button>
    </form>
  </div>

  <script>
    const tg = window.Telegram.WebApp;
    tg.ready();
    let adminPassword = sessionStorage.getItem("admin_pass") || "";
    let isAdmin = false;
    let tenantsCache = [];

    function authHeaders() {
      const h = { "Content-Type": "application/json" };
      if (adminPassword) h["X-Admin-Password"] = adminPassword;
      return h;
    }

    function updateRoleUI() {
      document.getElementById("roleBadge").textContent = isAdmin ? "Admin Unlocked" : "View Only";
      document.getElementById("logoutBtn").style.display = isAdmin ? "block" : "none";
      renderAllTables();
    }

    function toggleMenu() {
      const box = document.getElementById("menuBox");
      box.style.display = box.style.display === "block" ? "none" : "block";
    }

    function openTab(name) {
      document.getElementById("menuBox").style.display = "none";
      for (const id of ["info", "pay", "admin"]) {
        document.getElementById("tab-" + id).classList.toggle("active", id === name);
      }
    }

    async function ensureAdminPassword() {
      if (isAdmin && adminPassword) return true;
      const entered = prompt("Admin Password ያስገቡ:");
      if (!entered) return false;
      const res = await fetch("/api/auth/verify", {
        method: "POST",
        headers: { "X-Admin-Password": entered.trim() }
      });
      if (!res.ok) {
        alert("የተሳሳተ Password ነው!");
        return false;
      }
      adminPassword = entered.trim();
      sessionStorage.setItem("admin_pass", adminPassword);
      isAdmin = true;
      updateRoleUI();
      return true;
    }

    async function openAdminPanel() {
      document.getElementById("menuBox").style.display = "none";
      const ok = await ensureAdminPassword();
      if (ok) openTab("admin");
    }

    function logoutAdmin() {
      adminPassword = "";
      isAdmin = false;
      sessionStorage.removeItem("admin_pass");
      document.getElementById("menuBox").style.display = "none";
      updateRoleUI();
      openTab("info");
    }

    function resetTenantForm() {
      document.getElementById("tenantForm").reset();
      document.getElementById("editId").value = "";
      document.getElementById("adminFormTitle").textContent = "🛠️ Admin Panel — አዲስ ተከራይ መዝግብ";
      document.getElementById("saveTenantBtn").textContent = "መዝግብ";
    }

    async function startEdit(id) {
      if (!(await ensureAdminPassword())) return;
      const t = tenantsCache.find(x => x.id === id);
      if (!t) return;
      document.getElementById("editId").value = t.id;
      document.getElementById("fName").value = t.full_name;
      document.getElementById("fPhone").value = t.phone;
      document.getElementById("fFloor").value = t.floor;
      document.getElementById("fRoom").value = t.room;
      document.getElementById("fArea").value = t.area_sqm;
      document.getElementById("fRate").value = t.rate_per_sqm;
      document.getElementById("fWork").value = t.work_purpose;
      document.getElementById("fStart").value = t.contract_start;
      document.getElementById("fEnd").value = t.contract_end;
      document.getElementById("fPaidUntil").value = t.paid_until;
      document.getElementById("fElec").value = t.electricity_due;
      document.getElementById("fWater").value = t.water_due;
      document.getElementById("adminFormTitle").textContent = `✏️ Edit Tenant #${t.id}`;
      document.getElementById("saveTenantBtn").textContent = "አዘምን (Update)";
      openTab("admin");
    }

    async function deleteTenant(id) {
      if (!(await ensureAdminPassword())) return;
      if (!confirm(`ተከራይ #${id} ይሰረዝ?`)) return;
      const res = await fetch(`/api/tenants/${id}`, { method: "DELETE", headers: authHeaders() });
      if (!res.ok) {
        alert(`መሰረዝ አልተሳካም (${res.status}): ${await res.text()}`);
        return;
      }
      await loadData();
    }

    function statusRowClass(t) {
      if (t.status === "overdue") return "overdue";
      if (t.status === "warning") return "warning";
      return "ok";
    }

    function renderAllTables() {
      const sel = document.getElementById("payTenant");
      const prev = sel.value;
      sel.innerHTML = tenantsCache.map(t => `<option value="${t.id}">${t.full_name} (${t.floor}/${t.room})</option>`).join("");
      if (prev) sel.value = prev;

      const infoBody = document.getElementById("infoTableBody");
      const payBody = document.getElementById("payTableBody");

      if (!tenantsCache.length) {
        infoBody.innerHTML = `<tr><td colspan="8">ምንም የተመዘገበ ተከራይ የለም።</td></tr>`;
        payBody.innerHTML = `<tr><td colspan="7">ምንም የክፍያ መረጃ የለም።</td></tr>`;
        return;
      }

      infoBody.innerHTML = tenantsCache.map(t => {
        const cls = statusRowClass(t);
        const statusText = t.status === "overdue"
          ? `<span class="red">🔴 ከ ${t.overdue_from}</span>`
          : (t.status === "warning"
            ? `<span class="yellow">🟡 ${t.remaining_days}d (${t.paid_until})</span>`
            : `<span class="green">🟢 ${t.remaining_days}d (${t.paid_until})</span>`);
        const actions = isAdmin
          ? `<button class="mini" onclick="startEdit(${t.id})">Edit</button> <button class="mini" style="background:#dc2626;" onclick="deleteTenant(${t.id})">Del</button>`
          : `<span style="color:#64748b;">Lock</span>`;
        return `
          <tr class="${cls}">
            <td>${t.id}</td>
            <td><b>${t.full_name}</b><br/><span style="color:#94a3b8;">${t.phone}</span></td>
            <td>${t.floor}/${t.room}</td>
            <td>${t.area_sqm} m²</td>
            <td>${t.rate_per_sqm}</td>
            <td>${t.contract_start} → ${t.contract_end}</td>
            <td>${statusText}</td>
            <td>${actions}</td>
          </tr>
        `;
      }).join("");

      payBody.innerHTML = tenantsCache.map(t => {
        const cls = statusRowClass(t);
        return `
          <tr class="${cls}">
            <td><b>${t.full_name}</b></td>
            <td>${t.floor}/${t.room}</td>
            <td>${t.rent_due.toFixed(2)}</td>
            <td>${t.electricity_due.toFixed(2)}</td>
            <td>${t.water_due.toFixed(2)}</td>
            <td><b class="${t.total_due > 0 ? 'red' : 'green'}">${t.total_due.toFixed(2)}</b></td>
            <td>${t.paid_until}</td>
          </tr>
        `;
      }).join("");
    }

    async function loadData() {
      const res = await fetch("/api/tenants");
      if (!res.ok) {
        document.getElementById("infoTableBody").innerHTML = `<tr><td colspan="8">Load error (${res.status})</td></tr>`;
        return;
      }
      const data = await res.json();
      tenantsCache = data.tenants || [];
      renderAllTables();
    }

    document.getElementById("tenantForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!(await ensureAdminPassword())) return;
      const editId = document.getElementById("editId").value;
      const payload = {
        full_name: document.getElementById("fName").value,
        phone: document.getElementById("fPhone").value,
        floor: document.getElementById("fFloor").value,
        room: document.getElementById("fRoom").value,
        area_sqm: parseFloat(document.getElementById("fArea").value),
        rate_per_sqm: parseFloat(document.getElementById("fRate").value),
        work_purpose: document.getElementById("fWork").value,
        contract_start: document.getElementById("fStart").value,
        contract_end: document.getElementById("fEnd").value,
        paid_until: document.getElementById("fPaidUntil").value,
        electricity_due: parseFloat(document.getElementById("fElec").value || 0),
        water_due: parseFloat(document.getElementById("fWater").value || 0),
      };
      const url = editId ? `/api/tenants/${editId}` : "/api/tenants";
      const method = editId ? "PUT" : "POST";
      const res = await fetch(url, { method, headers: authHeaders(), body: JSON.stringify(payload) });
      if (!res.ok) {
        alert(`ማስቀመጥ አልተሳካም (${res.status}): ${await res.text()}`);
        return;
      }
      resetTenantForm();
      await loadData();
      openTab("info");
    });

    document.getElementById("payForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!(await ensureAdminPassword())) return;
      const fd = new FormData(e.target);
      const payload = {
        tenant_id: parseInt(fd.get("tenant_id"), 10),
        category: fd.get("category"),
        paid_until: fd.get("paid_until"),
        amount_paid: parseFloat(fd.get("amount_paid")),
      };
      const res = await fetch("/api/payments", { method: "POST", headers: authHeaders(), body: JSON.stringify(payload) });
      if (!res.ok) {
        alert(`ክፍያ መመዝገብ አልተሳካም (${res.status}): ${await res.text()}`);
        return;
      }
      e.target.reset();
      await loadData();
      alert("ክፍያ ተመዝግቧል።");
    });

    if (adminPassword) {
      fetch("/api/auth/verify", { method: "POST", headers: { "X-Admin-Password": adminPassword } })
        .then(r => { isAdmin = r.ok; updateRoleUI(); });
    }
    loadData();
  </script>
</body>
</html>
    """
