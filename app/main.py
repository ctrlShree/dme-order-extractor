from fastapi import FastAPI

from app.config import get_settings

# Fail fast on missing required config (e.g. JWT_SECRET) instead of at first request.
get_settings()

app = FastAPI(title="DME Order Intake API", version="0.1.0")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
