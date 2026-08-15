# clear_db.py
from app.core.database import SessionLocal
from app.models.patient import PatientAlert

db = SessionLocal()
try:
    deleted_count = db.query(PatientAlert).delete()
    db.commit()
    print(f"✅ Successfully cleared {deleted_count} records from the database.")
except Exception as e:
    db.rollback()
    print(f"❌ Error clearing database: {e}")
finally:
    db.close()