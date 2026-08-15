from sqlalchemy import func
from app.models.patient import PatientAlert, MobileClinic, CHVWorker, IncomingSmsLock, DispatchRoute
from app.core.database import SessionLocal, engine, Base, get_db
from fastapi import FastAPI, Depends, Form, WebSocket, WebSocketDisconnect, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from typing import List, Optional
import hashlib
import redis
import math
import json
import random
import os
import requests
from geoalchemy2 import WKTElement
from sqlalchemy import text
from datetime import datetime, timezone

from app.worker import process_incoming_sms
from app.services.vrp_solver import AfyaRouteDispatcher
from app.services.nlp import parse_sms_to_triage_json

from sqlalchemy import Column, Float, Integer

class SystemSetting(Base):
    __tablename__ = "system_settings"
    __table_args__ = {"extend_existing": True}
    id = Column(Integer, primary_key=True, index=True)
    w1 = Column(Float, default=0.6) # Default Urgency weight
    w2 = Column(Float, default=0.3) # Default Immobility weight
    w3 = Column(Float, default=0.1) # Default Distance penalty


app = FastAPI(title="AfyaRoute AI API", version="1.0.0")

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

    db = SessionLocal()
    try:
        settings = db.query(SystemSetting).first()
        if not settings:
            default_settings = SystemSetting(id=1, w1=0.6, w2=0.3, w3=0.1)
            db.add(default_settings)
            db.commit()
            print("⚙️ System weights initialized to default values (0.6, 0.3, 0.1)")
    finally:
        db.close()

redis_client = redis.Redis(host='localhost', port=6379, db=0, decode_responses=True)

# Cross-Origin Resource Sharing (CORS) Configuration
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], 
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


connected_clients: List[WebSocket] = []

# --- PYDANTIC SCHEMAS ---

class PatientPayload(BaseModel):
    phone_number: str
    latitude: float
    longitude: float
    urgency_score: int
    immobility_score: int
    raw_sms: str
    created_at: Optional[str] = None

class DispatchWeights(BaseModel):
    w1: float = 1.0  # Weight for Urgency Score
    w2: float = 1.0  # Weight for Immobility Score
    w3: float = 0.1  # Weight for Distance Penalty


class RouteGeometryPayload(BaseModel):
    id: int
    clinic_id: int
    alert_id: Optional[int] = None
    served_alert_ids: list[int] = Field(default_factory=list)
    coordinates: list[list[float]]
    created_at: str

# --- NLP & LOGIC HELPERS ---

def geocode_location_ors(location_name: str) -> dict:
    """
    Uses OpenRouteService to dynamically find the coordinates of a town or village.
    """
    # Fallback coordinates (Garissa Hub) just in case the API fails or times out
    fallback = {"lat": -0.4533, "lng": 39.6469}
    
    api_key = os.getenv("ORS_API_KEY", "")
    if not api_key:
        print("WARNING: ORS_API_KEY missing. Using fallback coordinates.")
        return fallback
        
    # Append "Kenya" to keep the search tightly scoped to our operational region
    url = f"https://api.openrouteservice.org/geocode/search?api_key={api_key}&text={location_name}, Kenya"
    
    try:
        # 3-second timeout ensures the webhook doesn't hang if the network drops
        res = requests.get(url, timeout=3.0)
        if res.status_code == 200:
            data = res.json()
            if data.get("features"):
                # ORS returns coordinates as [longitude, latitude]
                coords = data["features"][0]["geometry"]["coordinates"]
                return {"lat": coords[1], "lng": coords[0]}
    except Exception as e:
        print(f"Geocoding API failed: {e}")
        
    return fallback

def calculate_haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculates true great-circle distance between two points in Kilometers."""
    R = 6371.0  
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)
    
    a = (math.sin(delta_phi / 2) ** 2 + 
         math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2) ** 2)
         
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c

def fetch_and_sort_queue(db: Session):
    """Fetches alerts, reads live weights, and calculates priority based on live rover tracking."""
    # Grab dynamic weights from database
    settings = db.query(SystemSetting).first()
    w1 = settings.w1 if settings else 0.6
    w2 = settings.w2 if settings else 0.3
    w3 = settings.w3 if settings else 0.1

    patients = db.query(PatientAlert).all()
    
    # Query all available mobile clinics to track their live locations
    # Use PostGIS to extract the latitude (Y) and longitude (X) directly from the geometry column
    available_clinics = db.query(
        func.ST_Y(MobileClinic.location).label("lat"),
        func.ST_X(MobileClinic.location).label("lng")
    ).filter(MobileClinic.is_available == True).all()
    
    active_patients = []

    for p in patients:
        if available_clinics:
            # Note we are now using c.lat and c.lng mapped from PostGIS
            dist_km = min(calculate_haversine_distance(c.lat, c.lng, p.latitude, p.longitude) for c in available_clinics)
        else:
            # Massive penalty fallback if zero rovers are online
            dist_km = 999.0 
            
        normalized_dist = min(dist_km / 150.0, 1.0)
        
        # Dynamic priority rank compilation formula
        priority_score = (w1 * p.urgency_score) + \
                         (w2 * p.immobility_score) - \
                         (w3 * normalized_dist)
        
        active_patients.append({
            "id": f"REQ-{p.id}",
            "name": f"Alert: {p.phone_number}" if p.phone_number else "CHV Field Alert",
            "sms": p.raw_sms,
            "urgency": p.urgency_score,
            "immobility": p.immobility_score,
            "lat": p.latitude,
            "lng": p.longitude,
            "distance": round(dist_km, 1),
            "priority_score": priority_score,
            "eta": math.ceil(dist_km / 0.8) if dist_km != 999.0 else "N/A"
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
    ).order_by(DispatchRoute.created_at.desc()).all()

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
            "alert_id": route.alert_id,
            "served_alert_ids": served_alert_ids,
            "coordinates": coordinates,
            "created_at": route.created_at.isoformat() if route.created_at else datetime.now(timezone.utc).isoformat(),
        })

    return serialized_routes

async def broadcast_updates(db: Session):
    """Pushes sorted updates downstream to connected React WebSockets channels."""
    queue = fetch_and_sort_queue(db)
    payload = json.dumps({"type": "ROUTE_UPDATE", "data": queue})
    
    disconnected = []
    for client in connected_clients:
        try:
            await client.send_text(payload)
        except Exception:
            disconnected.append(client)
            
    for client in disconnected:
        if client in connected_clients:
            connected_clients.remove(client)

# --- ENDPOINTS ---

@app.get("/api/v1/patients/queue")
async def get_queue(db: Session = Depends(get_db)):
    """Returns the currently optimized triage sequence from the database."""
    return fetch_and_sort_queue(db)


@app.get("/api/v1/dispatch/routes")
async def get_dispatch_routes(db: Session = Depends(get_db)):
    """Returns the persisted optimized clinic-to-patient routes."""
    return {"routes": fetch_saved_routes(db)}

@app.post("/api/patients", status_code=201)
async def create_patient_json(payload: PatientPayload, db: Session = Depends(get_db)):
    """Handles incoming JSON data payloads from automated testing scripts and system interfaces."""
    new_alert = PatientAlert(
        phone_number=payload.phone_number,
        raw_sms=payload.raw_sms,
        latitude=payload.latitude,
        longitude=payload.longitude,
        urgency_score=payload.urgency_score,
        immobility_score=payload.immobility_score,
        location=WKTElement(f"POINT({payload.longitude} {payload.latitude})", srid=4326)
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
    db: Session = Depends(get_db)
):
    """
    Receives incoming SMS, checks for duplicate messages using a content hash, 
    and handles ingestion asynchronously.
    """
    # Create a unique digital fingerprint of the sender and their exact message
    content_string = f"{from_number}:{text}".strip().lower()
    message_hash = hashlib.sha256(content_string.encode()).hexdigest()
    
    cache_key = f"sms_idempotency:{message_hash}"
    
    # Try to set the key in Redis (expires in 10 minutes / 600 seconds)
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

    # Brand new message -> Push to Celery
    process_incoming_sms.delay(from_number, text)
    
    return PlainTextResponse("END Processing alert in the background.")

@app.post("/api/v1/webhook/ussd")
async def receive_ussd(
    sessionId: str = Form(...),
    serviceCode: str = Form(...),
    phoneNumber: str = Form(...),
    text: str = Form(default=""),  # Defaults to empty string on first dial
    db: Session = Depends(get_db)
):
    """
    Handles synchronous USSD menu navigation.
    Reads the concatenated input string (e.g., '1*2*1') to determine menu depth.
    """
    inputs = text.split("*") if text else []
    level = len(inputs)
    
    response = ""

    if level == 0:
        response = "CON AfyaRoute Emergency System\n"
        response += "Select Location:\n"
        response += "1. Bura\n"
        response += "2. Fafi\n"
        response += "3. Masalani\n"
        response += "4. Garissa"
        
    elif level == 1:
        response = "CON Select Primary Symptom:\n"
        response += "1. Bleeding / Coma / Convulsions (Emergency)\n"
        response += "2. Labor / Poison / Severe Pain (Priority)\n"
        response += "3. Mild Fever / Diarrhea (Non-Urgent)"
        
    elif level == 2:
        response = "CON Select Mobility Level:\n"
        response += "1. Cannot Walk / Paralyzed\n"
        response += "2. Weak / Elderly / Pregnant\n"
        response += "3. Fully Mobile"
        
    elif level == 3:
        location_map = {"1": "Bura", "2": "Fafi", "3": "Masalani", "4": "Garissa"}
        urgency_map = {"1": 5, "2": 4, "3": 3}
        immobility_map = {"1": 5, "2": 4, "3": 2}

        loc_choice = inputs[0]
        urg_choice = inputs[1]
        imm_choice = inputs[2]

        keyword = location_map.get(loc_choice, "Garissa")
        urgency_score = urgency_map.get(urg_choice, 3)
        immobility_score = immobility_map.get(imm_choice, 2)
        
        chv = db.query(CHVWorker).filter(CHVWorker.phone_number == phoneNumber).first()
        chv_id_fk = chv.id if chv else None
        
        # Call the live ORS Geocoding API
        coords = geocode_location_ors(keyword)
        
        # We still add a tiny bit of random jitter so markers don't perfectly overlap 
        # on the map if two emergencies happen in the exact same town center.
        final_lat = coords["lat"] + random.uniform(-0.005, 0.005)
        final_lng = coords["lng"] + random.uniform(-0.005, 0.005)
        
        new_alert = PatientAlert(
            phone_number=phoneNumber,
            raw_sms=f"USSD Entry: {keyword} | Urgency: {urgency_score} | Immobility: {immobility_score}",
            latitude=round(final_lat, 5),
            longitude=round(final_lng, 5),
            urgency_score=urgency_score,
            immobility_score=immobility_score,
            chv_worker_id=chv_id_fk,
            location=WKTElement(f"POINT({round(final_lng, 5)} {round(final_lat, 5)})", srid=4326)
        )
        db.add(new_alert)
        db.commit()
        db.refresh(new_alert)
        
        await broadcast_updates(db)

        response = f"END Emergency logged for {keyword}. Mobile clinic is en route."
        
    else:
        response = "END Invalid entry. Please hang up and try again."

    return PlainTextResponse(response)

@app.post("/api/v1/dispatch/optimize")
async def optimize_fleet_routes(weights: DispatchWeights, db: Session = Depends(get_db)):
    """
    Saves updated weights to database and executes the Google OR-Tools CP-SAT solver 
    to find optimal vehicle allocations based on live dispatcher inputs.
    """
    # Save the new weights to the database
    settings = db.query(SystemSetting).first()
    if settings:
        settings.w1 = weights.w1
        settings.w2 = weights.w2
        settings.w3 = weights.w3
        db.commit()
        
    # Fetch all currently available clinic rovers
    clinics_db = db.query(
        MobileClinic.id,
        func.ST_Y(MobileClinic.location).label("lat"),
        func.ST_X(MobileClinic.location).label("lng")
    ).filter(MobileClinic.is_available == True).all()
    
    if not clinics_db:
        return {"status": "warning", "message": "No rovers currently available.", "assignments": []}
        
    # Build the dictionary using the cleanly extracted spatial coordinates
    clinics = [{"id": c.id, "lat": c.lat, "lng": c.lng} for c in clinics_db]

    # Fetch all unassigned/pending patient alerts
    alerts_db = db.query(PatientAlert).filter(PatientAlert.chv_worker_id != None).all() 
    if not alerts_db:
         return {"status": "success", "message": "No pending emergencies.", "assignments": []}
         
    alerts = [
        {
            "id": a.id, 
            "urgency": a.urgency_score, 
            "immobility": a.immobility_score, 
            "lat": a.latitude, 
            "lng": a.longitude
        } for a in alerts_db
    ]

    # Instantiate the VRP Solver with the dynamic data and weights
    dispatcher = AfyaRouteDispatcher(
        clinics=clinics, 
        alerts=alerts, 
        w1=weights.w1, 
        w2=weights.w2, 
        w3=weights.w3
    )
    
    optimized_assignments = dispatcher.solve()

    db.query(DispatchRoute).delete()
    for route in optimized_assignments:
        coordinates = route.get("coordinates", [])
        if len(coordinates) < 2:
            continue

        route_geometry = WKTElement(
            "LINESTRING(" + ", ".join(f"{lng} {lat}" for lng, lat in coordinates) + ")",
            srid=4326,
        )
        db.add(
            DispatchRoute(
                clinic_id=route["clinic_id"],
                alert_id=route.get("primary_alert_id"),
                served_alert_ids=json.dumps(route.get("served_alert_ids", [])),
                route_geometry=route_geometry,
            )
        )

    db.commit()
    await broadcast_updates(db)
    
    return {
        "status": "success", 
        "assignments": optimized_assignments,
        "routes_saved": len(optimized_assignments),
        "routes": fetch_saved_routes(db)
    }

@app.get("/api/v1/dispatch/nearest/{alert_id}")
async def get_nearest_clinic(alert_id: int):
    """
    Uses PostGIS spatial indexing to find the closest available mobile clinic to an emergency.
    """
    db = SessionLocal()
    try:
        # 1. Find the emergency alert
        alert = db.query(PatientAlert).filter(PatientAlert.id == alert_id).first()
        if not alert:
            raise HTTPException(status_code=404, detail="Alert not found")

        # 2. Order clinics by distance to the patient using PostGIS
        closest_clinic = (
            db.query(MobileClinic)
            .filter(MobileClinic.is_available == True)
            .order_by(func.ST_Distance(MobileClinic.location, alert.location))
            .first()
        )

        if not closest_clinic:
            return {"message": "No available clinics in the region.", "alert_id": alert.id}

        # 3. Calculate the exact distance in meters over the Earth's curvature
        distance_query = db.query(
            func.ST_DistanceSphere(alert.location, closest_clinic.location)
        ).scalar()

        return {
            "alert_id": alert.id,
            "patient_urgency": alert.urgency_score,
            "dispatched_clinic": closest_clinic.name,
            "distance_meters": round(distance_query, 2)
        }
        
    finally:
        db.close()

@app.websocket("/ws/route-updates")
async def websocket_endpoint(websocket: WebSocket):
    """Establishes persistent bidirectional telemetry streaming channels with dashboard instances."""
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