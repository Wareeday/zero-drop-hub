from typing import Literal, Optional

from pydantic import BaseModel, Field


class ClassifyIn(BaseModel):
    text: str
    task: Literal["lead", "ticket", "reply"] = "ticket"
    email: str = ""


class EnrichIn(BaseModel):
    domain: str


class LeadIn(BaseModel):
    email: str
    name: str = ""
    company: str = ""
    phone: str = ""
    website: str = ""
    domain: str = ""
    is_free_mail: bool = False
    website_title: str = ""
    website_description: str = ""
    message: str = ""
    score: int = Field(0, ge=0, le=100)
    intent: str = ""
    urgency: str = ""
    summary: str = ""
    event_id: str = ""


class ExtractIn(BaseModel):
    file_url: Optional[str] = None
    text: Optional[str] = None
    hint: str = ""


class ListingIn(BaseModel):
    event_id: str = ""
    title: str
    description: str = ""
    price: Optional[float] = None
    currency: str = "USD"
    category: str = ""
    condition: str = "unknown"
    tags: list[str] = []
    bullet_points: list[str] = []
    attributes: dict[str, str] = {}
    image_url: str = ""
    source_url: str = ""
    method: str = ""


class SuppressIn(BaseModel):
    email: str
    reason: str = "opt_out"
    source: str = ""


class DraftIn(BaseModel):
    inbound_text: str
    label: str = "interested"
    from_name: str = ""
    subject: str = ""


class SendEmailIn(BaseModel):
    to: str
    subject: str
    body: str
    kind: str = "reply"
    event_id: str = ""


class NotifyIn(BaseModel):
    title: str
    message: str = ""
    level: Literal["info", "warning", "error"] = "info"
