from collections import defaultdict

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.config import settings
from app.db import pool
from app.domain.reservations import OutOfStock, create_reservation, get_reservation

router = APIRouter()


class Line(BaseModel):
    sku_id: str = Field(min_length=1)
    qty: int = Field(gt=0, le=10000)


class Customer(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class ReservationRequest(BaseModel):
    cart_id: str = Field(min_length=1)
    lines: list[Line] = Field(min_length=1)
    customer: Customer | None = None  # distances are 0 when omitted (assumption D-008)


@router.post("/reservations", status_code=201)
async def post_reservation(body: ReservationRequest, idempotency_key: str | None = Header(default=None)):
    # NOTE: Idempotency-Key is accepted but not enforced yet. Step 5 adds the idempotency layer.
    demand: dict[str, int] = defaultdict(int)
    for line in body.lines:
        demand[line.sku_id] += line.qty  # same SKU twice in a cart = summed
    try:
        return await create_reservation(
            pool,
            body.cart_id,
            dict(demand),
            body.customer.lat if body.customer else None,
            body.customer.lng if body.customer else None,
            settings.reservation_ttl_seconds,
        )
    except OutOfStock as exc:
        return JSONResponse(status_code=409, content={"error": "OUT_OF_STOCK", "skus": exc.skus})


@router.get("/reservations/{reservation_id}")
async def read_reservation(reservation_id: str):
    res = await get_reservation(pool, reservation_id)
    if res is None:
        return JSONResponse(status_code=404, content={"error": "NOT_FOUND"})
    return res
