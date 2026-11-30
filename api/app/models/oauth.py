"""MCP 4.2: Tripsmith as its own OAuth 2.1 server for `/mcp/account` (migration 0030).

- `oauth_clients`: what an assistant registered about itself (RFC 7591 dynamic registration).
  `info` is the SDK's `OAuthClientInformationFull`, its client secret included: the SDK compares
  it as given (shortcut: a stored secret, not a hash; PKCE is the real guard for these clients).
- `oauth_grants`: one connection of one user to one client, the "Connected apps" row. Revoking
  it (or reusing a spent code or refresh token) kills every token issued under it.
- `oauth_tokens`: authorization codes, access and refresh tokens, stored as SHA-256 only (like
  `sessions.token_hash`). `used_at` marks a spent code or a rotated refresh token.
- `mcp_pending_actions`: a previewed write waiting for `confirmAction`; once executed, the row is
  the audit record. `args` are redacted (`services/mcp/log.clean_args`), the code is a hash.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedMixin, IdMixin


class OAuthClient(CreatedMixin, Base):
    __tablename__ = "oauth_clients"

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # the client_id we issued
    name: Mapped[str | None] = mapped_column(Text)  # self-reported (client_name)
    info: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)


class OAuthGrant(IdMixin, CreatedMixin, Base):
    __tablename__ = "oauth_grants"
    __table_args__ = (Index("ix_oauth_grants_user_id", "user_id"),)

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    client_id: Mapped[str] = mapped_column(
        ForeignKey("oauth_clients.id", ondelete="CASCADE"), nullable=False
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OAuthToken(IdMixin, CreatedMixin, Base):
    __tablename__ = "oauth_tokens"
    __table_args__ = (
        CheckConstraint("kind IN ('code', 'access', 'refresh')", name="kind"),
        Index("ix_oauth_tokens_grant_id", "grant_id"),
        Index("ix_oauth_tokens_expires_at", "expires_at"),
    )

    grant_id: Mapped[str] = mapped_column(
        ForeignKey("oauth_grants.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A code's request: code_challenge, redirect_uri, redirect_uri_explicit, resource, scopes.
    data: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class McpPendingAction(IdMixin, CreatedMixin, Base):
    __tablename__ = "mcp_pending_actions"
    __table_args__ = (
        Index("ix_mcp_pending_actions_user_id_created_at", "user_id", text("created_at DESC")),
    )

    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    grant_id: Mapped[str | None] = mapped_column(ForeignKey("oauth_grants.id", ondelete="SET NULL"))
    client_id: Mapped[str] = mapped_column(Text, nullable=False)
    tool: Mapped[str] = mapped_column(Text, nullable=False)
    args: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    code_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    fingerprint: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
