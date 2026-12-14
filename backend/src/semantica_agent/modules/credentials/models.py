"""ORM models for owner-and-purpose-scoped credentials and resumable KEK rotations."""

from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class Credential(Base):
    """AEAD-encrypted credential strictly bound to `(owner_type, owner_id, purpose)`."""

    __tablename__ = "credentials"
    __table_args__ = (
        UniqueConstraint("owner_type", "owner_id", "purpose", name="uq_credentials_owner_purpose"),
    )

    credential_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_type: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    purpose: Mapped[str] = mapped_column(String(32), nullable=False)
    key_version: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    nonce_b64: Mapped[str] = mapped_column(String(32), nullable=False)
    ciphertext_b64: Mapped[str] = mapped_column(Text, nullable=False)
    masked_preview: Mapped[str] = mapped_column(String(64), nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class CredentialRotationRun(Base):
    """Resumable KEK re-encryption progress and verification ledger."""

    __tablename__ = "credential_rotation_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    target_key_version: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    total_count: Mapped[int] = mapped_column(Integer, nullable=False)
    rotated_count: Mapped[int] = mapped_column(Integer, nullable=False)
    verified_count: Mapped[int] = mapped_column(Integer, nullable=False)
    last_credential_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    initiated_by_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
