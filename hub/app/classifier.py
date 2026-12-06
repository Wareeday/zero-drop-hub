"""LLM classifier (lead / support ticket / email reply) with deterministic rule-based fallback.

Compliance rule: opt-out and bounce detection never depends on the LLM. If the regex sees
"unsubscribe"-style text, the label is forced, whatever the model said.
"""
from __future__ import annotations

import json
import logging
import re
from typing import Literal

from pydantic import BaseModel, Field

log = logging.getLogger("hub.classifier")

FREE_MAIL = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "proton.me",
             "protonmail.com", "aol.com", "live.com", "msn.com", "gmx.com", "mail.com", "yandex.com",
             "zoho.com"}

TEXT_KEYS = ("message", "body", "text", "subject", "description", "content", "comment", "notes", "note")


def payload_text(payload) -> str:
    if isinstance(payload, dict):
        parts = [str(payload[k]) for k in TEXT_KEYS if payload.get(k)]
        if parts:
            return "\n".join(parts)[:4000]
    return json.dumps(payload, ensure_ascii=False)[:2000]


def classify_task_for(source: str):
    return {"lead": "lead", "reply": "reply", "listing": None}.get(source, "ticket")


# ---- output schemas ---------------------------------------------------------
class LeadResult(BaseModel):
    intent: Literal["buying", "researching", "partnership", "support", "spam", "other"] = "other"
    urgency: Literal["low", "medium", "high"] = "low"
    score: int = Field(0, ge=0, le=100)
    summary: str = ""


class TicketResult(BaseModel):
    category: Literal["billing", "bug", "feature_request", "how_to", "account", "sales_lead", "spam", "other"] = "other"
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    sentiment: Literal["negative", "neutral", "positive"] = "neutral"
    summary: str = ""


class ReplyResult(BaseModel):
    label: Literal["interested", "question", "not_interested", "opt_out", "out_of_office", "bounce", "other"] = "other"
    summary: str = ""


# ---- rules ------------------------------------------------------------------
SPAM_WORDS = ("seo service", "backlink", "crypto", "casino", "viagra", "guest post", "buy followers",
              "forex", "loan offer")
BUY_WORDS = ("quote", "pricing", "price", "hire", "budget", "proposal", "looking for", "we need", "i need",
             "project", "estimate", "how much", "demo", "contract")
URGENT_WORDS = ("asap", "urgent", "immediately", "today", "this week", "deadline", "right away")

R_OPT = re.compile(r"\b(unsubscribe|opt[- ]?out|remove me|stop (emailing|contacting|sending)|do not contact|"
                   r"don'?t (email|contact) me|take me off|no more emails)\b", re.I)
R_BOUNCE = re.compile(r"(undeliverable|delivery (status )?notification|mailer-daemon|address not found|"
                      r"delivery has failed|mailbox (full|unavailable))", re.I)
R_OOO = re.compile(r"(out of (the )?office|auto[- ]?reply|automatic reply|on vacation|away until|on leave)", re.I)
R_NO = re.compile(r"(not interested|no thanks|no thank you|not a fit|not looking|not at this time)", re.I)
R_YES = re.compile(r"(interested|sounds good|let'?s (talk|chat|schedule|connect)|book a call|"
                   r"send (me )?(more )?(details|info|pricing)|yes,? please|happy to (talk|chat))", re.I)

TICKET_RULES = [
    ("spam", re.compile("|".join(map(re.escape, SPAM_WORDS)), re.I)),
    ("billing", re.compile(r"\b(invoice|refund|charge[ds]?|payment|billing|subscription)\b", re.I)),
    ("bug", re.compile(r"\b(error|bug|crash(es|ed)?|broken|not working|fails?|failed|exception)\b", re.I)),
    ("account", re.compile(r"\b(password|log ?in|account|2fa|locked out)\b", re.I)),
    ("feature_request", re.compile(r"\b(feature|would be (nice|great)|please add|suggestion)\b", re.I)),
    ("sales_lead", re.compile(r"\b(pricing|quote|demo|purchase|enterprise plan)\b", re.I)),
    ("how_to", re.compile(r"\b(how (do|can|to)|where (do|can)|help me)\b", re.I)),
]


def _reply_label(text: str) -> str:
    if R_OPT.search(text):
        return "opt_out"
    if R_BOUNCE.search(text):
        return "bounce"
    if R_OOO.search(text):
        return "out_of_office"
    if R_NO.search(text):
        return "not_interested"
    if R_YES.search(text):
        return "interested"
    if "?" in text:
        return "question"
    return "other"


def _rules_reply(text, email=""):
    label = _reply_label(text)
    return {"label": label, "summary": f"Rule-based: {label.replace('_', ' ')}"}


def _rules_lead(text, email=""):
    t = text.lower()
    if any(k in t for k in SPAM_WORDS):
        return {"intent": "spam", "urgency": "low", "score": 0, "summary": "Looks like spam."}
    buying = any(k in t for k in BUY_WORDS)
    urgent = any(k in t for k in URGENT_WORDS)
    domain = email.split("@")[-1].lower() if "@" in email else ""
    score = 30 + (25 if buying else 0) + (15 if urgent else 0) + (10 if len(t) > 200 else 0)
    if domain and domain not in FREE_MAIL:
        score += 15
    intent = "buying" if buying else ("support" if re.search(r"\b(help|issue|problem|support)\b", t) else "researching")
    return {"intent": intent, "urgency": "high" if urgent else "medium" if buying else "low",
            "score": min(score, 100), "summary": text.strip().split("\n")[0][:140]}


def _rules_ticket(text, email=""):
    t = text.lower()
    cat = next((name for name, rx in TICKET_RULES if rx.search(text)), "other")
    if re.search(r"\b(down|outage|urgent|asap|immediately|production|data loss|cannot access)\b", t):
        prio = "urgent"
    elif re.search(r"\b(refund|charged twice|unacceptable|cancel|angry)\b", t):
        prio = "high"
    else:
        prio = "low" if cat in ("how_to", "feature_request") else "normal"
    neg = bool(re.search(r"\b(angry|unacceptable|terrible|worst|furious|disappointed)\b", t))
    return {"category": cat, "priority": prio, "sentiment": "negative" if neg else "neutral",
            "summary": text.strip().split("\n")[0][:140]}


TASKS = {
    "lead": (LeadResult, _rules_lead,
             'You triage inbound sales leads. Reply with ONLY JSON: {"intent": "buying|researching|partnership|'
             'support|spam|other", "urgency": "low|medium|high", "score": integer 0-100 for how likely this is '
             'a real paying opportunity, "summary": one short sentence}.'),
    "ticket": (TicketResult, _rules_ticket,
               'You triage support tickets. Reply with ONLY JSON: {"category": "billing|bug|feature_request|'
               'how_to|account|sales_lead|spam|other", "priority": "low|normal|high|urgent", "sentiment": '
               '"negative|neutral|positive", "summary": one short sentence}.'),
    "reply": (ReplyResult, _rules_reply,
              'You classify replies to cold outreach emails. Reply with ONLY JSON: {"label": "interested|'
              'question|not_interested|opt_out|out_of_office|bounce|other", "summary": one short sentence}. '
              'Use opt_out for any request to stop contact or be removed.'),
}


class Classifier:
    def __init__(self, llm, settings):
        self.llm, self.s = llm, settings

    def classify(self, text: str, task: str = "ticket", email: str = "") -> dict:
        model_cls, rules, system = TASKS[task]
        text = (text or "").strip()[:4000]
        result = None
        if self.llm.enabled and text:
            try:
                raw = self.llm.chat_json([{"role": "system", "content": system},
                                          {"role": "user", "content": text}],
                                         self.s.llm_model_fast, max_tokens=300)
                result = model_cls.model_validate(raw).model_dump()
                result["method"] = "llm"
            except Exception as exc:  # network, quota, bad JSON: never block delivery
                log.warning("LLM classify failed (%s); using rules", exc)
        if result is None:
            result = model_cls.model_validate(rules(text, email)).model_dump()
            result["method"] = "rules"
        if task == "reply":
            hard = _reply_label(text)
            if hard in ("opt_out", "bounce") and result["label"] != hard:
                result["label"], result["method"] = hard, result["method"] + "+guard"
        return result

    def draft_reply(self, inbound: str, label: str, from_name: str = "", subject: str = "") -> dict:
        subj = subject if subject.lower().startswith("re:") else f"Re: {subject or 'your message'}"
        first = (from_name or "").split(" ")[0] or "there"
        sender = self.s.sender_name
        body, method = None, "template"
        if self.llm.enabled:
            try:
                sys = ("You write short, polite plain-text email replies (max 90 words) for a freelance "
                       "automation engineer. Never invent prices, dates or promises. No emojis. No dashes "
                       f"as punctuation. Sign off as {sender or 'the sender'}.")
                body = self.llm.chat([{"role": "system", "content": sys},
                                      {"role": "user", "content": f"Their reply ({label}):\n{inbound[:1500]}"}],
                                     self.s.llm_model_smart, max_tokens=250, temperature=0.4).strip()
                method = "llm"
            except Exception as exc:
                log.warning("LLM draft failed (%s); using template", exc)
        if not body:
            book = f" You can pick a time here: {self.s.booking_url}" if self.s.booking_url else ""
            if label == "question":
                body = (f"Hi {first},\n\nThanks for your question. I will send a clear answer shortly."
                        f"{book}\n\nBest,\n{sender}")
            else:
                body = (f"Hi {first},\n\nThanks for getting back to me, glad this looks relevant.{book}\n\n"
                        f"If you share a little more about what you need and your timeline, I will send "
                        f"specifics.\n\nBest,\n{sender}")
        body = body.replace("\u2014", ",").replace("\u2013", "-")
        return {"subject": subj, "body": body.strip(), "method": method}
