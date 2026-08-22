import os
from dotenv import load_dotenv

load_dotenv()

class Settings:
    PROJECT_NAME: str = "AfyaRoute AI"
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL", 
        "postgresql://postgres:password@localhost:5432/afyaroute"
    )
    ORS_API_KEY: str = os.getenv("ORS_API_KEY", "")
    NLP_PROVIDER: str = os.getenv("NLP_PROVIDER", "auto")
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    OPENAI_MODEL: str = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")
    NLP_ALLOW_RULE_BASED_FALLBACK: bool = os.getenv("NLP_ALLOW_RULE_BASED_FALLBACK", "false").lower() in {"1", "true", "yes"}
    JWT_SECRET: str = os.getenv("JWT_SECRET", "afyaroute-dev-secret-change-me")
    JWT_ALGORITHM: str = "HS256"
    JWT_EXPIRE_MINUTES: int = int(os.getenv("JWT_EXPIRE_MINUTES", "720"))
    VRP_TIME_LIMIT_SECONDS: float = float(os.getenv("VRP_TIME_LIMIT_SECONDS", "5"))

settings = Settings()