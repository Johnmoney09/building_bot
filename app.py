import hashlib
import hmac
import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DB_PATH = os.getenv("DB_PATH", "building.db")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

app = FastAPI(title="Nib Building Manager")


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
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


def verify_admin(init_data: str) -> int:
    if os.getenv("DEV_BYPASS_AUTH") == "1":
        first_admin = next(iter(ADMIN_IDS), 0)
        if not first_admin:
            raise HTTPException(status_code=403, detail="No ADMIN_IDS configured")
        return first_admin

    if not init_data:
        raise HTTPException(status_code=401, detail="Open inside Telegram Mini App")

    vals = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = vals.pop("hash", "")
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(vals.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    calc_hash = hmac.new(secret, data_check.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(calc_hash, received_hash):
        raise HTTPException(status_code=401, detail="Invalid Telegram signature")

    user = json.loads(vals.get("user", "{}"))
    uid = int(user.get("id", 0))
    if uid not in ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Admin access only")
    return uid


def months_overdue(paid_until_d: date, today_d: date) -> int:
    if today_d <= paid_until_d:
        return 0
    months = (today_d.year - paid_until_d.year) * 12 + (today_d.month - paid_until_d.month)
    if today_d.day > paid_until_d.day:
        months += 1
    return max(1, months)


def compute_tenant_rows() -> list[dict]:
    today = date.today()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT * FROM tenants ORDER BY floor, room, id")
    rows = cur.fetchall()
    conn.close()

    out = []
    for r in rows:
        (
            tid, name, phone, floor, room, area, rate,
            work, c_start, c_end, paid_s, elec, water, updated_at
        ) = r
        paid_d = datetime.strptime(paid_s, "%Y-%m-%d").date()
        rem = (paid_d - today).days
        monthly_rent = area * rate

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

        total_due = rent_due + elec + water
        out.append({
            "id": tid, "full_name": name, "phone": phone, "floor": floor, "room": room,
            "area_sqm": area, "rate_per_sqm": rate, "monthly_rent": monthly_rent,
            "work_purpose": work, "contract_start": c_start, "contract_end": c_end,
            "paid_until": paid_s, "remaining_days": rem, "status": status,
            "overdue_from": overdue_from, "overdue_months": ov_months,
            "rent_due": rent_due, "electricity_due": elec, "water_due": water,
            "total_due": total_due, "updated_at": updated_at,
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


class PaymentLog(BaseModel):
    tenant_id: int
    category: str
    paid_until: str
    amount_paid: float


@app.get("/api/tenants")
def api_tenants(x_telegram_init_data: str = Header(default="")):
    verify_admin(x_telegram_init_data)
    return {"today": date.today().isoformat(), "tenants": compute_tenant_rows()}


@app.post("/api/tenants")
def api_create_tenant(payload: TenantCreate, x_telegram_init_data: str = Header(default="")):
    verify_admin(x_telegram_init_data)
    now_s = datetime.utcnow().isoformat()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO tenants (
            full_name, phone, floor, room, area_sqm, rate_per_sqm,
            work_purpose, contract_start, contract_end, paid_until,
            electricity_due, water_due, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            payload.full_name.strip(), payload.phone.strip(), payload.floor.strip(),
            payload.room.strip(), payload.area_sqm, payload.rate_per_sqm,
            payload.work_purpose.strip(), payload.contract_start.strip(),
            payload.contract_end.strip(), payload.paid_until.strip(),
            payload.electricity_due, payload.water_due, now_s,
        ),
    )
    conn.commit()
    tid = cur.lastrowid
    conn.close()
    return {"id": tid, "ok": True}


@app.post("/api/payments")
def api_record_payment(payload: PaymentLog, x_telegram_init_data: str = Header(default="")):
    verify_admin(x_telegram_init_data)
    cat = payload.category.upper().strip()
    if cat not in {"RENT", "ELECTRIC", "WATER"}:
        raise HTTPException(status_code=400, detail="Category must be RENT, ELECTRIC, or WATER")

    now_s = datetime.utcnow().isoformat()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO payments (tenant_id, category, paid_until, amount_paid, created_at) VALUES (?, ?, ?, ?, ?)",
        (payload.tenant_id, cat, payload.paid_until.strip(), payload.amount_paid, now_s),
    )
    if cat == "RENT":
        cur.execute(
            "UPDATE tenants SET paid_until = ?, updated_at = ? WHERE id = ?",
            (payload.paid_until.strip(), now_s, payload.tenant_id),
        )
    elif cat == "ELECTRIC":
        cur.execute(
            "UPDATE tenants SET electricity_due = MAX(0, electricity_due - ?), updated_at = ? WHERE id = ?",
            (payload.amount_paid, now_s, payload.tenant_id),
        )
    elif cat == "WATER":
        cur.execute(
            "UPDATE tenants SET water_due = MAX(0, water_due - ?), updated_at = ? WHERE id = ?",
            (payload.amount_paid, now_s, payload.tenant_id),
        )
    conn.commit()
    conn.close()
    return {"ok": True}


async def send_tg_message(chat_id: int, text: str) -> None:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    async with httpx.AsyncClient(timeout=15) as client:
        await client.post(url, json={"chat_id": chat_id, "text": text, "parse_mode": "HTML"})


def format_tenant_status(rows: list[dict], mode: str) -> str:
    if mode == "expiring":
        filtered = [t for t in rows if 0 <= t["remaining_days"] <= 15]
        header = "🔴 <b>15 ቀን ወይም ከዚያ በታች የቀራቸው</b>\n"
    elif mode == "due":
        filtered = [t for t in rows if t["status"] == "overdue" or t["total_due"] > 0]
        header = "⚠️ <b>ውዝፍ ክፍያ ያለባቸው</b>\n"
    else:
        filtered = rows
        header = "📋 <b>የሁሉም ተከራዮች ሁኔታ</b>\n"

    if not filtered:
        return header + "ምንም መረጃ አልተገኘም።"

    lines = [header]
    for t in filtered:
        if t["status"] == "overdue":
            badge = f"⚠️ ያለፈበት (ከ {t['overdue_from']} ጀምሮ)"
        elif t["status"] == "warning":
            badge = f"🔴 {t['remaining_days']} ቀን ቀረው"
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

    if not chat_id or uid not in ADMIN_IDS:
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
        paid_until = parts[3]
        amount = float(parts[4])
        now_s = datetime.utcnow().isoformat()
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO payments (tenant_id, category, paid_until, amount_paid, created_at) VALUES (?, ?, ?, ?, ?)",
            (tid, cat, paid_until, amount, now_s),
        )
        if cat == "RENT":
            cur.execute("UPDATE tenants SET paid_until = ?, updated_at = ? WHERE id = ?", (paid_until, now_s, tid))
        elif cat == "ELECTRIC":
            cur.execute("UPDATE tenants SET electricity_due = MAX(0, electricity_due - ?), updated_at = ? WHERE id = ?", (amount, now_s, tid))
        elif cat == "WATER":
            cur.execute("UPDATE tenants SET water_due = MAX(0, water_due - ?), updated_at = ? WHERE id = ?", (amount, now_s, tid))
        conn.commit()
        conn.close()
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
  <title>Building Manager</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root { --bg:#0d1021; --card:#171b33; --accent:#6d5dfc; --text:#f8fafc; --muted:#94a3b8; }
    body { margin:0; font-family:system-ui,sans-serif; background:var(--bg); color:var(--text); padding:14px; }
    .topbar { display:flex; justify-content:space-between; align-items:center; margin-bottom:14px; position:relative; }
    .menu-btn { background:#242a4d; color:#fff; border:none; border-radius:10px; padding:8px 12px; font-size:18px; cursor:pointer; }
    .dropdown { display:none; position:absolute; right:0; top:44px; background:#1f2547; border:1px solid #3b4478; border-radius:12px; padding:6px; z-index:20; min-width:170px; }
    .dropdown button { width:100%; text-align:left; background:none; color:#fff; border:none; padding:10px; border-radius:8px; cursor:pointer; }
    .dropdown button:hover { background:#2c3463; }
    .nav-grid { display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-bottom:14px; }
    .nav-btn { background:linear-gradient(135deg,#3b82f6,#6d5dfc); color:#fff; border:none; border-radius:14px; padding:14px; font-weight:700; cursor:pointer; }
    .panel { display:none; background:var(--card); border-radius:14px; padding:14px; margin-bottom:12px; }
    .panel.active { display:block; }
    .card { background:#101428; border:1px solid #2b335c; border-radius:12px; padding:12px; margin-bottom:10px; }
    .card.warning, .card.overdue { border-color:#ef4444; background:#2b1118; }
    input, select, button.submit { width:100%; box-sizing:border-box; padding:10px; margin-top:8px; border-radius:10px; border:1px solid #3b4478; background:#0d1021; color:#fff; }
    button.submit { background:var(--accent); border:none; font-weight:700; cursor:pointer; }
    .row2 { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
    .red { color:#fca5a5; font-weight:700; }
    .green { color:#86efac; font-weight:700; }
  </style>
</head>
<body>
  <div class="topbar">
    <div>
      <b>Building Manager</b><br/>
      <small id="adminStatus" style="color:var(--muted)">Loading...</small>
    </div>
    <button class="menu-btn" onclick="toggleMenu()">⋮</button>
    <div id="menuBox" class="dropdown">
      <button onclick="openTab('admin')">🛠️ Admin Panel</button>
      <button onclick="openTab('info')">👥 Customers Information</button>
      <button onclick="openTab('pay')">💳 Customer Payment</button>
    </div>
  </div>

  <div class="nav-grid">
    <button class="nav-btn" onclick="openTab('info')">Customers Information</button>
    <button class="nav-btn" onclick="openTab('pay')">Customer Payment</button>
  </div>

  <div id="tab-info" class="panel active">
    <h3>Customers Information</h3>
    <div id="infoList">በመጫን ላይ...</div>
  </div>

  <div id="tab-pay" class="panel">
    <h3>Customer Payment</h3>
    <form id="payForm">
      <label>ተከራይ ምረጥ</label>
      <select id="payTenant" name="tenant_id" required></select>
      <div id="payDueSummary" class="card" style="margin-top:10px;">ተከራይ ይምረጡ</div>
      <label>ክፍያ አይነት</label>
      <select name="category">
        <option value="RENT">Rent (ኪራይ)</option>
        <option value="ELECTRIC">Electric (መብራት)</option>
        <option value="WATER">Water (ውሃ)</option>
      </select>
      <input name="paid_until" placeholder="Paid Until YYYY-MM-DD" required />
      <input name="amount_paid" type="number" step="0.01" placeholder="Amount Paid (ETB)" required />
      <button class="submit" type="submit">ክፍያ መዝግብ</button>
    </form>
  </div>

  <div id="tab-admin" class="panel">
    <h3>🛠️ Admin Panel — አዲስ ተከራይ መዝግብ</h3>
    <form id="addForm">
      <input name="full_name" placeholder="Name" required />
      <input name="phone" placeholder="Phone" required />
      <div class="row2">
        <input name="floor" placeholder="Floor" required />
        <input name="room" placeholder="Room" required />
      </div>
      <div class="row2">
        <input name="area_sqm" type="number" step="0.01" placeholder="Area (m²)" required />
        <input name="rate_per_sqm" type="number" step="0.01" placeholder="Rate per m²" required />
      </div>
      <input name="work_purpose" placeholder="Work / Service" required />
      <div class="row2">
        <input name="contract_start" placeholder="Contract Start YYYY-MM-DD" required />
        <input name="contract_end" placeholder="Contract End YYYY-MM-DD" required />
      </div>
      <input name="paid_until" placeholder="Paid Until YYYY-MM-DD" required />
      <div class="row2">
        <input name="electricity_due" type="number" step="0.01" placeholder="Electric Due" value="0" />
        <input name="water_due" type="number" step="0.01" placeholder="Water Due" value="0" />
      </div>
      <button class="submit" type="submit">መዝግብ</button>
    </form>
  </div>

  <script>
    const tg = window.Telegram.WebApp;
    tg.ready();
    const initData = tg.initData || "";
    const headers = { "Content-Type": "application/json", "X-Telegram-Init-Data": initData };
    let tenantsCache = [];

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

    function renderPaySummary() {
      const tid = parseInt(document.getElementById("payTenant").value || "0", 10);
      const t = tenantsCache.find(x => x.id === tid);
      const box = document.getElementById("payDueSummary");
      if (!t) { box.textContent = "ተከራይ ይምረጡ"; return; }
      box.innerHTML = `
        <b>${t.full_name}</b> (${t.floor}/${t.room})<br/>
        Rent Due: <span class="red">${t.rent_due.toFixed(2)} ETB</span> |
        Electric: <span class="red">${t.electricity_due.toFixed(2)} ETB</span> |
        Water: <span class="red">${t.water_due.toFixed(2)} ETB</span><br/>
        Total Due: <b>${t.total_due.toFixed(2)} ETB</b> (Paid until: ${t.paid_until})
      `;
    }

    async function loadData() {
      const res = await fetch("/api/tenants", { headers });
      if (!res.ok) {
        document.getElementById("adminStatus").textContent = "Telegram ውስጥ ክፈተው (Admin only)";
        document.getElementById("infoList").innerHTML = "⛔ Admin auth አልተሳካም። በTelegram Mini App ውስጥ ይክፈቱ።";
        return;
      }
      const data = await res.json();
      tenantsCache = data.tenants || [];
      document.getElementById("adminStatus").textContent = `Admin • ${tenantsCache.length} tenants`;

      const sel = document.getElementById("payTenant");
      sel.innerHTML = tenantsCache.map(t => `<option value="${t.id}">${t.full_name} (${t.floor}/${t.room})</option>`).join("");
      sel.onchange = renderPaySummary;
      renderPaySummary();

      document.getElementById("infoList").innerHTML = tenantsCache.length ? tenantsCache.map(t => {
        const cls = (t.status === "warning" || t.status === "overdue") ? `card ${t.status}` : "card";
        const daysTxt = t.status === "overdue"
          ? `<span class="red">⚠️ ያለፈበት (ከ ${t.overdue_from} ጀምሮ)</span>`
          : (t.status === "warning"
            ? `<span class="red">🔴 ${t.remaining_days} ቀን ቀረው</span>`
            : `<span class="green">${t.remaining_days} ቀን ቀረው</span>`);
        return `
          <div class="${cls}">
            <b>${t.full_name}</b> • Floor ${t.floor} / Room ${t.room}<br/>
            Area: ${t.area_sqm} m² | Rate: ${t.rate_per_sqm}/m² | Work: ${t.work_purpose}<br/>
            Contract: ${t.contract_start} → ${t.contract_end}<br/>
            ${daysTxt} (Paid until: ${t.paid_until})
          </div>
        `;
      }).join("") : "ምንም ተከራይ የለም።";
    }

    document.getElementById("addForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = Object.fromEntries(new FormData(e.target).entries());
      payload.area_sqm = parseFloat(payload.area_sqm);
      payload.rate_per_sqm = parseFloat(payload.rate_per_sqm);
      payload.electricity_due = parseFloat(payload.electricity_due || 0);
      payload.water_due = parseFloat(payload.water_due || 0);
      const res = await fetch("/api/tenants", { method: "POST", headers, body: JSON.stringify(payload) });
      if (res.ok) { e.target.reset(); await loadData(); openTab("info"); }
    });

    document.getElementById("payForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const payload = Object.fromEntries(new FormData(e.target).entries());
      payload.tenant_id = parseInt(payload.tenant_id, 10);
      payload.amount_paid = parseFloat(payload.amount_paid);
      const res = await fetch("/api/payments", { method: "POST", headers, body: JSON.stringify(payload) });
      if (res.ok) { e.target.reset(); await loadData(); }
    });

    loadData();
  </script>
</body>
</html>
    """
