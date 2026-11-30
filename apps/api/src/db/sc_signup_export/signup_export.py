"""Sanar y Criar: sign-ups that agreed to be copied to the marketing sheet.

One row per new account that ticked the box of the sign-up form (it is off by
default) when coming for the free guide. The row is the proof of that consent
and the queue of the copy (services/sc_signup_export.py). No name or email is
kept here: they are read from the account when it is sent.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SignupExport(SQLModel, table=True):
    """Status: pending (waiting for the verified email, or to be retried) |
    sent | withdrawn (she took the consent back: never sent; set by SQL, see
    docs/registros-hoja.md)."""

    __tablename__ = "sc_signup_export"
    __table_args__ = (Index("ix_sc_signup_export_status_next", "status", "next_attempt_at"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(
        sa_column=Column(Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False, unique=True)
    )
    org_id: int = Field(
        sa_column=Column(Integer, ForeignKey("organization.id", ondelete="CASCADE"), nullable=False)
    )
    origen: str = Field(sa_column=Column(String(32), nullable=False))
    # Which wording she agreed to (the web's REGISTRO_CONSENT_VERSION).
    consent_version: str = Field(sa_column=Column(String(32), nullable=False))
    consent_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime(timezone=True), nullable=False))
    status: str = Field(default="pending", sa_column=Column(String(16), nullable=False, default="pending"))
    attempts: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    next_attempt_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime(timezone=True), nullable=False))
    sent_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
