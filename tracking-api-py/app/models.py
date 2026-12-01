"""Schemas de entrada (validacao automatica pelo Pydantic/FastAPI)."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Status = Literal[
    "CREATED", "IN_TRANSIT", "OUT_FOR_DELIVERY", "DELIVERED", "FAILED", "RETURNED"
]


class Destination(BaseModel):
    address: str = Field(min_length=1)
    city: str = Field(min_length=1)
    state: str = Field(min_length=1)
    zip: str | None = None
    country: str = "BR"


class DeliveryIn(BaseModel):
    trackingCode: str | None = Field(default=None, min_length=5, max_length=40)
    customerId: str = Field(min_length=1, max_length=100)
    customerName: str = Field(min_length=1, max_length=200)
    carrier: str = Field(min_length=1, max_length=100)
    destination: Destination


class EventIn(BaseModel):
    # eventId (opcional) = chave de idempotencia: reenviar o mesmo evento nao duplica
    eventId: str | None = Field(default=None, min_length=1, max_length=100)
    status: Status
    description: str | None = Field(default=None, max_length=500)
    location: str | None = Field(default=None, max_length=200)
    occurredAt: datetime | None = None
