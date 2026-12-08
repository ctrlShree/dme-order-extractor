from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.db import get_db
from app.extraction.validate import REQUIRED_FIELDS, FieldResult, derive_status, validate_fields
from app.models import Order, User
from app.schemas import OrderCreate, OrderList, OrderOut, OrderUpdate

router = APIRouter(prefix="/orders", tags=["orders"])


def get_owned_order(order_id: int, user: User, db: Session) -> Order:
    """Fetch an order only if the user owns it. Other users' orders are 404, not 403, so IDs don't leak."""
    order = db.scalar(select(Order).where(Order.id == order_id, Order.owner_id == user.id))
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Order not found")
    return order


def recompute_status(order: Order) -> None:
    # Stored values have all passed validation, so a non-null value counts as valid.
    order.status = derive_status(
        {f: FieldResult(getattr(order, f)) for f in REQUIRED_FIELDS if getattr(order, f) is not None}
    )


def apply_manual_fields(order: Order, data: dict[str, str | None]) -> None:
    """Validate human-entered fields and apply them, or reject the whole request with 422.

    Unlike extraction, invalid manual input is rejected rather than stored as null: the person
    is right there to fix it, and silently dropping what they typed would lose data.
    Sending null clears a field.
    """
    to_validate = {k: v for k, v in data.items() if v is not None}
    results, credentials = validate_fields(to_validate)
    errors = {k: r.issues for k, r in results.items() if r.issues}
    if errors:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"message": "Some fields failed validation; nothing was saved", "fields": errors},
        )
    for key in data:
        setattr(order, key, results[key].value if key in results else None)
    if "provider_name" in data:
        order.provider_credentials = credentials
    recompute_status(order)


@router.post("", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
def create_order(
    body: OrderCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> Order:
    order = Order(owner_id=user.id)
    apply_manual_fields(order, body.model_dump())
    db.add(order)
    db.commit()
    db.refresh(order)
    return order


@router.get("", response_model=OrderList)
def list_orders(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> OrderList:
    owned = select(Order).where(Order.owner_id == user.id)
    total = db.scalar(select(func.count()).select_from(owned.subquery()))
    items = db.scalars(owned.order_by(Order.id.desc()).limit(limit).offset(offset)).all()
    return OrderList(items=items, total=total, limit=limit, offset=offset)


@router.get("/{order_id}", response_model=OrderOut)
def get_order(order_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> Order:
    return get_owned_order(order_id, user, db)


@router.patch("/{order_id}", response_model=OrderOut)
def update_order(
    order_id: int,
    body: OrderUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Order:
    order = get_owned_order(order_id, user, db)
    apply_manual_fields(order, body.model_dump(exclude_unset=True))
    db.commit()
    db.refresh(order)
    return order


@router.delete("/{order_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_order(order_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    order = get_owned_order(order_id, user, db)
    db.delete(order)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
