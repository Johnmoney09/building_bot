import hashlib
import hmac
import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from urllib.parse import parse_qsl

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DB_PATH = os.getenv("DB_PATH", "building.db")

app = FastAPI(title="Building Manager Mini App")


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
    conn.commit()
    conn.close()


init_db()


def verify_admin(init_data: str) -> int:
    # ለአካባቢ ሙከራ ብቻ (በምርት ላይ ባዶ እንዳይሆን ጠንቀቅ)
    if os.getenv("DEV_BYPASS_AUTH") == "1":
        first_admin = next(iter(ADMIN_IDS), 0)
        if not first_admin:
            raise HTTPException(status_code=403, detail="No ADMIN_IDS configured")
        return first_admin

    if not init_data:
        raise HTTPException(status_code=401, detail="Missing Telegram auth data")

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


class TenantUpdate(BaseModel):
    paid_until: str
    electricity_due: float
    water_due: float


def months_overdue(paid_until_d: date, today_d: date) -> int:
    if today_d <= paid_until_d:
        return 0
    months = (today_d.year - paid_until_d.year) * 12 + (today_d.month - paid_until_d.month)
    if today_d.day > paid_until_d.day:
        months += 1
    return max(1, months)


@app.get("/api/tenants")
def list_tenants(x_telegram_init_data: str = Header(default="")):
    verify_admin(x_telegram_init_data)
    today = date.today()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT * FROM tenants ORDER BY floor, room, id")
    rows = cur.fetchall()
    conn.close()

    result = []
    for r in rows:
        (
            tid, name, phone, floor, room, area, rate,
            work, c_start, c_end, paid_s, elec, water, updated_at
        ) = r
        paid_d = datetime.strptime(paid_s, "%Y-%m-%d").date()
        rem_days = (paid_d - today).days
        monthly_rent = area * rate

        if rem_days < 0:
            status = "overdue"
            overdue_from = (paid_d + timedelta(days=1)).isoformat()
            ov_months = months_overdue(paid_d, today)
            rent_due = ov_months * monthly_rent
        elif rem_days <= 15:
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
        result.append({
            "id": tid,
            "full_name": name,
            "phone": phone,
            "floor": floor,
            "room": room,
            "area_sqm": area,
            "rate_per_sqm": rate,
            "monthly_rent": monthly_rent,
            "work_purpose": work,
            "contract_start": c_start,
            "contract_end": c_end,
            "paid_until": paid_s,
            "remaining_days": rem_days,
            "status": status,
            "overdue_from": overdue_from,
            "overdue_months": ov_months,
            "rent_due": rent_due,
            "electricity_due": elec,
            "water_due": water,
            "total_due": total_due,
            "updated_at": updated_at,
        })
    return {"today": today.isoformat(), "tenants": result}


@app.post("/api/tenants")
def create_tenant(payload: TenantCreate, x_telegram_init_data: str = Header(default="")):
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
            payload.full_name.strip(),
            payload.phone.strip(),
            payload.floor.strip(),
            payload.room.strip(),
            payload.area_sqm,
            payload.rate_per_sqm,
            payload.work_purpose.strip(),
            payload.contract_start.strip(),
            payload.contract_end.strip(),
            payload.paid_until.strip(),
            payload.electricity_due,
            payload.water_due,
            now_s,
        ),
    )
    conn.commit()
    tid = cur.lastrowid
    conn.close()
    return {"id": tid, "ok": True}


@app.put("/api/tenants/{tid}")
def update_tenant(tid: int, payload: TenantUpdate, x_telegram_init_data: str = Header(default="")):
    verify_admin(x_telegram_init_data)
    now_s = datetime.utcnow().isoformat()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE tenants
        SET paid_until = ?, electricity_due = ?, water_due = ?, updated_at = ?
        WHERE id = ?
        """,
        (payload.paid_until.strip(), payload.electricity_due, payload.water_due, now_s, tid),
    )
    conn.commit()
    updated = cur.rowcount
    conn.close()
    if not updated:
        raise HTTPException(status_code=404, detail="Tenant not found")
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
    body { font-family: system-ui, sans-serif; margin: 0; padding: 14px; background: #0b1220; color: #f1f5f9; }
    h2 { margin: 0 0 12px; font-size: 18px; }
    .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-bottom: 14px; }
    .box { background: #1e293b; border-radius: 10px; padding: 10px; text-align: center; }
    .box b { display: block; font-size: 18px; }
    .card { background: #111827; border: 1px solid #334155; border-radius: 12px; padding: 12px; margin-bottom: 10px; }
    .card.warning { border-color: #ef4444; background: #2a1015; }
    .card.overdue { border-color: #dc2626; background: #3b0d14; }
    .badge-red { color: #fca5a5; font-weight: 700; }
    .badge-ok { color: #86efac; font-weight: 700; }
    form { background: #111827; border: 1px solid #334155; border-radius: 12px; padding: 12px; margin-bottom: 16px; }
    input, button { width: 100%; box-sizing: border-box; padding: 8px; margin-top: 6px; border-radius: 8px; border: 1px solid #475569; }
    input { background: #0f172a; color: #fff; }
    button { background: #2563eb; color: #fff; border: none; font-weight: 600; cursor: pointer; }
    .row2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
    .small-btn { margin-top: 8px; background: #0f766e; }
  </style>
</head>
<body>
  <h2>🏢 የተከራዮች አስተዳደር (Admin)</h2>

  <div class="grid">
    <div class="box"><span id="totalTenants">0</span><small>ጠቅላላ ተከራዮች</small></div>
    <div class="box"><span id="totalDue" class="badge-red">0.00</span><small>ጠቅላላ ዕዳ (ETB)</small></div>
  </div>

  <form id="addForm">
    <b>➕ አዲስ ተከራይ መዝግብ</b>
    <input name="full_name" placeholder="ሙሉ ስም (Name)" required />
    <input name="phone" placeholder="ስልክ (Phone)" required />
    <div class="row2">
      <input name="floor" placeholder="ፎቅ (Floor)" required />
      <input name="room" placeholder="ክፍል (Room)" required />
    </div>
    <div class="row2">
      <input name="area_sqm" type="number" step="0.01" placeholder="ስፋት m²" required />
      <input name="rate_per_sqm" type="number" step="0.01" placeholder="ዋጋ / m²" required />
    </div>
    <input name="work_purpose" placeholder="አገልግሎት (Work)" required />
    <div class="row2">
      <input name="contract_start" placeholder="Contract Start YYYY-MM-DD" required />
      <input name="contract_end" placeholder="Contract End YYYY-MM-DD" required />
    </div>
    <input name="paid_until" placeholder="Paid Until YYYY-MM-DD" required />
    <div class="row2">
      <input name="electricity_due" type="number" step="0.01" placeholder="መብራት ዕዳ" value="0" />
      <input name="water_due" type="number" step="0.01" placeholder="ውሃ ዕዳ" value="0" />
    </div>
    <button type="submit">መዝግብ</button>
  </form>

  <div id="tenantsList">በመጫን ላይ...</div>

  <script>
    const tg = window.Telegram.WebApp;
    tg.ready();
    const initData = tg.initData || "";
    const headers = { "Content-Type": "application/json", "X-Telegram-Init-Data": initData };

    async function loadTenants() {
      const res = await fetch("/api/tenants", { headers });
      if (!res.ok) {
        document.getElementById("tenantsList").innerHTML = "⛔ Admin መዳረሻ ተከልክሏል ወይም auth አልተሳካም።";
        return;
      }
      const data = await res.json();
      const tenants = data.tenants || [];
      document.getElementById("totalTenants").textContent = tenants.length;
      const sumDue = tenants.reduce((acc, t) => acc + t.total_due, 0);
      document.getElementById("totalDue").textContent = sumDue.toFixed(2);

      const container = document.getElementById("tenantsList");
      if (!tenants.length) {
        container.innerHTML = "<p>ምንም የተመዘገበ ተከራይ የለም።</p>";
        return;
      }

      container.innerHTML = tenants.map(t => {
        const cls = t.status === "overdue" ? "card overdue" : (t.status === "warning" ? "card warning" : "card");
        let statusText = `<span class="badge-ok">ቀሪ: ${t.remaining_days} ቀን (እስከ ${t.paid_until})</span>`;
        if (t.status === "warning") {
          statusText = `<span class="badge-red">🔴 15 ቀን አልቀረውም! ቀሪ: ${t.remaining_days} ቀን (እስከ ${t.paid_until})</span>`;
        } else if (t.status === "overdue") {
          statusText = `<span class="badge-red">⛔ ክፍያ አልፏል — ከ ${t.overdue_from} ጀምሮ (${t.overdue_months} ወር ኪራይ: ${t.rent_due.toFixed(2)})</span>`;
        }

        return `
          <div class="${cls}">
            <b>#${t.id} ${t.full_name}</b> • 📞 ${t.phone}<br/>
            Floor: ${t.floor} | Room: ${t.room} | Area: ${t.area_sqm} m² | Rate: ${t.rate_per_sqm}/m²<br/>
            Work: ${t.work_purpose}<br/>
            Contract: ${t.contract_start} → ${t.contract_end}<br/>
            ${statusText}<br/>
            ⚡ መብራት: ${t.electricity_due.toFixed(2)} | 💧 ውሃ: ${t.water_due.toFixed(2)}<br/>
            <b>ጠቅላላ ያለበት: ${t.total_due.toFixed(2)} ETB</b>
            <button class="small-btn" onclick="quickUpdate(${t.id}, '${t.paid_until}', ${t.electricity_due}, ${t.water_due})">
              ክፍያ / ዕዳ አዘምን
            </button>
          </div>
        `;
      }).join("");
    }

    async function quickUpdate(id, paidUntil, elec, water) {
      const newPaid = prompt("Paid Until (YYYY-MM-DD):", paidUntil);
      if (!newPaid) return;
      const newElec = parseFloat(prompt("መብራት ዕዳ (ETB):", elec) ?? elec);
      const newWater = parseFloat(prompt("ውሃ ዕዳ (ETB):", water) ?? water);
      await fetch(`/api/tenants/${id}`, {
        method: "PUT",
        headers,
        body: JSON.stringify({ paid_until: newPaid, electricity_due: newElec, water_due: newWater })
      });
      loadTenants();
    }

    document.getElementById("addForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const payload = Object.fromEntries(fd.entries());
      payload.area_sqm = parseFloat(payload.area_sqm);
      payload.rate_per_sqm = parseFloat(payload.rate_per_sqm);
      payload.electricity_due = parseFloat(payload.electricity_due || 0);
      payload.water_due = parseFloat(payload.water_due || 0);

      const res = await fetch("/api/tenants", {
        method: "POST",
        headers,
        body: JSON.stringify(payload)
      });
      if (res.ok) {
        e.target.reset();
        loadTenants();
      } else {
        alert("ማስገባት አልተሳካም።");
      }
    });

    loadTenants();
  </script>
</body>
</html>
    """
