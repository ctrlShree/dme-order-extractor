import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from app.config import get_settings
from app.db import init_db
from app.routers import auth as auth_router
from app.routers import orders as orders_router

# Fail fast on missing required config (e.g. JWT_SECRET) instead of at first request.
get_settings()

# App logs carry order IDs and field status only, never PHI.
logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s - %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    init_db()
    yield


app = FastAPI(title="DME Order Intake API", version="0.1.0", lifespan=lifespan)
app.include_router(auth_router.router)
app.include_router(orders_router.router)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}
