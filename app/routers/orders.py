import copy
import hashlib
import logging
from pathlib import PurePath

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import get_settings
from app.db import get_db
from app.extraction.llm import ExtractionMalformed, ExtractionUnavailable
from app.extraction.pdf_text import InvalidPdf, NotAPdf, open_pdf, page_texts
from app.extraction.pipeline import extract_order, status_from_report
from app.extraction.validate import REQUIRED_FIELDS, validate_fields
from app.models import Order, User
from app.schemas import OrderCreate, OrderList, OrderOut, OrderUpdate

# Never log PHI: only order IDs and per-field status.
logger = logging.getLogger("app.orders")

router = APIRouter(prefix="/orders", tags=["orders"])

_CHUNK = 1024 * 1024


def get_owned_order(order_id: int, user: User, db: Session) -> Order:
    """Fetch an order only if the user owns it. Other users' orders are 404, not 403, so IDs don't leak."""
    order = db.scalar(select(Order).where(Order.id == order_id, Order.owner_id == user.id))
    if order is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Order not found")
    return order


def recompute_status(order: Order) -> None:
    """Stored values have all passed validation. For uploaded orders, a field whose extraction
    had a blocking issue (e.g. unverified scan evidence) still blocks until a human sets it."""
    values = {f: getattr(order, f) for f in REQUIRED_FIELDS}
    order.status = status_from_report(values, (order.extraction or {}).get("fields", {}))


def mark_resolved_by_user(order: Order, keys) -> None:
    if not order.extraction:
        return
    extraction = copy.deepcopy(order.extraction)  # reassign so SQLAlchemy sees the JSON change
    for key in keys:
        if key in extraction.get("fields", {}):
            extraction["fields"][key]["resolved_by_user"] = True
    order.extraction = extraction


def apply_manual_fields(order: Order, data: dict[str, str | None]) -> None:
    """Validate human-entered fields and apply them, or reject the whole request with 422.

    Unlike extraction, invalid manual input is rejected rather than stored as null: the person
    is right there to fix it, and silently dropping what they typed would lose data.
    Sending null clears a field. Sending a value (even the extracted one, to confirm it) marks that
    field's extraction issues as resolved by the user.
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
    mark_resolved_by_user(order, [k for k, v in data.items() if v is not None])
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


async def _read_limited(file: UploadFile, max_bytes: int) -> bytes:
    """Read the upload in chunks and stop as soon as it exceeds the limit."""
    data = bytearray()
    while chunk := await file.read(_CHUNK):
        data += chunk
        if len(data) > max_bytes:
            raise HTTPException(
                status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"File is larger than the {max_bytes // (1024 * 1024)} MB limit",
            )
    return bytes(data)


@router.post("/upload", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def upload_order(
    file: UploadFile = File(..., description="A PDF order (scanned fax or digital)"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Order:
    """Create an order from a PDF. Fields that can't be found or fail validation are stored
    as null, with the reason in `extraction`, and the order is marked `needs_review`."""
    data = await _read_limited(file, get_settings().max_upload_mb * 1024 * 1024)
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="Uploaded file is empty")
    try:
        reader = open_pdf(data)  # checks %PDF magic bytes, not just the content type
    except NotAPdf as exc:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=str(exc))
    except InvalidPdf as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))

    try:
        outcome = extract_order(data, page_texts(reader))
    except ExtractionUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=f"Extraction unavailable: {exc}")
    except ExtractionMalformed as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail=f"Model returned malformed output: {exc}")

    outcome.report["page_count"] = len(reader.pages)
    order = Order(
        owner_id=user.id,
        **outcome.values,
        provider_credentials=outcome.provider_credentials,
        status=outcome.status,
        extraction=outcome.report,
        # Keep only the base name; Windows clients may send backslash paths.
        source_filename=PurePath((file.filename or "upload.pdf").replace("\\", "/")).name[:255],
        source_sha256=hashlib.sha256(data).hexdigest(),
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    logger.info(
        "order %s created from upload: status=%s fields=%s",
        order.id,
        order.status,
        {f: ("ok" if outcome.values[f] is not None else "null") for f in REQUIRED_FIELDS},
    )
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
