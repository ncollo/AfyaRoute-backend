import time
import random
import requests
from datetime import datetime, timezone, timedelta

# Configuration
API_ENDPOINT = "http://127.0.0.1:8000/api/patients" # Adjust if your FastAPI route is different
NUM_RECORDS = 10 # Start with 200 to watch the OSRM rate limits, then scale to 1000
DELAY_BETWEEN_REQUESTS = 0.1 # 10 requests per second

# Garissa ASAL Bounding Box for realistic data spread
LAT_MIN, LAT_MAX = -0.6, 0.8
LNG_MIN, LNG_MAX = 39.0, 40.2

SMS_TEMPLATES = [
    "Kuna mama mjamzito anavuja damu sana na hawezi kutembea. Tunahitaji usaidizi.",
    "Road accident on the Bura highway, multiple casualties.",
    "Severe dehydration case in the village, patient unresponsive.",
    "Complications during home delivery, requesting immediate medevac.",
    "Elderly patient with severe chest pains, immobile."
]

def generate_patient_payload(index: int = 0):
    mins_ago = (index * 7) + random.randint(2, 8)
    return {
        "phone_number": f"+2547{random.randint(10000000, 99999999)}",
        "latitude": round(random.uniform(LAT_MIN, LAT_MAX), 5),
        "longitude": round(random.uniform(LNG_MIN, LNG_MAX), 5),
        "urgency_score": random.randint(1, 5),
        "immobility_score": random.randint(1, 5),
        "raw_sms": random.choice(SMS_TEMPLATES),
        "created_at": (datetime.now(timezone.utc) - timedelta(minutes=mins_ago)).isoformat()
    }

def run_stress_test():
    print(f"🚀 Initiating AfyaRoute AI Stress Test: {NUM_RECORDS} records")
    print(f"📡 Target Endpoint: {API_ENDPOINT}\n")
    
    success_count = 0
    fail_count = 0

    for i in range(NUM_RECORDS):
        payload = generate_patient_payload(i)
        try:
            # We use a POST request so it triggers your FastAPI WebSocket broadcast naturally
            response = requests.post(API_ENDPOINT, json=payload)
            if response.status_code in [200, 201]:
                success_count += 1
                print(f"[{i+1}/{NUM_RECORDS}] ✅ Dispatched: {payload['latitude']}, {payload['longitude']} (Urgency: {payload['urgency_score']})")
            else:
                fail_count += 1
                print(f"[{i+1}/{NUM_RECORDS}] ❌ Failed: {response.status_code} - {response.text}")
        except Exception as e:
            fail_count += 1
            print(f"[{i+1}/{NUM_RECORDS}] ⚠️ Error connecting to backend: {e}")
            
        time.sleep(DELAY_BETWEEN_REQUESTS)

    print("\n🏁 Stress Test Complete")
    print(f"✅ Successful broadcasts: {success_count}")
    print(f"❌ Failed broadcasts: {fail_count}")

if __name__ == "__main__":
    run_stress_test()