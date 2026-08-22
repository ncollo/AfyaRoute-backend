import os
import random
from datetime import datetime, timezone
import requests
import urllib3
import africastalking
from celery import Celery
from dotenv import load_dotenv
from sqlalchemy import func
from geoalchemy2 import WKTElement

from app.core.database import SessionLocal
from app.models.patient import PatientAlert, CHVWorker, MobileClinic

# 1. Load environment variables and initialize APIs
load_dotenv()

# Initialize Africa's Talking SDK for the auto-reply
AT_USERNAME = os.getenv("AT_USERNAME", "sandbox")
AT_API_KEY = os.getenv("AT_API_KEY", "") 

if AT_API_KEY:
    africastalking.initialize(AT_USERNAME, AT_API_KEY)
    sms = africastalking.SMS
else:
    sms = None
    print("WARNING: AT_API_KEY missing. SMS dispatch will be simulated.")

# 2. Initialize the Celery Worker
celery_app = Celery(
    "afyaroute_tasks",
    broker="redis://localhost:6379/0",
    backend="redis://localhost:6379/0"
)

# 3. The Background Task
@celery_app.task(name="process_incoming_sms")
def process_incoming_sms(phone_number: str, raw_text: str):
    print(f"WORKER PROCESSING SMS FROM {phone_number}: {raw_text}")
    
    # Deferred imports to completely bypass the circular dependency loop
    from app.main import geocode_location_ors
    from app.services.nlp import parse_sms_to_triage_json
    
    db = SessionLocal()
    try:
        chv = db.query(CHVWorker).filter(CHVWorker.phone_number == phone_number).first()
        chv_id_fk = chv.id if chv else None
        
        # Execute WHO ETAT Logic / Gemini
        triage_data = parse_sms_to_triage_json(raw_text)
        urgency = triage_data.get("urgency_score", 3)
        immobility = triage_data.get("immobility_score", 2)
        location_keyword = triage_data.get("location_keyword", "Garissa")
        alignment = triage_data.get("clinical_alignment") or {}
        
        # Generate map coordinates dynamically using OpenRouteService
        coords = geocode_location_ors(location_keyword)
        final_lat = coords["lat"] + random.uniform(-0.005, 0.005)
        final_lng = coords["lng"] + random.uniform(-0.005, 0.005)
        
        # PostGIS expects POINT(longitude latitude) - note the order!
        spatial_point = WKTElement(f"POINT({final_lng} {final_lat})", srid=4326)

        new_alert = PatientAlert(
            phone_number=phone_number,
            raw_sms=raw_text,
            latitude=round(final_lat, 5), 
            longitude=round(final_lng, 5),
            urgency_score=urgency,
            immobility_score=immobility,
            chv_worker_id=chv_id_fk,
            location=spatial_point,
            who_category=triage_data.get("who_category") or alignment.get("urgency_category"),
            who_dhi_code=triage_data.get("who_dhi_code") or alignment.get("who_dhi_code"),
            clinical_rationale=triage_data.get("clinical_rationale"),
            dispatch_status="pending",
            timestamp=datetime.now(timezone.utc),
        )  
        
        db.add(new_alert)
        db.commit()
        db.refresh(new_alert)
        
        print(f"WORKER SUCCESS: Saved alert for {location_keyword} with Urgency {urgency}")

        # --- SPATIAL DISPATCH START ---
        # Find the closest available clinic to the newly saved alert
        closest_clinic = (
            db.query(MobileClinic)
            .filter(MobileClinic.is_available == True)
            .order_by(func.ST_Distance(MobileClinic.location, new_alert.location))
            .first()
        )

        if closest_clinic:
            # Calculate distance in meters for the SMS
            dist_meters = db.query(func.ST_DistanceSphere(new_alert.location, closest_clinic.location)).scalar()
            dist_km = round(dist_meters / 1000, 1)
            
            response_msg = f"AfyaRoute: Dharura imepokelewa. Urgency {urgency}. {closest_clinic.name} is en route. Distance: {dist_km}km."
        else:
            response_msg = f"AfyaRoute: Dharura imepokelewa. Urgency {urgency}. No vehicles currently available. Please standby."

        # --- SEND THE SMS BACK USING PURE REQUESTS (BYPASSING SDK SSL ISSUES) ---
        try:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
            
            url = "https://api.sandbox.africastalking.com/version1/messaging"
            headers = {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "apiKey": AT_API_KEY
            }
            payload = {
                "username": AT_USERNAME,
                "to": phone_number,
                "message": response_msg
            }
            
            res = requests.post(url, headers=headers, data=payload, verify=False)
            
            if res.status_code in [200, 201]:
                print(f"WORKER SUCCESS: Dispatch SMS sent to {phone_number} -> {response_msg}")
            else:
                print(f"WORKER ERROR: AT API rejected message: {res.text}")

        except Exception as e:
            print(f"WORKER ERROR: Direct API call failed: {e}")

        return True

    except Exception as e:
        print(f"WORKER ERROR: {str(e)}")
        db.rollback()
        return False
    finally:
        db.close()