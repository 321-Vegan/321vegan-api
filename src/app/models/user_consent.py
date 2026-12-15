import enum
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Enum, ForeignKey, Index, Integer, String
from sqlalchemy.orm import relationship

from app.database.base_class import Base


# Date of the terms (CGU) in force, shown on the website (app-terms page of
# 321vegan-www): to change with them when they change enough to be accepted
# again. The app then asks every account to accept them.
CURRENT_TERMS_VERSION = "2026-12-15"


class ConsentType(str, enum.Enum):
    # The terms (CGU), at a version: only ever accepted
    TERMS = "TERMS"
    # News from 321 Vegan by email: given or withdrawn
    MARKETING_EMAILS = "MARKETING_EMAILS"


class UserConsent(Base):
    """An acceptance of the terms or a choice about emails, kept as proof:
    rows are only added, the latest of a type is the user's current choice.
    """

    __tablename__ = "user_consents"
    __table_args__ = (
        Index("ix_user_consents_user_type", "user_id", "consent_type"),
    )

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    consent_type = Column(Enum(ConsentType), nullable=False)
    # The terms' version (CURRENT_TERMS_VERSION) for TERMS, null otherwise
    version = Column(String(32), nullable=True)
    granted = Column(Boolean, nullable=False)
    created_at = Column(DateTime, default=datetime.now, nullable=False)

    user = relationship("User", back_populates="consents")
