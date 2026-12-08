from datetime import datetime, timedelta, timezone

import jwt

from app.auth import JWT_ALGORITHM
from app.config import get_settings
from app.models import User


def _register(client, username="alice", password="correct-horse-1"):
    return client.post("/auth/register", json={"username": username, "password": password})


def test_register_returns_user_without_password(client):
    r = _register(client)
    assert r.status_code == 201
    body = r.json()
    assert body["username"] == "alice"
    assert "password" not in body and "password_hash" not in body


def test_password_is_hashed_not_stored_plain(client, db):
    _register(client, password="correct-horse-1")
    user = db.query(User).one()
    assert user.password_hash != "correct-horse-1"
    assert user.password_hash.startswith("$2")  # bcrypt


def test_duplicate_username_is_409(client):
    assert _register(client).status_code == 201
    assert _register(client).status_code == 409


def test_short_password_is_422(client):
    assert _register(client, password="short").status_code == 422


def test_password_over_72_bytes_is_422(client):
    assert _register(client, password="é" * 40).status_code == 422  # 40 chars, 80 bytes


def test_login_returns_working_bearer_token(client):
    _register(client)
    r = client.post("/auth/token", data={"username": "alice", "password": "correct-horse-1"})
    assert r.status_code == 200
    token = r.json()["access_token"]
    assert r.json()["token_type"] == "bearer"

    me = client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["username"] == "alice"


def test_wrong_password_is_401(client):
    _register(client)
    r = client.post("/auth/token", data={"username": "alice", "password": "wrong-password"})
    assert r.status_code == 401


def test_unknown_user_is_401(client):
    r = client.post("/auth/token", data={"username": "nobody", "password": "whatever-123"})
    assert r.status_code == 401


def test_protected_route_without_token_is_401(client):
    assert client.get("/auth/me").status_code == 401


def test_garbage_token_is_401(client):
    assert client.get("/auth/me", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401


def test_expired_token_is_401(client):
    _register(client)
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    token = jwt.encode(
        {"sub": "1", "iat": past - timedelta(hours=1), "exp": past},
        get_settings().jwt_secret,
        algorithm=JWT_ALGORITHM,
    )
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_token_signed_with_other_secret_is_401(client):
    _register(client)
    exp = datetime.now(timezone.utc) + timedelta(minutes=5)
    token = jwt.encode({"sub": "1", "exp": exp}, "attacker-secret-" + "x" * 32, algorithm=JWT_ALGORITHM)
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_token_for_deleted_user_is_401(client, db, auth_headers):
    db.query(User).delete()
    db.commit()
    assert client.get("/auth/me", headers=auth_headers).status_code == 401


def test_config_rejects_weak_or_placeholder_secret():
    import pytest
    from pydantic import ValidationError

    from app.config import PLACEHOLDER_JWT_SECRET, Settings

    for bad in ("too-short", PLACEHOLDER_JWT_SECRET):
        with pytest.raises(ValidationError):
            Settings(jwt_secret=bad, _env_file=None)
