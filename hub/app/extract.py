"""Photo / PDF / text -> structured listing JSON, plus SSRF-safe fetching and domain enrichment."""
from __future__ import annotations

import base64
import html as htmllib
import io
import ipaddress
import logging
import re
import socket
from typing import Literal
from urllib.parse import urljoin, urlparse

from pydantic import BaseModel, Field

from .classifier import FREE_MAIL

log = logging.getLogger("hub.extract")


class ExtractError(Exception):
    pass


class Listing(BaseModel):
    title: str = Field(min_length=2)
    description: str = ""
    price: float | None = None
    currency: str = "USD"
    category: str = ""
    condition: Literal["new", "used", "refurbished", "unknown"] = "unknown"
    tags: list[str] = []
    bullet_points: list[str] = []
    attributes: dict[str, str] = {}


# ---- SSRF-safe fetch --------------------------------------------------------
def assert_public_url(url: str):
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ExtractError("invalid_url")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise ExtractError("dns_failed")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise ExtractError("blocked_private_address")


def fetch(http, url: str, max_bytes=8_000_000, truncate=False, timeout=20.0):
    """GET with manual redirects; every hop is re-checked so a redirect cannot reach internal hosts."""
    for _ in range(4):
        assert_public_url(url)
        with http.stream("GET", url, follow_redirects=False, timeout=timeout) as r:
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                url = urljoin(url, r.headers["location"])
                continue
            if r.status_code >= 400:
                raise ExtractError(f"fetch_failed_{r.status_code}")
            chunks, total = [], 0
            for chunk in r.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    if truncate:
                        chunks.append(chunk)
                        break
                    raise ExtractError("file_too_large")
                chunks.append(chunk)
            return b"".join(chunks), r.headers.get("content-type", "").split(";")[0].strip().lower()
    raise ExtractError("too_many_redirects")


def _sniff(data: bytes, ctype: str, url: str):
    if data[:4] == b"%PDF" or ctype == "application/pdf" or url.lower().split("?")[0].endswith(".pdf"):
        return "pdf", "application/pdf"
    if data[:3] == b"\xff\xd8\xff":
        return "image", "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image", "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image", "image/webp"
    if ctype.startswith("image/"):
        return "image", ctype
    return "text", ctype


def pdf_to_text(data: bytes, max_pages=10, max_chars=12000) -> str:
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        text = "\n".join((p.extract_text() or "") for p in reader.pages[:max_pages])
    except Exception:
        raise ExtractError("pdf_unreadable")
    text = text.strip()
    if not text:
        raise ExtractError("pdf_has_no_text_layer")
    return text[:max_chars]


# ---- heuristic fallback (no LLM needed for text / PDF) ----------------------
PRICE_RX = re.compile(r"(?:(USD|EUR|GBP|PKR|CAD|AUD)\s?|(\$|€|£|Rs\.?)\s?)(\d[\d,]*(?:\.\d{1,2})?)", re.I)
SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "rs": "PKR", "rs.": "PKR"}


def heuristic_listing(text: str) -> Listing:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    title = (lines[0] if lines else "Untitled item")[:120]
    price, currency = None, "USD"
    m = PRICE_RX.search(text)
    if m:
        code = m.group(1) or SYMBOLS.get((m.group(2) or "").lower(), "USD")
        currency, price = code.upper(), float(m.group(3).replace(",", ""))
    low = text.lower()
    cond = "refurbished" if "refurbish" in low else "used" if re.search(r"\b(used|pre-owned|second hand)\b", low) \
        else "new" if re.search(r"\b(brand new|new in box|unused)\b", low) else "unknown"
    return Listing(title=title if len(title) > 1 else "Untitled item", description=text.strip()[:1500],
                   price=price, currency=currency, condition=cond)


LISTING_SYSTEM = (
    "You turn raw product information (text from a PDF, or a product photo) into an online store listing. "
    'Reply with ONLY JSON: {"title": str, "description": str (2-4 plain sentences), "price": number or null, '
    '"currency": ISO code, "category": str, "condition": "new|used|refurbished|unknown", "tags": [up to 8 str], '
    '"bullet_points": [up to 5 str], "attributes": {"brand": "...", "color": "...", "size": "..."}}. '
    "Never invent a price or brand that is not visible or stated; use null or leave the key out. No dashes as punctuation."
)


def extract_listing(llm, http, *, text=None, file_url=None, hint="") -> dict:
    kind, image_url = "text", None
    if file_url:
        data, ctype = fetch(http, file_url)
        kind, mime = _sniff(data, ctype, file_url)
        if kind == "pdf":
            text = pdf_to_text(data)
        elif kind == "image":
            if not llm.enabled:
                raise ExtractError("vision_model_not_configured")
            if len(data) > 3_000_000:
                raise ExtractError("image_too_large_for_vision_model")
            image_url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        else:
            text = data.decode("utf-8", "ignore")[:12000]
    if not text and not image_url:
        raise ExtractError("no_input")

    listing, method = None, "heuristic"
    if llm.enabled:
        try:
            if image_url:
                content = [{"type": "text", "text": f"Context: {hint or 'product listing'}. Extract the listing."},
                           {"type": "image_url", "image_url": {"url": image_url}}]
                raw = llm.chat_json([{"role": "system", "content": LISTING_SYSTEM},
                                     {"role": "user", "content": content}],
                                    llm.s.llm_vision_model, json_mode=False, max_tokens=700)
            else:
                raw = llm.chat_json([{"role": "system", "content": LISTING_SYSTEM},
                                     {"role": "user", "content": f"Context: {hint or 'product listing'}\n\n{text[:8000]}"}],
                                    llm.s.llm_model_smart, max_tokens=700)
            raw["attributes"] = {k: str(v) for k, v in (raw.get("attributes") or {}).items() if v}
            listing, method = Listing.model_validate(raw), "llm"
        except Exception as exc:
            log.warning("LLM extraction failed (%s)", exc)
            if image_url:
                raise ExtractError("vision_extraction_failed")
    if listing is None:
        listing = heuristic_listing(text)
    out = listing.model_dump()
    out.update(method=method, source_kind=kind)
    return out


# ---- domain enrichment (CRM workflow) ---------------------------------------
DOMAIN_RX = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?\.[a-z]{2,}$")


def enrich_domain(http, domain: str) -> dict:
    domain = (domain or "").strip().lower().lstrip("@")
    out = {"domain": domain, "is_free_mail": domain in FREE_MAIL, "reachable": False,
           "website_title": "", "website_description": ""}
    if out["is_free_mail"] or not DOMAIN_RX.match(domain):
        return out
    try:
        data, _ = fetch(http, f"https://{domain}", max_bytes=300_000, truncate=True, timeout=8.0)
    except Exception:
        return out
    page = data.decode("utf-8", "ignore")
    t = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    d = (re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\'](.*?)["\']', page, re.I | re.S)
         or re.search(r'<meta[^>]+content=["\'](.*?)["\'][^>]+name=["\']description["\']', page, re.I | re.S))
    clean = lambda s: re.sub(r"\s+", " ", htmllib.unescape(s)).strip()  # noqa: E731
    out.update(reachable=True, website_title=clean(t.group(1))[:200] if t else "",
               website_description=clean(d.group(1))[:300] if d else "")
    return out
