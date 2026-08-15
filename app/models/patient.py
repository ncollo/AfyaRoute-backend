from geoalchemy2 import Geometry
from sqlalchemy import Column, Integer, String, Float, ForeignKey, DateTime, Boolean
from sqlalchemy.orm import relationship
from datetime import datetime, timezone
from app.core.database import Base

class CHVWorker(Base):
    __tablename__ = "chv_workers"

    id = Column(Integer, primary_key=True, index=True)
    chv_id = Column(String, unique=True, index=True) # e.g., "CHV-127"
    phone_number = Column(String, unique=True, index=True) # The Africa's Talking sender ID
    name = Column(String)
    assigned_region = Column(String)

    # One-to-Many Relationship: One CHV can submit multiple alerts
    alerts = relationship("PatientAlert", back_populates="chv")

class PatientAlert(Base):
    __tablename__ = "patient_alerts"

    id = Column(Integer, primary_key=True, index=True)
    # The raw phone number as a fallback if an unregistered number texts the system
    phone_number = Column(String, index=True) 
    raw_sms = Column(String)
    latitude = Column(Float)
    longitude = Column(Float)
    urgency_score = Column(Integer)
    immobility_score = Column(Integer)
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    # Foreign Key linking this specific alert to a registered CHV Worker
    chv_worker_id = Column(Integer, ForeignKey("chv_workers.id"), nullable=True)
    
    # Relationship back to the parent CHV
    chv = relationship("CHVWorker", back_populates="alerts")
    
    # SRID 4326 is the EPSG code for standard WGS 84 GPS coordinates
    location = Column(Geometry(geometry_type='POINT', srid=4326))
    
class MobileClinic(Base):
    
    __tablename__ = "mobile_clinics"
    
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String)
    is_available = Column(Boolean, default=True)
    # The exact same spatial column type we used for the patient
    location = Column(Geometry(geometry_type='POINT', srid=4326))


class IncomingSmsLock(Base):
    __tablename__ = "incoming_sms_locks"

    id = Column(Integer, primary_key=True, index=True)
    message_hash = Column(String, unique=True, index=True, nullable=False)
    from_number = Column(String, index=True, nullable=False)
    raw_text = Column(String, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class DispatchRoute(Base):
    __tablename__ = "dispatch_routes"

    id = Column(Integer, primary_key=True, index=True)
    clinic_id = Column(Integer, ForeignKey("mobile_clinics.id"), nullable=False)
    alert_id = Column(Integer, ForeignKey("patient_alerts.id"), nullable=True)
    served_alert_ids = Column(String, default="[]")
    route_geometry = Column(Geometry(geometry_type='LINESTRING', srid=4326), nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))