# seed_chvs.py
from app.core.database import SessionLocal, engine
from app.models.patient import CHVWorker, Base

def seed_chv_data():
    db = SessionLocal()
    
    # 1. Check if the database is already seeded to prevent duplicates
    if db.query(CHVWorker).count() > 0:
        print("✅ Database is already seeded with CHV profiles.")
        db.close()
        return

    # 2. Create our mock field workers
    # Notice how we are using the exact phone numbers from your curl tests
    mock_chvs = [
        CHVWorker(
            chv_id="CHV-127",
            phone_number="+254712345678",
            name="Amina Hassan",
            assigned_region="Bura"
        ),
        CHVWorker(
            chv_id="CHV-084",
            phone_number="+254722000111",
            name="David Kipkorir",
            assigned_region="Fafi"
        ),
        CHVWorker(
            chv_id="CHV-092",
            phone_number="+254733444555",
            name="Fatuma Ali",
            assigned_region="Garissa"
        )
    ]

    # 3. Inject them into PostgreSQL/SQLite
    try:
        db.add_all(mock_chvs)
        db.commit()
        print(f"🚀 Successfully registered {len(mock_chvs)} CHVs into the system!")
    except Exception as e:
        print(f"❌ Error seeding database: {e}")
        db.rollback()
    finally:
        db.close()

if __name__ == "__main__":
    # Ensure tables exist before trying to seed
    Base.metadata.create_all(bind=engine)
    seed_chv_data()