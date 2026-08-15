# migrate_db.py
from sqlalchemy import text
from app.core.database import SessionLocal, engine, Base

from app.models.patient import DispatchRoute, IncomingSmsLock, PatientAlert, MobileClinic, CHVWorker

def add_missing_column():
    db = SessionLocal()
    try:
        print("Checking and migrating database...")

        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis;"))

        Base.metadata.create_all(bind=engine)
        
        # Inject the missing column into the existing patient_alerts table
        db.execute(text("""
            ALTER TABLE patient_alerts 
            ADD COLUMN IF NOT EXISTS chv_worker_id INTEGER REFERENCES chv_workers(id);
        """))

        db.execute(text("""
            ALTER TABLE dispatch_routes
            ADD COLUMN IF NOT EXISTS served_alert_ids TEXT NOT NULL DEFAULT '[]';
        """))
        
        db.commit()
        print("✅ Migration successful! Column 'chv_worker_id' has been added to 'patient_alerts'.")
    except Exception as e:
        print(f"❌ Migration failed: {e}")
        db.rollback()
    finally:
        db.close()

if __name__ == "__main__":
    add_missing_column()