# AfyaRoute Backend

FastAPI backend for AfyaRoute AI. It receives triage inputs, stores patient alerts in PostgreSQL/PostGIS, calculates dispatch priority, and coordinates route optimization and SMS workflows.

## How it works

The backend is organized around a few core pieces:

- `app/main.py` exposes the HTTP API, WebSocket updates, and dispatch endpoints.
- `app/worker.py` runs the SMS ingestion and Africa's Talking delivery workflow in Celery.
- `app/services/nlp.py` turns incoming SMS text into structured triage data using OpenAI or Gemini, with a rule-based fallback if configured.
- `app/services/vrp_solver.py` handles route optimization and geography-related dispatch logic.
- `app/core/database.py` wires SQLAlchemy to PostgreSQL/PostGIS.

The app expects PostGIS so it can store clinic and patient coordinates, and Redis for Celery/broker usage.

## Requirements

- Python 3.10+ recommended
- PostgreSQL with PostGIS enabled
- Redis on `localhost:6379`
- API keys for any external services you want enabled

## Environment

Copy [`.env.example`](.env.example) to `.env` and fill in the values you need.

Required or commonly used variables:

- `DATABASE_URL` for PostgreSQL/PostGIS
- `ORS_API_KEY` for OpenRouteService geocoding/routing
- `NLP_PROVIDER` set to `openai`, `gemini`, or `auto`
- `OPENAI_API_KEY` and `OPENAI_MODEL` for OpenAI parsing
- `GEMINI_API_KEY` and `GEMINI_MODEL` for Gemini parsing
- `NLP_ALLOW_RULE_BASED_FALLBACK=true` to allow offline parsing without an LLM key
- `AT_USERNAME` and `AT_API_KEY` for Africa's Talking SMS delivery

Where to get keys:

- OpenAI: create an API key in the OpenAI platform dashboard.
- Gemini: create a key in Google AI Studio or the Google Cloud Gemini/GenAI settings you use.
- OpenRouteService: generate a key in the OpenRouteService dashboard.
- Africa's Talking: use your Africa's Talking sandbox or production account dashboard.

## Run Locally

From the backend folder:

1. Create and activate your virtual environment.
2. Install dependencies with `pip install -r requirements.txt`.
3. Ensure PostgreSQL, PostGIS, and Redis are running.
4. Set up `.env`.
5. Start the API with `uvicorn app.main:app --reload --host 127.0.0.1 --port 8000`.

If you also need the Celery worker, run it in a second terminal from the same folder:

`celery -A app.worker.celery_app worker --loglevel=info`

## Database Setup

The startup hook creates the required tables and ensures the `postgis` extension exists. If you are starting from scratch, make sure the target database exists before launching the app.

## Notes

- No API keys should be committed. Keep them in `.env` only.
- The repository should ignore `.env` files, Python caches, and local virtual environments.
- The backend currently assumes Redis and PostgreSQL are local unless you change the connection values in `.env` or the code.