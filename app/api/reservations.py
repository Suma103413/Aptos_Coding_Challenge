from collections import defaultdict

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.config import settings
from app.db import pool
from app.domain import idempotency
from app.domain.reservations import OutOfStock, create_reservation, get_reservation

router = APIRouter()
ENDPOINT = "POST /reservations"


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


def request_fingerprint(body: ReservationRequest) -> str:
    return idempotency.fingerprint(ENDPOINT, body.model_dump())


@router.post("/reservations", status_code=201)
async def post_reservation(body: ReservationRequest, idempotency_key: str | None = Header(default=None)):
    if not idempotency_key or len(idempotency_key) > 255:
        return JSONResponse(status_code=400, content={"error": "IDEMPOTENCY_KEY_REQUIRED"})

    demand: dict[str, int] = defaultdict(int)
    for line in body.lines:
        demand[line.sku_id] += line.qty  # same SKU twice in a cart = summed

    async def work(owner: str):
        async def store_response_in_same_txn(conn, result):
            await idempotency.complete(conn, idempotency_key, owner, 201, result)

        try:
            result = await create_reservation(
                pool, body.cart_id, dict(demand),
                body.customer.lat if body.customer else None,
                body.customer.lng if body.customer else None,
                settings.reservation_ttl_seconds,
                in_txn=store_response_in_same_txn,
            )
            return 201, result, True
        except OutOfStock as exc:  # nothing was changed; the 409 itself is the (replayable) result
            return 409, {"error": "OUT_OF_STOCK", "skus": exc.skus}, False

    try:
        code, payload, replayed = await idempotency.run(
            pool, idempotency_key, ENDPOINT, request_fingerprint(body), work
        )
    except idempotency.KeyReused:
        return JSONResponse(status_code=422, content={"error": "IDEMPOTENCY_KEY_REUSED"})
    except idempotency.StillInProgress:
        return JSONResponse(status_code=409, content={"error": "REQUEST_IN_PROGRESS"}, headers={"Retry-After": "1"})
    return JSONResponse(status_code=code, content=payload, headers={"Idempotent-Replayed": "true"} if replayed else None)


@router.get("/reservations/{reservation_id}")
async def read_reservation(reservation_id: str):
    res = await get_reservation(pool, reservation_id)
    if res is None:
        return JSONResponse(status_code=404, content={"error": "NOT_FOUND"})
    return res
