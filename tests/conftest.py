import os

# Test config must be set before the app is imported. Tests never need a real Gemini key.
os.environ.setdefault("JWT_SECRET", "test-secret-not-for-production-0123456789")
os.environ.setdefault("DATABASE_URL", "sqlite:///./test_dme_orders.db")
# The live Gemini test runs only if a key is exported in the shell (not merely present in .env),
# so a plain `pytest` never spends quota or depends on the network. Every other test sees no key.
LIVE_GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
os.environ["GEMINI_API_KEY"] = ""

from collections.abc import Iterator  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app import models  # noqa: E402, F401  (registers tables)
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db() -> Iterator[None]:
    """Every test starts with empty tables."""
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def db() -> Iterator[Session]:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app) as c:  # `with` runs the app's startup (table creation)
        yield c


def register_and_login(client: TestClient, username: str, password: str = "correct-horse-1") -> dict:
    """Create a user and return an Authorization header for them."""
    r = client.post("/auth/register", json={"username": username, "password": password})
    assert r.status_code == 201, r.text
    r = client.post("/auth/token", data={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture
def auth_headers(client: TestClient) -> dict:
    return register_and_login(client, "alice")


def pytest_sessionfinish(session, exitstatus):
    engine.dispose()
    db_file = engine.url.database
    if db_file and os.path.exists(db_file):
        os.remove(db_file)
