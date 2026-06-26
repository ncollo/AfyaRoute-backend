from fastapi import APIRouter, HTTPException
from app.schemas.patient import TriageAlert

router = APIRouter()

@router.post("/ingest", response_model=dict, status_code=201)
async def ingest_sms_alert(alert: TriageAlert):
    print(f"📡 Real Alert Received from {alert.phone_number}: {alert.raw_sms}")
    
    return {
        "status": "success",
        "message": "Alert ingested and queued for routing.",
        "data": alert
    }