"""Availability polls for the hub's unlisted /quest page (D&D session scheduling).

Self-contained: the model lives here so the daily-game models stay untouched.
The table is created by Base.metadata.create_all at startup because main.py
imports this module before the lifespan hook runs.
"""
import hmac
import json
import os
import re
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Session

from ..db.session import Base, get_db

router = APIRouter(prefix="/quest", tags=["quest"])

# A poll id is a month and a year, e.g. "dec-2026" or "jan-2027". Any month of
# 2026 to 2029 is accepted, so a new poll only needs a change to the page.
POLL_ID = re.compile(r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)-202[6-9]$")
# Days are numbered from the poll's first day. A one-month poll uses the day of
# the month; a longer one (up to two months) keeps counting past 31.
MAX_DAY = 62
MAX_RESPONSES_PER_POLL = 40


class QuestPollResponse(Base):
    __tablename__ = "quest_poll_responses"
    __table_args__ = (UniqueConstraint("poll", "slug", name="uq_quest_poll_slug"),)

    id = Column(Integer, primary_key=True, index=True)
    poll = Column(String(40), nullable=False, index=True)
    slug = Column(String(60), nullable=False)
    name = Column(String(30), nullable=False)
    pc = Column(String(30), nullable=False, default="")
    note = Column(String(80), nullable=False, default="")
    in_days = Column(Text, nullable=False, default="[]")
    maybe_days = Column(Text, nullable=False, default="[]")
    is_dm = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class SubmitRequest(BaseModel):
    name: str = Field(min_length=1, max_length=30)
    pc: str = Field(default="", max_length=30)
    note: str = Field(default="", max_length=80)
    in_days: List[int] = Field(default_factory=list, max_length=MAX_DAY)
    maybe_days: List[int] = Field(default_factory=list, max_length=MAX_DAY)
    dm_key: Optional[str] = Field(default=None, max_length=200)


class SubmitResponse(BaseModel):
    saved: bool
    rank: int
    is_dm: bool


def _is_dm(key: Optional[str]) -> bool:
    expected = os.getenv("QUEST_DM_KEY", "")
    return bool(expected) and bool(key) and hmac.compare_digest(key.encode(), expected.encode())


def _dm_slugs() -> set:
    # Names that always count as the DM, whatever device they submit from, so the
    # DM never takes one of the "first two" inspiration spots.
    raw = os.getenv("QUEST_DM_NAMES", "tremayne,tw,trey")
    return {re.sub(r"[^a-z0-9]+", "-", n.strip().lower()).strip("-") for n in raw.split(",") if n.strip()}


def _check_poll(poll: str) -> None:
    if not POLL_ID.match(poll):
        raise HTTPException(status_code=404, detail="Unknown poll")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _days(values: List[int]) -> List[int]:
    return sorted({d for d in values if 1 <= d <= MAX_DAY})


@router.post("/{poll}/submit", response_model=SubmitResponse)
def submit(poll: str, body: SubmitRequest, db: Session = Depends(get_db)):
    _check_poll(poll)
    name = _clean(body.name)
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60]
    if not slug:
        raise HTTPException(status_code=422, detail="Name needs at least one letter or number")

    in_days = _days(body.in_days)
    maybe_days = [d for d in _days(body.maybe_days) if d not in in_days]
    dm = _is_dm(body.dm_key) or slug in _dm_slugs()
    now = datetime.utcnow()

    row = (
        db.query(QuestPollResponse)
        .filter(QuestPollResponse.poll == poll, QuestPollResponse.slug == slug)
        .first()
    )
    if row is None:
        count = db.query(QuestPollResponse).filter(QuestPollResponse.poll == poll).count()
        if count >= MAX_RESPONSES_PER_POLL:
            raise HTTPException(status_code=409, detail="This poll is full")
        row = QuestPollResponse(poll=poll, slug=slug, created_at=now, is_dm=dm)
        db.add(row)
    elif dm:
        row.is_dm = True

    row.name = name
    row.pc = _clean(body.pc)
    row.note = _clean(body.note)
    row.in_days = json.dumps(in_days)
    row.maybe_days = json.dumps(maybe_days)
    row.updated_at = now
    db.commit()
    db.refresh(row)

    if row.is_dm:
        return SubmitResponse(saved=True, rank=0, is_dm=True)

    # Place among players only, in the order they first submitted.
    earlier = (
        db.query(QuestPollResponse)
        .filter(QuestPollResponse.poll == poll, QuestPollResponse.is_dm.is_(False))
        .order_by(QuestPollResponse.created_at, QuestPollResponse.id)
        .all()
    )
    rank = next((i + 1 for i, r in enumerate(earlier) if r.id == row.id), len(earlier))
    return SubmitResponse(saved=True, rank=rank, is_dm=False)


@router.get("/{poll}/results")
def results(poll: str, key: str = Query(default="", max_length=200), db: Session = Depends(get_db)):
    _check_poll(poll)
    if not _is_dm(key):
        raise HTTPException(status_code=403, detail="Not allowed")
    rows = (
        db.query(QuestPollResponse)
        .filter(QuestPollResponse.poll == poll)
        .order_by(QuestPollResponse.created_at, QuestPollResponse.id)
        .all()
    )
    return {
        "responses": [
            {
                "name": r.name,
                "pc": r.pc,
                "note": r.note,
                "in_days": json.loads(r.in_days or "[]"),
                "maybe_days": json.loads(r.maybe_days or "[]"),
                "is_dm": bool(r.is_dm),
                "created_at": r.created_at.isoformat() + "Z",
                "updated_at": r.updated_at.isoformat() + "Z",
            }
            for r in rows
        ]
    }
