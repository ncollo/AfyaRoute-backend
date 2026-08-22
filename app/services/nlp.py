import json
import re
from typing import Any

import requests

from app.core.config import settings

# WHO Emergency Triage Assessment and Treatment (ETAT) colour triage,
# mapped to AfyaRoute 1-5 scores for ASAL community-level SMS intake.
# Immobility is aligned to WHO ICF mobility limitation (d450 / d465).
# Digital pathway codes follow WHO Classification of Digital Health Interventions v1.0.
WHO_ETAT_REFERENCE = {
    5: {
        "category": "RED",
        "etat_tier": "Emergency",
        "guideline": "WHO ETAT: immediate airway, breathing, circulation, coma, convulsions, or severe dehydration/bleeding.",
        "clinical_signals": ["airway compromise", "severe respiratory distress", "uncontrolled bleeding", "coma", "convulsions", "shock"],
        "dhi_code": "2.4.1",
        "dhi_label": "Dispatch emergency care",
    },
    4: {
        "category": "YELLOW",
        "etat_tier": "Priority",
        "guideline": "WHO ETAT: priority signs including severe pain, obstetric emergency, poisoning, very high fever, or urgent referral.",
        "clinical_signals": ["severe pain", "labour complications", "poisoning", "very high fever", "obstetric haemorrhage"],
        "dhi_code": "2.4.1",
        "dhi_label": "Dispatch emergency care",
    },
    3: {
        "category": "GREEN",
        "etat_tier": "Queue / non-urgent",
        "guideline": "WHO ETAT: can wait in queue; still eligible for mobile clinic outreach in ASAL settings.",
        "clinical_signals": ["mild fever", "diarrhoea without danger signs", "minor injury"],
        "dhi_code": "2.2.2",
        "dhi_label": "Notify of health events / community reporting",
    },
    2: {
        "category": "GREEN",
        "etat_tier": "Monitoring",
        "guideline": "Stable patient needing transport or follow-up rather than emergency resuscitation.",
        "clinical_signals": ["stable but needs transport", "mobility limitation"],
        "dhi_code": "3.4",
        "dhi_label": "Telemedicine / remote case coordination",
    },
    1: {
        "category": "GREEN",
        "etat_tier": "Routine",
        "guideline": "Self-limited complaint suitable for routine CHV follow-up.",
        "clinical_signals": ["self-limited complaint"],
        "dhi_code": "2.2.1",
        "dhi_label": "Client health records / routine reporting",
    },
}

WHO_ICF_MOBILITY = {
    5: "ICF d450 complete walking limitation — cannot walk / unconscious / paralyzed",
    4: "ICF d450 severe limitation — weak, elderly, or late pregnancy with restricted mobility",
    3: "ICF d450 moderate limitation — walks with assistance",
    2: "ICF d450 mild limitation — slow but independent",
    1: "ICF d450 no significant limitation — fully mobile",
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
        "framework": "WHO ETAT + WHO Digital Health Interventions + WHO ICF mobility",
        "urgency_category": reference["category"],
        "etat_tier": reference["etat_tier"],
        "guideline": reference["guideline"],
        "clinical_signals": reference["clinical_signals"],
        "who_dhi_code": reference["dhi_code"],
        "who_dhi_label": reference["dhi_label"],
        "immobility_score": immobility_score,
        "icf_mobility": WHO_ICF_MOBILITY.get(immobility_score, WHO_ICF_MOBILITY[2]),
        "asal_context": "Community SMS/USSD intake for arid and semi-arid mobile clinic dispatch.",
    }


def _build_system_prompt() -> str:
    return (
        "You are the AfyaRoute NLP triage engine for Community Health Volunteers in Kenya ASAL counties. "
        "Parse unstructured SMS (English or Kiswahili) into structured emergency triage JSON. "
        "urgency_score MUST follow WHO ETAT: 5=RED emergency (ABCD: airway, breathing, bleeding, coma, convulsions, shock); "
        "4=YELLOW priority (severe pain, labour complications, poisoning, very high fever); "
        "3=GREEN queue; 2=monitoring; 1=routine. "
        "immobility_score MUST follow WHO ICF walking limitation 1-5 (5=cannot walk/unconscious). "
        "Also extract a location_keyword (town/village) when present. "
        "Return strictly JSON with keys: urgency_score, immobility_score, location_keyword, symptoms, clinical_rationale."
    )


def _call_openai(raw_sms: str) -> dict[str, Any]:
    api_key = settings.OPENAI_API_KEY.strip()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is required for OpenAI triage parsing")

    payload = {
        "model": settings.OPENAI_MODEL,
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


def _invoke_llm(raw_sms: str) -> dict[str, Any]:
    provider = settings.NLP_PROVIDER.strip().lower()
    errors: list[str] = []

    if provider in {"auto", "openai"} and settings.OPENAI_API_KEY:
        try:
            return _call_openai(raw_sms)
        except Exception as error:
            errors.append(f"openai: {error}")
            if provider == "openai":
                raise

    if provider in {"auto", "gemini"} and settings.GEMINI_API_KEY:
        try:
            return _call_gemini(raw_sms)
        except Exception as error:
            errors.append(f"gemini: {error}")
            if provider == "gemini":
                raise

    if errors:
        raise RuntimeError("; ".join(errors))
    raise RuntimeError("No LLM provider configured. Set OPENAI_API_KEY or GEMINI_API_KEY.")


def parse_sms_to_triage_json(raw_sms: str) -> dict:
    parsed = _invoke_llm(raw_sms)

    urgency = _normalize_score(parsed.get("urgency_score"), 2)
    immobility = _normalize_score(parsed.get("immobility_score"), 2)
    location = str(parsed.get("location_keyword") or "Unknown Node")
    symptoms = str(parsed.get("symptoms") or raw_sms[:50] + "...")
    alignment = _clinical_alignment(urgency, immobility)

    return {
        "symptoms": symptoms,
        "location_keyword": location,
        "urgency_score": urgency,
        "immobility_score": immobility,
        "clinical_rationale": str(
            parsed.get("clinical_rationale")
            or parsed.get("rationale")
            or alignment["guideline"]
        ),
        "clinical_alignment": alignment,
        "who_category": alignment["urgency_category"],
        "who_dhi_code": alignment["who_dhi_code"],
    }
