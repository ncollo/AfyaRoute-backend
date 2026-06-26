from fastapi import FastAPI, Depends, Form, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from typing import List
import math
import json
import random

from app.core.database import engine, Base, get_db
from app.models.patient import PatientAlert

Base.metadata.create_all(bind=engine)

app = FastAPI(title="AfyaRoute AI API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"], 
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

CLINIC_HUB = {"lat": 50.0, "lng": 50.0}  
SYSTEM_WEIGHTS = {"w1": 0.6, "w2": 0.3, "w3": 0.1}
connected_clients: List[WebSocket] = []

def calculate_euclidean_distance(x1, y1, x2, y2):
    return math.sqrt(math.pow(x2 - x1, 2) + math.pow(y2 - y1, 2))

def fetch_and_sort_queue(db: Session):
    """Fetches real alerts from PostgreSQL, calculates priority, and sorts them."""
    patients = db.query(PatientAlert).all()
    active_patients = []

    for p in patients:
        dist = calculate_euclidean_distance(CLINIC_HUB["lat"], CLINIC_HUB["lng"], p.latitude, p.longitude)
        normalized_dist = dist / 100
        
        priority_score = (SYSTEM_WEIGHTS["w1"] * p.urgency_score) + \
                         (SYSTEM_WEIGHTS["w2"] * p.immobility_score) - \
                         (SYSTEM_WEIGHTS["w3"] * normalized_dist)
        
        active_patients.append({
            "id": p.id,
            "name": f"Alert: {p.phone_number}" if p.phone_number else "CHV Field Alert",
            "sms": p.raw_sms,
            "urgency": p.urgency_score,
            "immobility": p.immobility_score,
            "lat": p.latitude,
            "lng": p.longitude,
            "priority_score": priority_score
        })
    
    active_patients.sort(key=lambda x: x["priority_score"], reverse=True)
    return active_patients

async def broadcast_updates(db: Session):
    """Pushes the real database updates to React via WebSockets."""
    queue = fetch_and_sort_queue(db)
    payload = json.dumps({"type": "ROUTE_UPDATE", "data": queue})
    
    disconnected = []
    for client in connected_clients:
        try:
            await client.send_text(payload)
        except Exception:
            disconnected.append(client)
            
    for client in disconnected:
        connected_clients.remove(client)

@app.get("/api/v1/patients/queue")
async def get_queue(db: Session = Depends(get_db)):
    """Returns the currently optimized sequence from the database."""
    return fetch_and_sort_queue(db)

@app.post("/api/v1/webhook/sms")
async def receive_sms(
    phoneNumber: str = Form(...),
    text: str = Form(...),
    db: Session = Depends(get_db)
):
    """Receives incoming SMS, saves to PostgreSQL, and alerts the UI."""
    print(f"Incoming SMS from {phoneNumber}: {text}")
    
    urgency = 5 if any(word in text.lower() for word in ["damu", "dharura", "sumu"]) else 3
    immobility = 5 if any(word in text.lower() for word in ["hawezi", "lala", "vunjika"]) else 2
    
    new_alert = PatientAlert(
        phone_number=phoneNumber,
        raw_sms=text,
        latitude=random.uniform(10, 90), # Simulated GPS mapping for now
        longitude=random.uniform(10, 90),
        urgency_score=urgency,
        immobility_score=immobility
    )
    
    db.add(new_alert)
    db.commit()
    db.refresh(new_alert)
    
    await broadcast_updates(db)
    return {"status": "success", "message": "Alert saved to DB and route recalculated"}

@app.websocket("/ws/route-updates")
async def websocket_endpoint(websocket: WebSocket):
    await websocket.accept()
    connected_clients.append(websocket)
    print("🟢 React Dashboard connected via WebSockets!")
    try:
        while True:
            await websocket.receive_text() 
    except WebSocketDisconnect:
        connected_clients.remove(websocket)
        print("🔴 Dashboard disconnected.")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=True)