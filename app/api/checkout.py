import uuid
from uuid import UUID

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from app.api.reservations import Customer, Line
from app.config import settings
from app.db import pool
from app.domain import idempotency, saga
from app.domain.checkout import checkout_work

router = APIRouter()
ENDPOINT = "POST /checkout"


class CheckoutRequest(BaseModel):
    reservation_id: UUID | None = None
    cart_id: str | None = Field(default=None, min_length=1)
    lines: list[Line] | None = Field(default=None, min_length=1)
    customer: Customer | None = None

    @model_validator(mode="after")
    def exactly_one_form(self):
        if self.reservation_id is None and not (self.cart_id and self.lines):
            raise ValueError("send either reservation_id, or cart_id + lines")
        if self.reservation_id is not None and (self.cart_id or self.lines):
            raise ValueError("send reservation_id OR a cart, not both")
        return self


@router.post("/checkout")
async def post_checkout(body: CheckoutRequest, idempotency_key: str | None = Header(default=None)):
    if not idempotency_key or len(idempotency_key) > 255:
        return JSONResponse(status_code=400, content={"error": "IDEMPOTENCY_KEY_REQUIRED"})
    fp = idempotency.fingerprint(ENDPOINT, body.model_dump(mode="json"))

    async def work(owner: str):
        return await checkout_work(pool, idempotency_key, body, f"{settings.replica_id}:{owner}")

    try:
        code, payload, replayed = await idempotency.run(pool, idempotency_key, ENDPOINT, fp, work)
    except idempotency.KeyReused:
        return JSONResponse(status_code=422, content={"error": "IDEMPOTENCY_KEY_REUSED"})
    except idempotency.StillInProgress:
        return JSONResponse(status_code=409, content={"error": "REQUEST_IN_PROGRESS"}, headers={"Retry-After": "1"})
    return JSONResponse(status_code=code, content=payload,
                        headers={"Idempotent-Replayed": "true"} if replayed else None)


@router.get("/orders/{order_id}")
async def get_order(order_id: str):
    try:
        uuid.UUID(order_id)
    except ValueError:
        return JSONResponse(status_code=404, content={"error": "NOT_FOUND"})
    order = await saga.describe_order(pool, order_id)
    if order is None:
        return JSONResponse(status_code=404, content={"error": "NOT_FOUND"})
    return order
