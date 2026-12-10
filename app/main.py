import os, math, time, secrets, asyncio, hashlib, hmac
from datetime import datetime, timezone
from typing import Optional
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Header, Query, Cookie, Response
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text, inspect
from sqlalchemy.exc import SQLAlchemyError
import qrcode
from io import BytesIO

APP_TITLE = "JEJU 119 SMART SAFETY MAP"
DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./safety.db")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "CHANGE_ME_BEFORE_DEPLOY")
EVENT_NAME = os.getenv("EVENT_NAME", "제주 성산일출축제")
EVENT_LAT = float(os.getenv("EVENT_LAT", "33.4585"))
EVENT_LON = float(os.getenv("EVENT_LON", "126.9408"))
BASE_GRID_METERS = 10
MIN_CELL_DISPLAY_COUNT = 1
LOCATION_TTL_SECONDS = int(os.getenv("LOCATION_TTL_SECONDS", "180"))
HELP_TTL_HOURS = int(os.getenv("HELP_TTL_HOURS", "12"))
ADMIN_SESSION_MAX_AGE_SECONDS = 30 * 24 * 3600
STAFF_ACCESS_CODE = os.getenv("STAFF_ACCESS_CODE", "CHANGE_ME_STAFF_CODE")
STAFF_TTL_SECONDS = int(os.getenv("STAFF_TTL_SECONDS", "180"))
staff_tokens = {}

app = FastAPI(title=APP_TITLE)
app.mount("/static", StaticFiles(directory="app/static"), name="static")

with engine.begin() as conn:
    conn.execute(text("""
    CREATE TABLE IF NOT EXISTS cells (
      cell_id TEXT PRIMARY KEY, count INTEGER NOT NULL DEFAULT 0,
      updated_at REAL NOT NULL
    )
    """))
    conn.execute(text("""
    CREATE TABLE IF NOT EXISTS participants (
      participant_id TEXT PRIMARY KEY, cell_id TEXT NOT NULL,
      updated_at REAL NOT NULL
    )
    """))
    conn.execute(text("""
    CREATE TABLE IF NOT EXISTS staff_positions (
      staff_id TEXT PRIMARY KEY, lat REAL NOT NULL, lon REAL NOT NULL,
      zone TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL
    )
    """))
    # 안전요원 전화번호는 더 이상 서버에 저장하지 않습니다.
    conn.execute(text("DROP TABLE IF EXISTS staff_contacts"))
    conn.execute(text("""
    CREATE TABLE IF NOT EXISTS help_requests (
      id INTEGER PRIMARY KEY AUTOINCREMENT, participant_id TEXT NOT NULL,
      lat REAL NOT NULL, lon REAL NOT NULL, message TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT '접수', created_at REAL NOT NULL,
      assigned_staff_id TEXT, acknowledged_at REAL, completed_at REAL
    )
    """))
    # 기존 DB를 유지하면서 긴급요청 배정·확인·완료 이력을 위한 열을 추가합니다.
    help_columns = {column["name"] for column in inspect(conn).get_columns("help_requests")}
    for column_name, column_type in (
        ("assigned_staff_id", "TEXT"),
        ("acknowledged_at", "REAL"),
        ("completed_at", "REAL")
    ):
        if column_name not in help_columns:
            conn.execute(text(f"ALTER TABLE help_requests ADD COLUMN {column_name} {column_type}"))

class AdminLoginIn(BaseModel):
    password: str = Field(min_length=1, max_length=200)

class LocationIn(BaseModel):
    participant_id: str = Field(min_length=8, max_length=80)
    lat: float = Field(ge=33.0, le=34.0)
    lon: float = Field(ge=125.0, le=127.5)
    consent_version: str = Field(min_length=1, max_length=30)

class HelpIn(BaseModel):
    participant_id: str = Field(min_length=8, max_length=80)
    lat: float = Field(ge=33.0, le=34.0)
    lon: float = Field(ge=125.0, le=127.5)
    message: str = Field(default="도움이 필요합니다.", max_length=200)

class StaffIn(BaseModel):
    staff_id: str = Field(min_length=2, max_length=80)
    lat: float = Field(ge=33.0, le=34.0)
    lon: float = Field(ge=125.0, le=127.5)
    zone: str = Field(default="", max_length=80)

class StaffLoginIn(BaseModel):
    staff_id: str = Field(min_length=1, max_length=80)
    access_code: str = Field(min_length=4, max_length=100)

class StaffLocationIn(BaseModel):
    staff_id: str = Field(min_length=1, max_length=80)
    lat: float = Field(ge=33.0, le=34.0)
    lon: float = Field(ge=125.0, le=127.5)
    zone: str = Field(default="", max_length=80)

class ConnectionManager:
    def __init__(self): self.connections = set()
    async def connect(self, ws):
        await ws.accept(); self.connections.add(ws)
    def disconnect(self, ws): self.connections.discard(ws)
    async def broadcast(self, payload):
        dead = []
        for ws in list(self.connections):
            try: await ws.send_json(payload)
            except Exception: dead.append(ws)
        for ws in dead: self.disconnect(ws)

manager = ConnectionManager()

class StaffConnectionManager:
    def __init__(self):
        self.connections = {}

    def add(self, staff_id, ws):
        self.connections.setdefault(staff_id, set()).add(ws)

    def remove(self, staff_id, ws):
        if staff_id in self.connections:
            self.connections[staff_id].discard(ws)
            if not self.connections[staff_id]:
                self.connections.pop(staff_id, None)

    async def send(self, staff_id, payload):
        sockets = list(self.connections.get(staff_id, set()))
        dead = []
        for ws in sockets:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.remove(staff_id, ws)

    async def disconnect_staff(self, staff_id):
        for ws in list(self.connections.get(staff_id, set())):
            try:
                await ws.close(code=4401)
            except Exception:
                pass
            self.remove(staff_id, ws)

staff_connections = StaffConnectionManager()

def distance_meters(lat1, lon1, lat2, lon2):
    rad = math.pi / 180
    d_lat = (lat2 - lat1) * rad
    d_lon = (lon2 - lon1) * rad
    a = math.sin(d_lat / 2) ** 2 + math.cos(lat1 * rad) * math.cos(lat2 * rad) * math.sin(d_lon / 2) ** 2
    return 6371000 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))

def active_staff_positions(now=None):
    now = now or time.time()
    authenticated_ids = {
        session["staff_id"] for session in staff_tokens.values()
        if now - session["created_at"] <= 24 * 3600
    }
    # 실제 알림을 받을 WebSocket 연결까지 살아 있는 안전요원만 배정 후보로 사용합니다.
    connected_ids = set(staff_connections.connections.keys())
    eligible_ids = authenticated_ids.intersection(connected_ids)
    if not eligible_ids:
        return []
    with engine.begin() as conn:
        rows = conn.execute(text("""
          SELECT staff_id,lat,lon,zone,updated_at
          FROM staff_positions
          WHERE updated_at >= :cut
          ORDER BY staff_id
        """), {"cut": now - STAFF_TTL_SECONDS}).mappings().all()
    return [dict(row) for row in rows if row["staff_id"] in eligible_ids]

def assigned_help_requests(staff_id):
    with engine.begin() as conn:
        rows = conn.execute(text("""
          SELECT id,lat,lon,message,status,created_at,assigned_staff_id,acknowledged_at
          FROM help_requests
          WHERE assigned_staff_id=:staff_id AND status!='조치완료'
          ORDER BY created_at ASC
        """), {"staff_id": staff_id}).mappings().all()
    return [dict(row) for row in rows]

def require_staff_session(authorization):
    token = (authorization or "").removeprefix("Bearer ")
    session = staff_tokens.get(token)
    if not session or time.time() - session["created_at"] > 24 * 3600:
        staff_tokens.pop(token, None)
        raise HTTPException(401, "안전요원 인증이 만료되었습니다. 다시 로그인해 주세요.")
    return session

def make_admin_session_token():
    issued_at = str(int(time.time()))
    signature = hmac.new(
        ADMIN_PASSWORD.encode("utf-8"),
        f"jeju119-admin-session:{issued_at}".encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return f"{issued_at}.{signature}"

def valid_admin_session(token: Optional[str]):
    if not token or not ADMIN_PASSWORD or ADMIN_PASSWORD == "CHANGE_ME_BEFORE_DEPLOY":
        return False
    try:
        issued_text, supplied_signature = token.split(".", 1)
        issued_at = int(issued_text)
    except (ValueError, AttributeError):
        return False
    now = int(time.time())
    if issued_at > now + 30 or now - issued_at > ADMIN_SESSION_MAX_AGE_SECONDS:
        return False
    expected_signature = hmac.new(
        ADMIN_PASSWORD.encode("utf-8"),
        f"jeju119-admin-session:{issued_text}".encode("utf-8"),
        hashlib.sha256
    ).hexdigest()
    return secrets.compare_digest(supplied_signature, expected_signature)

def require_admin(password: Optional[str], session_token: Optional[str] = None):
    if not ADMIN_PASSWORD or ADMIN_PASSWORD == "CHANGE_ME_BEFORE_DEPLOY":
        raise HTTPException(503, "관리자 비밀번호를 서버 환경변수 ADMIN_PASSWORD로 설정해야 합니다.")
    password_ok = bool(password) and secrets.compare_digest(password, ADMIN_PASSWORD)
    if not password_ok and not valid_admin_session(session_token):
        raise HTTPException(401, "관리자 인증이 필요합니다. 다시 로그인해 주세요.")

def cell_for(lat, lon):
    y = (lat - EVENT_LAT) * 111320
    x = (lon - EVENT_LON) * 111320 * math.cos(math.radians(EVENT_LAT))
    gx, gy = math.floor(x / BASE_GRID_METERS), math.floor(y / BASE_GRID_METERS)
    return f"10:{gx}:{gy}"

def cell_center(gx, gy, grid_meters):
    x, y = (gx + 0.5) * grid_meters, (gy + 0.5) * grid_meters
    lat = EVENT_LAT + y / 111320
    lon = EVENT_LON + x / (111320 * math.cos(math.radians(EVENT_LAT)))
    return lat, lon

def clean_expired():
    now = time.time()
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM participants WHERE updated_at < :cut OR cell_id NOT LIKE '10:%'"), {"cut": now - LOCATION_TTL_SECONDS})
        conn.execute(text("DELETE FROM help_requests WHERE created_at < :cut AND status = '조치완료'"),
                     {"cut": now - HELP_TTL_HOURS * 3600})
        conn.execute(text("DELETE FROM staff_positions WHERE updated_at < :cut"), {"cut": now - STAFF_TTL_SECONDS})
        rows = conn.execute(text("SELECT cell_id, COUNT(*) AS n FROM participants GROUP BY cell_id")).mappings().all()
        conn.execute(text("DELETE FROM cells"))
        for row in rows:
            conn.execute(text("INSERT INTO cells(cell_id,count,updated_at) VALUES(:c,:n,:t)"),
                         {"c": row["cell_id"], "n": row["n"], "t": now})

def snapshot(grid_meters=10):
    if grid_meters not in (10, 50, 100):
        raise HTTPException(400, "격자 크기는 10m, 50m, 100m 중 하나여야 합니다.")
    clean_expired()
    now = time.time()
    with engine.begin() as conn:
        rows = conn.execute(text("SELECT cell_id, COUNT(*) AS n FROM participants GROUP BY cell_id")).mappings().all()
        people = conn.execute(text("SELECT participant_id,cell_id FROM participants ORDER BY participant_id")).mappings().all()
        helps = conn.execute(text("""
          SELECT id,lat,lon,message,status,created_at,assigned_staff_id,acknowledged_at
          FROM help_requests
          WHERE status!='조치완료'
          ORDER BY created_at ASC
        """)).mappings().all()
        staff = conn.execute(text("""
          SELECT p.staff_id,p.lat,p.lon,p.zone,p.updated_at
          FROM staff_positions p
          ORDER BY p.staff_id
        """)).mappings().all()
    factor = grid_meters // BASE_GRID_METERS
    aggregate = {}
    for r in rows:
        parts = str(r["cell_id"]).split(":")
        if len(parts) != 3 or parts[0] != "10":
            continue
        gx, gy = int(parts[1]), int(parts[2])
        ax, ay = math.floor(gx / factor), math.floor(gy / factor)
        aggregate[(ax, ay)] = aggregate.get((ax, ay), 0) + int(r["n"])
    cells = []
    visible_groups = {}
    for (gx, gy), count in aggregate.items():
        if count < MIN_CELL_DISPLAY_COUNT:
            continue
        visible_groups[(gx, gy)] = count
        lat, lon = cell_center(gx, gy, grid_meters)
        cells.append({"lat":lat, "lon":lon, "count":count, "updated_at":now})

    # 참여자 ID는 응답에 포함하지 않습니다. 선택된 격자 안에 임의의 익명 표시점을 배치합니다.
    # 원본 GPS 좌표는 저장하거나 반환하지 않습니다. 선택된 격자 안에 익명 표시점을 배치합니다.
    visitor_dots = []
    for person in people:
        parts = str(person["cell_id"]).split(":")
        if len(parts) != 3 or parts[0] != "10":
            continue
        base_x, base_y = int(parts[1]), int(parts[2])
        group_x, group_y = math.floor(base_x / factor), math.floor(base_y / factor)
        group_count = visible_groups.get((group_x, group_y), 0)
        if group_count < MIN_CELL_DISPLAY_COUNT:
            continue

        seed = f"{person['participant_id']}|{grid_meters}|{group_x}|{group_y}".encode("utf-8")
        digest = hashlib.sha256(seed).digest()
        offset_x = 0.1 + (int.from_bytes(digest[0:4], "big") / 4294967295) * 0.8
        offset_y = 0.1 + (int.from_bytes(digest[4:8], "big") / 4294967295) * 0.8
        lat = EVENT_LAT + ((group_y + offset_y) * grid_meters) / 111320
        lon = EVENT_LON + ((group_x + offset_x) * grid_meters) / (111320 * math.cos(math.radians(EVENT_LAT)))
        visitor_dots.append({"lat":lat, "lon":lon, "cell_count":group_count})

    return {"event": EVENT_NAME, "cells":cells, "visitor_dots":visitor_dots,
            "help_requests":[dict(h) for h in helps], "staff":[dict(x) for x in staff],
            "active_participants":sum(int(r["n"]) for r in rows), "server_time":now,
            "grid_meters":grid_meters, "ttl_seconds":LOCATION_TTL_SECONDS,
            "min_cell_display_count":MIN_CELL_DISPLAY_COUNT}

@app.get("/", response_class=HTMLResponse)
def home():
    return open("app/static/index.html", encoding="utf-8").read()

@app.get("/admin", response_class=HTMLResponse)
def admin():
    html = open("app/static/admin.html", encoding="utf-8").read()
    naver_client_id = os.getenv("NAVER_MAPS_CLIENT_ID", "").strip()
    if naver_client_id:
        html = html.replace("__NAVER_MAPS_CLIENT_ID__", naver_client_id)
    else:
        html = html.replace(
            '<script src="https://oapi.map.naver.com/openapi/v3/maps.js?ncpKeyId=__NAVER_MAPS_CLIENT_ID__"></script>',
            ''
        )
        html = html.replace(
            '네이버 지도 연결 준비 중…',
            '네이버 지도 API 키 미설정 · Render 환경변수 NAVER_MAPS_CLIENT_ID를 등록해 주세요.'
        )
    return HTMLResponse(html)

@app.get("/staff", response_class=HTMLResponse)
def staff_page():
    return open("app/static/staff.html", encoding="utf-8").read()

@app.get("/api/config")
def config():
    return {"event":EVENT_NAME, "lat":EVENT_LAT, "lon":EVENT_LON, "grid_meters":10, "available_grids":[10,50,100]}

@app.post("/api/location")
async def receive_location(data: LocationIn):
    cell = cell_for(data.lat, data.lon)
    now = time.time()
    with engine.begin() as conn:
        conn.execute(text("""
          INSERT INTO participants(participant_id,cell_id,updated_at) VALUES(:p,:c,:t)
          ON CONFLICT(participant_id) DO UPDATE SET cell_id=:c, updated_at=:t
        """), {"p":data.participant_id, "c":cell, "t":now})
    await manager.broadcast({"type":"update", "data":snapshot()})
    return {"ok":True, "message":"위치정보가 익명 구역 통계로 반영되었습니다."}

@app.post("/api/stop")
def stop_location(participant_id: str):
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM participants WHERE participant_id=:p"), {"p":participant_id})
    return {"ok":True}

@app.post("/api/help")
async def request_help(data: HelpIn):
    now = time.time()
    available_staff = active_staff_positions(now)
    nearest = min(
        available_staff,
        key=lambda person: distance_meters(data.lat, data.lon, person["lat"], person["lon"])
    ) if available_staff else None
    assigned_staff_id = nearest["staff_id"] if nearest else None

    with engine.begin() as conn:
        result = conn.execute(text("""
          INSERT INTO help_requests(
            participant_id,lat,lon,message,status,created_at,assigned_staff_id
          )
          VALUES(:p,:lat,:lon,:m,'접수',:t,:staff_id)
        """), {
            "p":data.participant_id,"lat":data.lat,"lon":data.lon,
            "m":data.message,"t":now,"staff_id":assigned_staff_id
        })
        request_id = result.lastrowid
        created = conn.execute(text("""
          SELECT id,lat,lon,message,status,created_at,assigned_staff_id,acknowledged_at
          FROM help_requests WHERE id=:id
        """), {"id":request_id}).mappings().first()

    # 기존 관리자 긴급 팝업 알림은 그대로 유지합니다.
    await manager.broadcast({"type":"update", "data":snapshot()})

    # 가장 가까운 접속 안전요원 1명에게만 별도 긴급 알림을 보냅니다.
    if assigned_staff_id and created:
        payload = dict(created)
        await staff_connections.send(assigned_staff_id, {
            "type":"staff_help_new",
            "request":payload
        })
        await staff_connections.send(assigned_staff_id, {
            "type":"staff_help_sync",
            "requests":assigned_help_requests(assigned_staff_id)
        })

    return {
        "ok":True,
        "request_id":request_id,
        "assigned_staff_id":assigned_staff_id,
        "message":"도움 요청이 접수되었습니다. 위급한 경우 119에도 직접 신고해 주세요."
    }

@app.post("/api/staff/login")
def staff_login(data: StaffLoginIn):
    if not STAFF_ACCESS_CODE or STAFF_ACCESS_CODE == "CHANGE_ME_STAFF_CODE":
        raise HTTPException(503, "서버의 STAFF_ACCESS_CODE 설정이 필요합니다.")
    if not secrets.compare_digest(data.access_code, STAFF_ACCESS_CODE):
        raise HTTPException(401, "안전요원 접속 코드가 올바르지 않습니다.")
    token = secrets.token_urlsafe(32)
    staff_tokens[token] = {"staff_id": data.staff_id, "created_at": time.time()}
    return {"ok": True, "token": token, "staff_id": data.staff_id}

@app.post("/api/staff/location")
async def staff_location(data: StaffLocationIn, authorization: Optional[str] = Header(default=None)):
    session = require_staff_session(authorization)
    if session["staff_id"] != data.staff_id:
        raise HTTPException(403, "인증된 안전요원 정보와 일치하지 않습니다.")
    now = time.time()
    with engine.begin() as conn:
        conn.execute(text("""INSERT INTO staff_positions(staff_id,lat,lon,zone,updated_at)
          VALUES(:id,:lat,:lon,:zone,:t) ON CONFLICT(staff_id) DO UPDATE SET
          lat=:lat,lon=:lon,zone=:zone,updated_at=:t"""),
          {"id":data.staff_id,"lat":data.lat,"lon":data.lon,"zone":data.zone,"t":now})
    await manager.broadcast({"type":"update", "data":snapshot()})
    return {"ok":True, "message":"안전요원 위치가 관리자 화면에 반영되었습니다."}

@app.get("/api/staff/help")
def staff_help_list(authorization: Optional[str] = Header(default=None)):
    session = require_staff_session(authorization)
    return {"requests": assigned_help_requests(session["staff_id"])}

@app.post("/api/staff/help/{request_id}/acknowledge")
async def staff_acknowledge_help(request_id: int, authorization: Optional[str] = Header(default=None)):
    session = require_staff_session(authorization)
    staff_id = session["staff_id"]
    now = time.time()
    with engine.begin() as conn:
        row = conn.execute(text("""
          SELECT status,assigned_staff_id FROM help_requests WHERE id=:id
        """), {"id":request_id}).mappings().first()
        if not row or row["assigned_staff_id"] != staff_id:
            raise HTTPException(404, "배정된 긴급 요청을 찾을 수 없습니다.")
        if row["status"] == "조치완료":
            raise HTTPException(409, "이미 처리 완료된 요청입니다.")
        if row["status"] == "접수":
            conn.execute(text("""
              UPDATE help_requests SET status='확인',acknowledged_at=:now
              WHERE id=:id AND assigned_staff_id=:staff_id AND status='접수'
            """), {"now":now,"id":request_id,"staff_id":staff_id})
    await manager.broadcast({"type":"update", "data":snapshot()})
    await staff_connections.send(staff_id, {
        "type":"staff_help_sync",
        "requests":assigned_help_requests(staff_id)
    })
    return {"ok":True,"status":"확인"}

@app.post("/api/staff/help/{request_id}/complete")
async def staff_complete_help(request_id: int, authorization: Optional[str] = Header(default=None)):
    session = require_staff_session(authorization)
    staff_id = session["staff_id"]
    now = time.time()
    with engine.begin() as conn:
        row = conn.execute(text("""
          SELECT status,assigned_staff_id FROM help_requests WHERE id=:id
        """), {"id":request_id}).mappings().first()
        if not row or row["assigned_staff_id"] != staff_id:
            raise HTTPException(404, "배정된 긴급 요청을 찾을 수 없습니다.")
        if row["status"] == "접수":
            raise HTTPException(409, "먼저 '확인(출동 수락)'을 눌러 주세요.")
        if row["status"] == "조치완료":
            return {"ok":True,"status":"조치완료"}
        conn.execute(text("""
          UPDATE help_requests SET status='조치완료',completed_at=:now
          WHERE id=:id AND assigned_staff_id=:staff_id AND status='확인'
        """), {"now":now,"id":request_id,"staff_id":staff_id})
    await manager.broadcast({"type":"update", "data":snapshot()})
    await staff_connections.send(staff_id, {
        "type":"staff_help_sync",
        "requests":assigned_help_requests(staff_id)
    })
    return {"ok":True,"status":"조치완료"}

@app.post("/api/staff/logout")
async def staff_logout(authorization: Optional[str] = Header(default=None)):
    token = (authorization or "").removeprefix("Bearer ")
    session = staff_tokens.pop(token, None)
    if session:
        await staff_connections.disconnect_staff(session["staff_id"])
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM staff_positions WHERE staff_id=:id"), {"id":session["staff_id"]})
        await manager.broadcast({"type":"update", "data":snapshot()})
    return {"ok":True}

@app.post("/api/admin/login")
def admin_login(data: AdminLoginIn, response: Response):
    require_admin(data.password)
    response.set_cookie(
        key="admin_session",
        value=make_admin_session_token(),
        max_age=ADMIN_SESSION_MAX_AGE_SECONDS,
        httponly=True,
        secure=True,
        samesite="strict",
        path="/"
    )
    return {"ok": True, "expires_in": ADMIN_SESSION_MAX_AGE_SECONDS}

@app.get("/api/admin/session")
def admin_session_status(admin_session: Optional[str] = Cookie(default=None)):
    if not valid_admin_session(admin_session):
        raise HTTPException(401, "관리자 로그인이 필요합니다.")
    return {"authenticated": True}

@app.post("/api/admin/logout")
def admin_logout(response: Response):
    response.delete_cookie(
        key="admin_session",
        path="/",
        secure=True,
        httponly=True,
        samesite="strict"
    )
    return {"ok": True}

@app.get("/api/admin/snapshot")
def admin_snapshot(
    grid_meters: int = Query(default=10),
    x_admin_password: Optional[str] = Header(default=None),
    admin_session: Optional[str] = Cookie(default=None)
):
    require_admin(x_admin_password, admin_session)
    return snapshot(grid_meters)

@app.post("/api/admin/help/{request_id}/resolve")
async def resolve_help(request_id: int, x_admin_password: Optional[str] = Header(default=None), admin_session: Optional[str] = Cookie(default=None)):
    require_admin(x_admin_password, admin_session)
    now = time.time()
    with engine.begin() as conn:
        row = conn.execute(text("SELECT assigned_staff_id,status FROM help_requests WHERE id=:id"), {"id":request_id}).mappings().first()
        if not row: raise HTTPException(404, "요청을 찾을 수 없습니다.")
        if row["status"] != "조치완료":
            conn.execute(text("""
              UPDATE help_requests SET status='조치완료',completed_at=:now WHERE id=:id
            """), {"now":now,"id":request_id})
    assigned_staff_id = row["assigned_staff_id"]
    if assigned_staff_id:
        await staff_connections.send(assigned_staff_id, {
            "type":"staff_help_sync",
            "requests":assigned_help_requests(assigned_staff_id)
        })
    await manager.broadcast({"type":"update", "data":snapshot()})
    return {"ok":True}

@app.post("/api/admin/clear")
def clear_event_data(x_admin_password: Optional[str] = Header(default=None), admin_session: Optional[str] = Cookie(default=None)):
    require_admin(x_admin_password, admin_session)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM participants"))
        conn.execute(text("DELETE FROM cells"))
        conn.execute(text("DELETE FROM help_requests"))
        conn.execute(text("DELETE FROM staff_positions"))
    return {"ok":True}

@app.get("/qr/visitor.png")
def visitor_qr():
    return make_qr("/")

@app.get("/qr/staff.png")
def staff_qr():
    return make_qr("/staff")

def make_qr(path):
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    if not base.startswith("https://"):
        raise HTTPException(503, "PUBLIC_BASE_URL에 배포된 HTTPS 주소를 설정해야 QR을 생성할 수 있습니다.")
    img = qrcode.make(base + path)
    buf = BytesIO(); img.save(buf, format="PNG"); buf.seek(0)
    return StreamingResponse(buf, media_type="image/png")

@app.websocket("/ws/staff")
async def staff_websocket_endpoint(ws: WebSocket):
    await ws.accept()
    staff_id = None
    try:
        auth = await ws.receive_json()
        token = auth.get("token") if isinstance(auth, dict) else None
        session = staff_tokens.get(token)
        if not session or time.time() - session["created_at"] > 24 * 3600:
            await ws.close(code=4401)
            return
        staff_id = session["staff_id"]
        staff_connections.add(staff_id, ws)
        await ws.send_json({
            "type":"staff_help_sync",
            "requests":assigned_help_requests(staff_id)
        })
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        if staff_id:
            staff_connections.remove(staff_id, ws)

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    # 지도 점·안전요원 연락처·도움 요청 위치는 관리자에게만 전달합니다.
    await ws.accept()
    try:
        auth = await ws.receive_json()
        require_admin(auth.get("password") if isinstance(auth, dict) else None, ws.cookies.get("admin_session"))
        manager.connections.add(ws)
        await ws.send_json({"type":"update","data":snapshot()})
        while True:
            await ws.receive_text()
    except HTTPException:
        await ws.close(code=4401)
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(ws)
