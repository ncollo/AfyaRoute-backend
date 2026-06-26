from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime

class TriageAlert(BaseModel):
    phone_number: str = Field(..., description="The originating CHW phone number")
    raw_sms: str = Field(..., description="The raw SMS text received")
    latitude: float = Field(..., description="GPS Latitude from the USSD/SMS gateway")
    longitude: float = Field(..., description="GPS Longitude from the USSD/SMS gateway")
    urgency_score: Optional[int] = Field(default=0, description="Calculated urgency (1-5)")
    immobility_score: Optional[int] = Field(default=0, description="Calculated immobility (1-5)")
    timestamp: datetime = Field(default_factory=datetime.utcnow)