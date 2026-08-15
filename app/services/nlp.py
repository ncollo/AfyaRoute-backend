import json
import re
from typing import Any

import requests

from app.core.config import settings


WHO_ETAT_REFERENCE = {
    5: {
        "category": "RED",
        "guideline": "WHO ETAT emergency tier",
        "clinical_signals": ["airway compromise", "breathing difficulty", "severe bleeding", "coma", "convulsions"],
    },
    4: {
        "category": "YELLOW",
        "guideline": "WHO ETAT priority tier",
        "clinical_signals": ["severe pain", "labor", "poisoning", "very high fever", "obstetric emergency"],
    },
    3: {
        "category": "GREEN",
        "guideline": "WHO ETAT non-urgent tier",
        "clinical_signals": ["mild fever", "diarrhea", "minor injury"],
    },
    2: {
        "category": "GREEN",
        "guideline": "Logistics or monitoring tier",
        "clinical_signals": ["stable but needs transport", "mobility limitation"],
    },
    1: {
        "category": "GREEN",
        "guideline": "Routine monitoring tier",
        "clinical_signals": ["self-limited complaint"],
    },
}


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw_text, re.DOTALL)
        if not match:
            raise ValueError("LLM response did not contain JSON")
        return json.loads(match.group(0))


def _normalize_score(value: Any, default: int) -> int:
    try:
        score = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(5, score))


def _clinical_alignment(urgency_score: int, immobility_score: int) -> dict[str, Any]:
    reference = WHO_ETAT_REFERENCE.get(urgency_score, WHO_ETAT_REFERENCE[2])
    return {
        "framework": "WHO ETAT",
        "urgency_category": reference["category"],
        "guideline": reference["guideline"],
        "clinical_signals": reference["clinical_signals"],
        "immobility_score": immobility_score,
    }


def _build_system_prompt() -> str:
    return (
        "You are an emergency triage NLP engine for off-grid mobile clinics. "
        "Extract urgency_score, immobility_score, location_keyword, and symptoms from the SMS. "
        "Scores must be integers 1 to 5. urgency_score should follow WHO ETAT-style triage cues. "
        "Return strictly JSON with keys: urgency_score, immobility_score, location_keyword, symptoms, clinical_rationale."
    )


def _fallback_parse(raw_sms: str) -> dict[str, Any]:
    text = raw_sms.lower()
    urgency = 2
    immobility = 2
    location = "Unknown Node"

    if any(word in text for word in ["accident", "unresponsive", "bleeding", "damu", "kuzimia", "severe", "coma", "convulsions"]):
        urgency = 5
    elif any(word in text for word in ["pain", "labor", "chest", "uchungu", "poison", "burns"]):
        urgency = 4
    elif any(word in text for word in ["fever", "diarrhea", "homa"]):
        urgency = 3

    if any(word in text for word in ["unconscious", "cannot walk", "hawezi kutembea", "paralyzed"]):
        immobility = 5
    elif any(word in text for word in ["elderly", "weak", "mjamzito"]):
        immobility = 4

    locations = ["bura", "fafi", "masalani", "garissa", "dadaab", "modogashe"]
    for loc in locations:
        if loc in text:
            location = loc.title()
            break

    return {
        "symptoms": raw_sms[:50] + "...",
        "location_keyword": location,
        "urgency_score": urgency,
        "immobility_score": immobility,
        "clinical_rationale": "Rule-based fallback used because no LLM provider was configured.",
    }


def _call_openai(raw_sms: str) -> dict[str, Any]:
    api_key = settings.OPENAI_API_KEY.strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is required for OpenAI triage parsing")

    model = settings.OPENAI_MODEL
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _build_system_prompt()},
            {"role": "user", "content": raw_sms},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.1,
    }
    response = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=20,
    )
    response.raise_for_status()
    content = response.json()["choices"][0]["message"]["content"]
    return _extract_json_object(content)


def _call_gemini(raw_sms: str) -> dict[str, Any]:
    api_key = settings.GEMINI_API_KEY.strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is required for Gemini triage parsing")

    model = settings.GEMINI_MODEL
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [
            {"role": "user", "parts": [{"text": f"{_build_system_prompt()}\n\nSMS: {raw_sms}"}]}
        ],
        "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
    }
    response = requests.post(endpoint, json=payload, timeout=20)
    response.raise_for_status()
    data = response.json()
    text = data["candidates"][0]["content"]["parts"][0]["text"]
    return _extract_json_object(text)


def parse_sms_to_triage_json(raw_sms: str) -> dict:
    provider = settings.NLP_PROVIDER.strip().lower()
    allow_fallback = settings.NLP_ALLOW_RULE_BASED_FALLBACK

    if provider in {"auto", "openai"} and settings.OPENAI_API_KEY:
        parsed = _call_openai(raw_sms)
    elif provider in {"auto", "gemini"} and settings.GEMINI_API_KEY:
        parsed = _call_gemini(raw_sms)
    elif allow_fallback:
        parsed = _fallback_parse(raw_sms)
    else:
        raise RuntimeError("No LLM provider configured. Set NLP_PROVIDER with OPENAI_API_KEY or GEMINI_API_KEY.")

    urgency = _normalize_score(parsed.get("urgency_score"), 2)
    immobility = _normalize_score(parsed.get("immobility_score"), 2)
    location = str(parsed.get("location_keyword") or "Unknown Node")
    symptoms = str(parsed.get("symptoms") or raw_sms[:50] + "...")

    return {
        "symptoms": symptoms,
        "location_keyword": location,
        "urgency_score": urgency,
        "immobility_score": immobility,
        "clinical_rationale": str(parsed.get("clinical_rationale") or parsed.get("rationale") or "LLM-based triage classification."),
        "clinical_alignment": _clinical_alignment(urgency, immobility),
    }