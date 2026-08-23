from sqlalchemy import func, Column, Float, Integer, text
from sqlalchemy.orm import Session, joinedload
from sqlalchemy.exc import IntegrityError
from fastapi import FastAPI, Depends, Form, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from typing import List, Optional
from datetime import datetime, timezone
from geoalchemy2 import WKTElement
import hashlib
import redis
import math
import json
import random
import os
import requests

from app.core.database import SessionLocal, engine, Base, get_db
from app.core.security import (
    DEMO_USERS,
    create_access_token,
    hash_password,
    verify_password,
    validate_password_strength,
)
from app.models.patient import (
    PatientAlert,
    MobileClinic,
    CHVWorker,
    IncomingSmsLock,
    DispatchRoute,
    UserAccount,
)
from app.api.deps import get_current_user, require_roles
from app.worker import process_incoming_sms
from app.services.vrp_solver import AfyaRouteDispatcher
from app.services.nlp import _clinical_alignment


class SystemSetting(Base):
    __tablename__ = "system_settings"
    __table_args__ = {"extend_existing": True}
    id = Column(Integer, primary_key=True, index=True)
    w1 = Column(Float, default=0.6)
    w2 = Column(Float, default=0.3)
    w3 = Column(Float, default=0.1)


app = FastAPI(title="AfyaRoute AI API", version="1.0.0")


def make_point(lng: float, lat: float) -> WKTElement:
    return WKTElement(f"POINT({lng} {lat})", srid=4326)


def seed_demo_users(db: Session):
    for demo in DEMO_USERS:
        existing = db.query(UserAccount).filter(UserAccount.email == demo["email"]).first()
        if existing:
            existing.password_hash = hash_password(demo["password"])
            existing.full_name = demo["full_name"]
            existing.role = demo["role"]
            continue
        db.add(
            UserAccount(
                email=demo["email"],
                full_name=demo["full_name"],
                role=demo["role"],
                password_hash=hash_password(demo["password"]),
            )
        )
    db.commit()


def seed_mobile_clinics(db: Session):
    STANDARD_CLINICS = [
        {"name": "Rover 01 - Garissa Referral Hub", "lng": 39.6469, "lat": -0.4569},
        {"name": "Rover 02 - Bura Fast Response Unit", "lng": 39.9500, "lat": -1.1333},
        {"name": "Rover 03 - Fafi Medical Outreach", "lng": 40.1800, "lat": -0.6200},
        {"name": "Rover 04 - Masalani Medevac Base", "lng": 40.1167, "lat": -1.6833},
    ]
    standard_names = {c["name"] for c in STANDARD_CLINICS}
    # Clean up obsolete legacy clinic rows (e.g. Alpha Rover, Bravo Rover, Charlie Rover)
    db.query(MobileClinic).filter(~MobileClinic.name.in_(standard_names)).delete(synchronize_session=False)

    for c in STANDARD_CLINICS:
        existing = db.query(MobileClinic).filter(MobileClinic.name == c["name"]).first()
        if not existing:
            db.add(
                MobileClinic(
                    name=c["name"],
                    is_available=True,
                    location=make_point(c["lng"], c["lat"]),
                )
            )
        else:
            existing.location = make_point(c["lng"], c["lat"])
            existing.is_available = True
    db.commit()


def seed_standard_cases(db: Session):
    count = db.query(PatientAlert).count()
    if count == 0:
        sample_cases = [
            # Garissa Region
            {"phone": "+254712345678", "sms": "Dharura ya uzazi Garissa mjini karibu na hospitali", "lat": -0.4410, "lng": 39.6720, "urgency": 5, "immobility": 5, "region": "Garissa"},
            {"phone": "+254722000111", "sms": "Mgonjwa ana homa kali sana na hawezi kusimama", "lat": -0.4780, "lng": 39.6310, "urgency": 4, "immobility": 3, "region": "Garissa"},
            {"phone": "+254733444555", "sms": "Ajali ya pikipiki Garissa-Dadaab road, kuvunjika mguu", "lat": -0.4320, "lng": 39.6890, "urgency": 3, "immobility": 2, "region": "Garissa"},
            # Bura Region
            {"phone": "+254712345678", "sms": "Kuna mama anahitaji usaidizi wa dharura wa uzazi Bura", "lat": -1.1073, "lng": 39.9770, "urgency": 5, "immobility": 5, "region": "Bura"},
            {"phone": "+254722000111", "sms": "Mgonjwa ameumwa na nyoka mwenye sumu Bura East", "lat": -1.1123, "lng": 39.9495, "urgency": 5, "immobility": 4, "region": "Bura"},
            {"phone": "+254733444555", "sms": "Mtoto ana shida kubwa ya kupumua Chewele Bura", "lat": -1.1227, "lng": 39.9312, "urgency": 3, "immobility": 3, "region": "Bura"},
            # Fafi Region
            {"phone": "+254712345678", "sms": "Ajali mbaya sana hapa Fafi. Hakuna anayeweza kusonga.", "lat": -0.6191, "lng": 40.1933, "urgency": 5, "immobility": 5, "region": "Fafi"},
            {"phone": "+254722000111", "sms": "Mgonjwa mahututi Fafi, anahitaji ambulance mara moja", "lat": -0.6184, "lng": 40.1801, "urgency": 4, "immobility": 4, "region": "Fafi"},
            {"phone": "+254733444555", "sms": "Dharura ya mtoto mchanga Alinjugur Fafi", "lat": -0.6494, "lng": 40.2011, "urgency": 3, "immobility": 2, "region": "Fafi"},
            # Masalani Region
            {"phone": "+254712345678", "sms": "Mgonjwa anavuja damu nyingi Masalani South", "lat": -1.6620, "lng": 40.1280, "urgency": 5, "immobility": 5, "region": "Masalani"},
            {"phone": "+254722000111", "sms": "Mtoto amepoteza fahamu baada ya kuhara Ijara Masalani", "lat": -1.7100, "lng": 40.0950, "urgency": 4, "immobility": 4, "region": "Masalani"},
        ]
        for c in sample_cases:
            alignment = _clinical_alignment(c["urgency"], c["immobility"])
            db.add(
                PatientAlert(
                    phone_number=c["phone"],
                    raw_sms=c["sms"],
                    latitude=c["lat"],
                    longitude=c["lng"],
                    urgency_score=c["urgency"],
                    immobility_score=c["immobility"],
                    location=make_point(c["lng"], c["lat"]),
                    who_category=alignment["urgency_category"],
                    who_dhi_code=alignment["who_dhi_code"],
                    clinical_rationale=alignment["guideline"],
                    dispatch_status="pending",
                    timestamp=datetime.now(timezone.utc),
                )
            )
        db.commit()


def ensure_initial_routes(db: Session):
    try:
        clinics_db = db.query(
            MobileClinic.id,
            MobileClinic.name,
            func.ST_Y(MobileClinic.location).label("lat"),
            func.ST_X(MobileClinic.location).label("lng"),
        ).filter(MobileClinic.is_available == True).all()

        alerts_db = db.query(
            PatientAlert.id,
            PatientAlert.urgency_score,
            PatientAlert.immobility_score,
            func.ST_Y(PatientAlert.location).label("lat"),
            func.ST_X(PatientAlert.location).label("lng"),
        ).all()

        if clinics_db and alerts_db:
            clinics = [{"id": c.id, "name": c.name, "lat": c.lat, "lng": c.lng} for c in clinics_db]
            alerts = [{"id": a.id, "urgency": a.urgency_score, "immobility": a.immobility_score, "lat": a.lat, "lng": a.lng} for a in alerts_db if a.lat and a.lng]
            dispatcher = AfyaRouteDispatcher(clinics=clinics, alerts=alerts, w1=0.6, w2=0.3, w3=0.1)
            assignments = dispatcher.solve()
            if assignments:
                db.query(DispatchRoute).delete()
                for route in assignments:
                    coords = route.get("coordinates", [])
                    if len(coords) >= 2:
                        served = route.get("served_alert_ids", [])
                        db.add(
                            DispatchRoute(
                                clinic_id=route["clinic_id"],
                                alert_id=route.get("primary_alert_id"),
                                served_alert_ids=json.dumps(served),
                                route_geometry=WKTElement(
                                    "LINESTRING(" + ", ".join(f"{lng} {lat}" for lng, lat in coords) + ")",
                                    srid=4326,
                                ),
                            )
                        )
                db.commit()
    except Exception as e:
        print(f"Route bootstrap notice: {e}")
        db.rollback()


@app.on_event("startup")
def initialize_schema_and_settings():
    """Ensures PostGIS, tables, and default weights exist on launch."""
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis;"))
    Base.metadata.create_all(bind=engine)

    with engine.begin() as conn:
        conn.execute(text("""
            ALTER TABLE dispatch_routes
            ADD COLUMN IF NOT EXISTS served_alert_ids TEXT NOT NULL DEFAULT '[]';
        """))
        conn.execute(text("ALTER TABLE patient_alerts ADD COLUMN IF NOT EXISTS timestamp TIMESTAMP WITH TIME ZONE DEFAULT NOW();"))
        conn.execute(text("ALTER TABLE patient_alerts ADD COLUMN IF NOT EXISTS who_category VARCHAR;"))
        conn.execute(text("ALTER TABLE patient_alerts ADD COLUMN IF NOT EXISTS who_dhi_code VARCHAR;"))
        conn.execute(text("ALTER TABLE patient_alerts ADD COLUMN IF NOT EXISTS clinical_rationale VARCHAR;"))
        conn.execute(text("ALTER TABLE patient_alerts ADD COLUMN IF NOT EXISTS dispatch_status VARCHAR DEFAULT 'pending';"))
        conn.execute(text("""
            UPDATE patient_alerts
            SET timestamp = NOW() - (((10 - (id % 10)) * 7) || ' minutes')::interval
            WHERE timestamp IS NULL;
        """))
        conn.execute(text("""
            UPDATE patient_alerts
            SET location = ST_SetSRID(ST_MakePoint(longitude, latitude), 4326)
            WHERE location IS NULL AND latitude IS NOT NULL AND longitude IS NOT NULL;
        """))
        conn.execute(text("""
            UPDATE patient_alerts
            SET latitude = ST_Y(location), longitude = ST_X(location)
            WHERE location IS NOT NULL;
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_patient_alerts_location
            ON patient_alerts USING GIST (location);
        """))
        conn.execute(text("""
            CREATE INDEX IF NOT EXISTS idx_mobile_clinics_location
            ON mobile_clinics USING GIST (location);
        """))

    db = SessionLocal()
    try:
        settings_row = db.query(SystemSetting).first()
        if not settings_row:
            db.add(SystemSetting(id=1, w1=0.6, w2=0.3, w3=0.1))
            db.commit()
            print("⚙️ System weights initialized to default values (0.6, 0.3, 0.1)")
        seed_demo_users(db)
        seed_mobile_clinics(db)
        seed_standard_cases(db)
        ensure_initial_routes(db)
    finally:
        db.close()


redis_client = redis.Redis(host="localhost", port=6379, db=0, decode_responses=True)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

connected_clients: List[WebSocket] = []


class PatientPayload(BaseModel):
    phone_number: str
    latitude: float
    longitude: float
    urgency_score: int
    immobility_score: int
    raw_sms: str
    created_at: Optional[str] = None


class DispatchWeights(BaseModel):
    w1: float = 1.0
    w2: float = 1.0
    w3: float = 0.1


class LoginPayload(BaseModel):
    email: str
    password: str


class RegisterPayload(BaseModel):
    email: str
    full_name: str
    password: str
    role: str = "dispatcher"


class StatusUpdatePayload(BaseModel):
    status: str  # in-transit, resolved, delayed, pending


class UserOut(BaseModel):
    id: int
    email: str
    full_name: str
    role: str


def geocode_location_ors(location_name: str) -> dict:
    fallback = {"lat": -0.4533, "lng": 39.6469}
    api_key = os.getenv("ORS_API_KEY", "")
    if not api_key:
        print("WARNING: ORS_API_KEY missing. Using fallback coordinates.")
        return fallback

    url = f"https://api.openrouteservice.org/geocode/search?api_key={api_key}&text={location_name}, Kenya"
    try:
        res = requests.get(url, timeout=3.0)
        if res.status_code == 200:
            data = res.json()
            if data.get("features"):
                coords = data["features"][0]["geometry"]["coordinates"]
                return {"lat": coords[1], "lng": coords[0]}
    except Exception as e:
        print(f"Geocoding API failed: {e}")
    return fallback


def calculate_haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    a = (math.sin(delta_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2)
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


def fetch_and_sort_queue(db: Session):
    settings_row = db.query(SystemSetting).first()
    w1 = settings_row.w1 if settings_row else 0.6
    w2 = settings_row.w2 if settings_row else 0.3
    w3 = settings_row.w3 if settings_row else 0.1

    rows = (
        db.query(
            PatientAlert,
            func.ST_Y(PatientAlert.location).label("geo_lat"),
            func.ST_X(PatientAlert.location).label("geo_lng"),
        )
        .options(joinedload(PatientAlert.chv))
        .all()
    )

    available_clinics = db.query(
        MobileClinic.id,
        MobileClinic.name,
        func.ST_Y(MobileClinic.location).label("lat"),
        func.ST_X(MobileClinic.location).label("lng"),
    ).filter(MobileClinic.is_available == True).all()

    routes = db.query(DispatchRoute).all()
    assignment_by_alert: dict[int, DispatchRoute] = {}
    for route in routes:
        try:
            served = json.loads(route.served_alert_ids or "[]")
        except Exception:
            served = []
        for alert_id in served or ([route.alert_id] if route.alert_id else []):
            assignment_by_alert[int(alert_id)] = route

    clinic_name_by_id = {c.id: c.name for c in available_clinics}
    active_patients = []

    for p, geo_lat, geo_lng in rows:
        lat = float(geo_lat if geo_lat is not None else p.latitude or 0)
        lng = float(geo_lng if geo_lng is not None else p.longitude or 0)

        if available_clinics:
            dist_km = min(calculate_haversine_distance(c.lat, c.lng, lat, lng) for c in available_clinics)
        else:
            dist_km = 999.0

        normalized_dist = min(dist_km / 150.0, 1.0)
        priority_score = (w1 * (p.urgency_score or 0)) + (w2 * (p.immobility_score or 0)) - (w3 * normalized_dist)
        alignment = _clinical_alignment(p.urgency_score or 2, p.immobility_score or 2)
        assigned = assignment_by_alert.get(p.id)
        if p.timestamp is not None:
            reported_at = p.timestamp
        else:
            # Stable historical fallback for legacy records that had no timestamp
            reported_at = datetime.fromtimestamp(1724320000 + ((p.id or 1) * 360), tz=timezone.utc)
        if reported_at.tzinfo is None:
            reported_at = reported_at.replace(tzinfo=timezone.utc)

        if assigned:
            status = "in-transit"
        elif (p.urgency_score or 0) >= 5 and (datetime.now(timezone.utc) - reported_at).total_seconds() > 1800:
            status = "delayed"
        else:
            status = p.dispatch_status or "pending"

        active_patients.append({
            "id": p.id,
            "case_code": f"CASE-{p.id:03d}",
            "name": p.chv.name if p.chv else (f"Alert {p.phone_number}" if p.phone_number else "CHV Field Alert"),
            "reporter": p.chv.name if p.chv else "Unregistered CHV",
            "region": p.chv.assigned_region if p.chv else "Garissa",
            "sms": p.raw_sms,
            "urgency": p.urgency_score,
            "immobility": p.immobility_score,
            "lat": lat,
            "lng": lng,
            "distance": round(dist_km, 1),
            "priority_score": priority_score,
            "eta": math.ceil(dist_km / 0.8) if dist_km != 999.0 else None,
            "timestamp": reported_at.isoformat(),
            "who_category": p.who_category or alignment["urgency_category"],
            "who_dhi_code": p.who_dhi_code or alignment["who_dhi_code"],
            "clinical_rationale": p.clinical_rationale or alignment["guideline"],
            "status": status,
            "assigned_clinic": clinic_name_by_id.get(assigned.clinic_id) if assigned else None,
            "assigned_clinic_id": assigned.clinic_id if assigned else None,
        })

    active_patients.sort(key=lambda x: x["priority_score"], reverse=True)
    return active_patients


def fetch_saved_routes(db: Session):
    routes = db.query(
        DispatchRoute.id.label("id"),
        DispatchRoute.clinic_id.label("clinic_id"),
        DispatchRoute.alert_id.label("alert_id"),
        DispatchRoute.served_alert_ids.label("served_alert_ids"),
        func.ST_AsGeoJSON(DispatchRoute.route_geometry).label("geojson"),
        DispatchRoute.created_at.label("created_at"),
        MobileClinic.name.label("clinic_name"),
    ).outerjoin(MobileClinic, MobileClinic.id == DispatchRoute.clinic_id).order_by(DispatchRoute.created_at.desc()).all()

    serialized_routes = []
    for route in routes:
        try:
            geometry = json.loads(route.geojson)
            coordinates = geometry.get("coordinates", [])
        except Exception:
            coordinates = []

        try:
            served_alert_ids = json.loads(route.served_alert_ids or "[]")
        except Exception:
            served_alert_ids = []

        serialized_routes.append({
            "id": route.id,
            "clinic_id": route.clinic_id,
            "clinic_name": route.clinic_name,
            "alert_id": route.alert_id,
            "served_alert_ids": served_alert_ids,
            "coordinates": coordinates,
            "created_at": route.created_at.isoformat() if route.created_at else datetime.now(timezone.utc).isoformat(),
        })

    return serialized_routes


async def broadcast_updates(db: Session):
    queue = fetch_and_sort_queue(db)
    payload = json.dumps({"type": "ROUTE_UPDATE", "data": queue, "routes": fetch_saved_routes(db)})

    disconnected = []
    for client in connected_clients:
        try:
            await client.send_text(payload)
        except Exception:
            disconnected.append(client)

    for client in disconnected:
        if client in connected_clients:
            connected_clients.remove(client)


@app.post("/api/v1/auth/login")
async def login(payload: LoginPayload, db: Session = Depends(get_db)):
    user = db.query(UserAccount).filter(UserAccount.email == payload.email.lower()).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    token = create_access_token({"sub": str(user.id), "role": user.role, "email": user.email})
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {"id": user.id, "email": user.email, "full_name": user.full_name, "role": user.role},
    }


@app.post("/api/v1/auth/register", status_code=201)
async def register(payload: RegisterPayload, db: Session = Depends(get_db)):
    valid, message = validate_password_strength(payload.password)
    if not valid:
        raise HTTPException(status_code=400, detail=message)

    normalized_email = payload.email.strip().lower()
    existing = db.query(UserAccount).filter(UserAccount.email == normalized_email).first()
    if existing:
        raise HTTPException(status_code=409, detail="An account with this email already exists.")

    assigned_role = payload.role if payload.role in {"admin", "dispatcher", "viewer"} else "dispatcher"
    new_user = UserAccount(
        email=normalized_email,
        full_name=payload.full_name.strip(),
        role=assigned_role,
        password_hash=hash_password(payload.password),
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    token = create_access_token({"sub": str(new_user.id), "role": new_user.role, "email": new_user.email})
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {"id": new_user.id, "email": new_user.email, "full_name": new_user.full_name, "role": new_user.role},
    }


@app.get("/api/v1/auth/me")
async def me(user: UserAccount = Depends(get_current_user)):
    return {"id": user.id, "email": user.email, "full_name": user.full_name, "role": user.role}


@app.patch("/api/v1/patients/{alert_id}/status")
async def update_patient_status(
    alert_id: int,
    payload: StatusUpdatePayload,
    db: Session = Depends(get_db),
    user: UserAccount = Depends(require_roles("admin", "dispatcher")),
):
    alert = db.query(PatientAlert).filter(PatientAlert.id == alert_id).first()
    if not alert:
        raise HTTPException(status_code=404, detail="Patient alert not found")

    alert.dispatch_status = payload.status
    db.commit()
    await broadcast_updates(db)
    return {"status": "success", "alert_id": alert_id, "dispatch_status": alert.dispatch_status}


@app.get("/api/v1/clinics")
async def get_clinics(db: Session = Depends(get_db), user: UserAccount = Depends(get_current_user)):
    clinics = db.query(
        MobileClinic.id,
        MobileClinic.name,
        MobileClinic.is_available,
        func.ST_Y(MobileClinic.location).label("lat"),
        func.ST_X(MobileClinic.location).label("lng"),
    ).all()
    return [
        {
            "id": c.id,
            "name": c.name,
            "is_available": c.is_available,
            "lat": c.lat or -0.4569,
            "lng": c.lng or 39.6469,
        }
        for c in clinics
    ]


@app.get("/api/v1/cargo/supplies")
async def get_cargo_supplies(user: UserAccount = Depends(get_current_user)):
    return {
        "inventory": [
            {"item": "Medical Oxygen Cylinders (O2)", "category": "Respiratory", "stock": "14 Units", "status": "Optimal"},
            {"item": "Blood Group O-Universal Packs", "category": "Haemorrhage / ETAT", "stock": "6 Units", "status": "Priority"},
            {"item": "Ringer Lactate & Normal Saline IV", "category": "Shock / Dehydration", "stock": "32 Litres", "status": "Optimal"},
            {"item": "Obstetric Delivery & Haemorrhage Kits", "category": "Maternal Emergency", "stock": "8 Kits", "status": "Optimal"},
            {"item": "Polyvalent Snake Antivenom", "category": "ASAL Envenomation", "stock": "10 Vials", "status": "Ready"},
            {"item": "Pneumatic Trauma Splints & Cervical Collars", "category": "Trauma / Immobilization", "stock": "12 Units", "status": "Ready"},
        ],
        "assigned_fleet": "Garissa Mobile Emergency Fleet (Rovers 01 - 04)",
        "last_inspection": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


@app.get("/api/v1/dispatch/history")
async def get_dispatch_history(db: Session = Depends(get_db), user: UserAccount = Depends(get_current_user)):
    routes = db.query(
        DispatchRoute.id,
        DispatchRoute.clinic_id,
        DispatchRoute.alert_id,
        DispatchRoute.served_alert_ids,
        DispatchRoute.created_at,
        MobileClinic.name.label("clinic_name"),
    ).outerjoin(MobileClinic, MobileClinic.id == DispatchRoute.clinic_id).order_by(DispatchRoute.created_at.desc()).limit(20).all()

    results = []
    for r in routes:
        try:
            served = json.loads(r.served_alert_ids or "[]")
        except Exception:
            served = []
        results.append({
            "id": r.id,
            "clinic_name": r.clinic_name or "Mobile Clinic Rover",
            "served_cases": [f"CASE-{aid:03d}" for aid in served] or ([f"CASE-{r.alert_id:03d}"] if r.alert_id else []),
            "timestamp": r.created_at.isoformat() if r.created_at else datetime.now(timezone.utc).isoformat(),
            "status": "Completed / Dispatched",
        })
    return {"history": results}


@app.get("/api/v1/patients/queue")
async def get_queue(db: Session = Depends(get_db), user: UserAccount = Depends(get_current_user)):
    return fetch_and_sort_queue(db)


@app.get("/api/v1/dispatch/routes")
async def get_dispatch_routes(db: Session = Depends(get_db), user: UserAccount = Depends(get_current_user)):
    return {"routes": fetch_saved_routes(db)}


@app.get("/api/v1/dispatch/weights")
async def get_dispatch_weights(db: Session = Depends(get_db), user: UserAccount = Depends(get_current_user)):
    settings_row = db.query(SystemSetting).first()
    return {
        "w1": settings_row.w1 if settings_row else 0.6,
        "w2": settings_row.w2 if settings_row else 0.3,
        "w3": settings_row.w3 if settings_row else 0.1,
    }


@app.post("/api/patients", status_code=201)
async def create_patient_json(payload: PatientPayload, db: Session = Depends(get_db)):
    alignment = _clinical_alignment(payload.urgency_score, payload.immobility_score)
    reported_at = datetime.now(timezone.utc)
    if payload.created_at:
        try:
            reported_at = datetime.fromisoformat(payload.created_at.replace("Z", "+00:00"))
        except ValueError:
            reported_at = datetime.now(timezone.utc)

    new_alert = PatientAlert(
        phone_number=payload.phone_number,
        raw_sms=payload.raw_sms,
        latitude=payload.latitude,
        longitude=payload.longitude,
        urgency_score=payload.urgency_score,
        immobility_score=payload.immobility_score,
        location=make_point(payload.longitude, payload.latitude),
        timestamp=reported_at,
        who_category=alignment["urgency_category"],
        who_dhi_code=alignment["who_dhi_code"],
        clinical_rationale=alignment["guideline"],
        dispatch_status="pending",
    )
    db.add(new_alert)
    db.commit()
    db.refresh(new_alert)
    await broadcast_updates(db)
    return {"status": "success", "message": "Structured alert parsed and broadcasted"}


@app.post("/api/v1/webhook/sms")
async def receive_sms(
    from_number: str = Form(..., alias="from"),
    to_number: str = Form(..., alias="to"),
    text: str = Form(...),
    db: Session = Depends(get_db),
):
    content_string = f"{from_number}:{text}".strip().lower()
    message_hash = hashlib.sha256(content_string.encode()).hexdigest()
    cache_key = f"sms_idempotency:{message_hash}"

    try:
        is_new_message = redis_client.set(cache_key, "processed", nx=True, ex=600)
    except Exception:
        is_new_message = True

    if not is_new_message:
        print(f"BLOCKED DUPLICATE FROM: {from_number}")
        return PlainTextResponse("END Duplicate message ignored.")

    db.add(IncomingSmsLock(message_hash=message_hash, from_number=from_number, raw_text=text))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        print(f"BLOCKED DUPLICATE FROM DB LOCK: {from_number}")
        return PlainTextResponse("END Duplicate message ignored.")

    process_incoming_sms.delay(from_number, text)
    return PlainTextResponse("END Processing alert in the background.")


@app.post("/api/v1/webhook/ussd")
async def receive_ussd(
    sessionId: str = Form(...),
    serviceCode: str = Form(...),
    phoneNumber: str = Form(...),
    text: str = Form(default=""),
    db: Session = Depends(get_db),
):
    inputs = text.split("*") if text else []
    level = len(inputs)
    response = ""

    if level == 0:
        response = "CON AfyaRoute Emergency System\n"
        response += "Select Location:\n1. Bura\n2. Fafi\n3. Masalani\n4. Garissa"
    elif level == 1:
        response = "CON Select Primary Symptom (WHO ETAT):\n"
        response += "1. Bleeding / Coma / Convulsions (Emergency)\n"
        response += "2. Labor / Poison / Severe Pain (Priority)\n"
        response += "3. Mild Fever / Diarrhea (Non-Urgent)"
    elif level == 2:
        response = "CON Select Mobility (WHO ICF):\n"
        response += "1. Cannot Walk / Paralyzed\n"
        response += "2. Weak / Elderly / Pregnant\n"
        response += "3. Fully Mobile"
    elif level == 3:
        location_map = {"1": "Bura", "2": "Fafi", "3": "Masalani", "4": "Garissa"}
        urgency_map = {"1": 5, "2": 4, "3": 3}
        immobility_map = {"1": 5, "2": 4, "3": 2}

        keyword = location_map.get(inputs[0], "Garissa")
        urgency_score = urgency_map.get(inputs[1], 3)
        immobility_score = immobility_map.get(inputs[2], 2)
        alignment = _clinical_alignment(urgency_score, immobility_score)

        chv = db.query(CHVWorker).filter(CHVWorker.phone_number == phoneNumber).first()
        coords = geocode_location_ors(keyword)
        final_lat = coords["lat"] + random.uniform(-0.005, 0.005)
        final_lng = coords["lng"] + random.uniform(-0.005, 0.005)

        new_alert = PatientAlert(
            phone_number=phoneNumber,
            raw_sms=f"USSD Entry: {keyword} | Urgency: {urgency_score} | Immobility: {immobility_score}",
            latitude=round(final_lat, 5),
            longitude=round(final_lng, 5),
            urgency_score=urgency_score,
            immobility_score=immobility_score,
            chv_worker_id=chv.id if chv else None,
            location=make_point(round(final_lng, 5), round(final_lat, 5)),
            who_category=alignment["urgency_category"],
            who_dhi_code=alignment["who_dhi_code"],
            clinical_rationale=alignment["guideline"],
            dispatch_status="pending",
            timestamp=datetime.now(timezone.utc),
        )
        db.add(new_alert)
        db.commit()
        await broadcast_updates(db)
        response = f"END Emergency logged for {keyword}. Mobile clinic is en route."
    else:
        response = "END Invalid entry. Please hang up and try again."

    return PlainTextResponse(response)


@app.post("/api/v1/dispatch/optimize")
async def optimize_fleet_routes(
    weights: DispatchWeights,
    db: Session = Depends(get_db),
    user: UserAccount = Depends(require_roles("admin", "dispatcher")),
):
    settings_row = db.query(SystemSetting).first()
    if settings_row:
        settings_row.w1 = weights.w1
        settings_row.w2 = weights.w2
        settings_row.w3 = weights.w3
        db.commit()

    clinics_db = db.query(
        MobileClinic.id,
        MobileClinic.name,
        func.ST_Y(MobileClinic.location).label("lat"),
        func.ST_X(MobileClinic.location).label("lng"),
    ).filter(MobileClinic.is_available == True).all()

    if not clinics_db:
        return {"status": "warning", "message": "No rovers currently available.", "assignments": []}

    clinics = [{"id": c.id, "name": c.name, "lat": c.lat, "lng": c.lng} for c in clinics_db]

    alerts_db = db.query(
        PatientAlert.id,
        PatientAlert.urgency_score,
        PatientAlert.immobility_score,
        func.ST_Y(PatientAlert.location).label("lat"),
        func.ST_X(PatientAlert.location).label("lng"),
    ).all()
    if not alerts_db:
        return {"status": "success", "message": "No pending emergencies.", "assignments": []}

    alerts = [
        {
            "id": a.id,
            "urgency": a.urgency_score,
            "immobility": a.immobility_score,
            "lat": a.lat,
            "lng": a.lng,
        }
        for a in alerts_db
        if a.lat is not None and a.lng is not None
    ]

    dispatcher = AfyaRouteDispatcher(
        clinics=clinics,
        alerts=alerts,
        w1=weights.w1,
        w2=weights.w2,
        w3=weights.w3,
    )
    optimized_assignments = dispatcher.solve()

    db.query(DispatchRoute).delete()
    assigned_ids: set[int] = set()
    for route in optimized_assignments:
        coordinates = route.get("coordinates", [])
        if len(coordinates) < 2:
            continue
        served = route.get("served_alert_ids", [])
        assigned_ids.update(served)
        db.add(
            DispatchRoute(
                clinic_id=route["clinic_id"],
                alert_id=route.get("primary_alert_id"),
                served_alert_ids=json.dumps(served),
                route_geometry=WKTElement(
                    "LINESTRING(" + ", ".join(f"{lng} {lat}" for lng, lat in coordinates) + ")",
                    srid=4326,
                ),
            )
        )

    db.query(PatientAlert).update({PatientAlert.dispatch_status: "pending"})
    if assigned_ids:
        db.query(PatientAlert).filter(PatientAlert.id.in_(assigned_ids)).update(
            {PatientAlert.dispatch_status: "in-transit"},
            synchronize_session=False,
        )
    db.commit()
    await broadcast_updates(db)

    return {
        "status": "success",
        "assignments": optimized_assignments,
        "routes_saved": len(optimized_assignments),
        "routes": fetch_saved_routes(db),
    }


@app.get("/api/v1/dispatch/nearest/{alert_id}")
async def get_nearest_clinic(alert_id: int, user: UserAccount = Depends(get_current_user)):
    db = SessionLocal()
    try:
        alert = db.query(PatientAlert).filter(PatientAlert.id == alert_id).first()
        if not alert:
            raise HTTPException(status_code=404, detail="Alert not found")

        closest_clinic = (
            db.query(MobileClinic)
            .filter(MobileClinic.is_available == True)
            .order_by(func.ST_Distance(MobileClinic.location, alert.location))
            .first()
        )
        if not closest_clinic:
            return {"message": "No available clinics in the region.", "alert_id": alert.id}

        distance_query = db.query(func.ST_DistanceSphere(alert.location, closest_clinic.location)).scalar()
        return {
            "alert_id": alert.id,
            "patient_urgency": alert.urgency_score,
            "dispatched_clinic": closest_clinic.name,
            "distance_meters": round(distance_query, 2),
        }
    finally:
        db.close()


@app.websocket("/ws/route-updates")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    connected_clients.append(websocket)
    print("🟢 React Dashboard connected via WebSockets!")
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        if websocket in connected_clients:
            connected_clients.remove(websocket)
        print("🔴 Dashboard disconnected.")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)
