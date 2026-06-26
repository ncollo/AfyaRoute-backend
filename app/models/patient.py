from sqlalchemy import Column, Integer, String, Float, DateTime
from datetime import datetime
from app.core.database import Base

class PatientAlert(Base):
    __tablename__ = "patient_alerts"

    id = Column(Integer, primary_key=True, index=True)
    phone_number = Column(String, index=True, nullable=True)
    raw_sms = Column(String, nullable=False)
    
    latitude = Column(Float, nullable=False)  
    longitude = Column(Float, nullable=False) 
    
    urgency_score = Column(Integer, default=0)
    immobility_score = Column(Integer, default=0)
    timestamp = Column(DateTime, default=datetime.utcnow)