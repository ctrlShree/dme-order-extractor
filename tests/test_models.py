from datetime import date

from sqlalchemy import inspect

from app.db import engine
from app.models import STATUS_NEEDS_REVIEW, Order, User


def test_startup_creates_tables(client):
    tables = set(inspect(engine).get_table_names())
    assert {"users", "orders"} <= tables


def test_order_defaults_to_needs_review_with_null_fields(db):
    user = User(username="alice", password_hash="x")
    order = Order(owner=user, source_filename="fax.pdf")
    db.add(order)
    db.commit()
    db.refresh(order)

    assert order.status == STATUS_NEEDS_REVIEW
    assert order.patient_first_name is None
    assert order.provider_npi is None
    assert order.created_at is not None and order.updated_at is not None


def test_order_round_trips_fields_and_extraction_json(db):
    user = User(username="bob", password_hash="x")
    extraction = {"fields": {"provider_npi": {"value": None, "issues": ["Luhn check failed"]}}}
    db.add(Order(owner=user, patient_dob=date(1900, 12, 5), extraction=extraction))
    db.commit()

    stored = db.query(Order).one()
    assert stored.patient_dob == date(1900, 12, 5)
    assert stored.extraction == extraction
    assert stored.owner_id == user.id
