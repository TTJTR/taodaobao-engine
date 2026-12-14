"""Fixed public demo invitations backed by the existing redemption ledger.

Only the HMAC of the fixed code is configured. Daily login identities and
interaction counters expire independently; the public code itself has no expiry.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.errors import AppError, ErrorCode
from app.core.invitations import InvitationClaims, hash_short_invitation_code
from app.db.database import get_session_factory
from app.db.models import InvitationRedemption

PUBLIC_PREFIX = "demo-public:"
READ_ROOTS = {
    "me",
    "runtime",
    "sources",
    "customer-profiles",
    "experiences",
    "capabilities",
    "sessions",
    "solution-runs",
    "research-tasks",
    "rehearsals",
    "presentations",
    "intelligence",
    "tenders",
    "response-matrices",
    "jobs",
    "expert-collaborations",
    "model-connections",
}


class PublicInvitationClaims(InvitationClaims):
    @property
    def token_id_hash(self) -> str:
        # A persistent type marker prevents a revoked proof being mistaken for
        # an unrestricted legacy judge invitation during session creation.
        return "public" + super().token_id_hash[:58]


def configured_hash() -> str:
    value = os.getenv("APP_PUBLIC_DEMO_CODE_HASH", "").strip()
    return value if re.fullmatch(r"[0-9a-f]{64}", value) else ""


def daily_claims(now: datetime | None = None) -> InvitationClaims:
    now = now or datetime.now(UTC)
    day = now.strftime("%Y-%m-%d")
    identity = hmac.new(
        (settings.invitation_signing_secret or "").encode(),
        f"public-demo:{configured_hash()}:{day}".encode(),
        hashlib.sha256,
    ).hexdigest()
    # The admission proof remains usable across midnight. Daily login buckets
    # still change at midnight UTC; no change to existing signed-token limits.
    expiry = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=2)
    return PublicInvitationClaims(identity, int(now.timestamp()), int(expiry.timestamp()), 100)


def public_claims_for_code(code: str) -> InvitationClaims | None:
    expected = configured_hash()
    actual = hash_short_invitation_code(code, settings.invitation_signing_secret or "")
    if expected and actual and hmac.compare_digest(expected, actual):
        return daily_claims()
    return None


def is_public_token(token_hash: str) -> bool:
    if not configured_hash():
        return False
    now = datetime.now(UTC)
    return any(
        hmac.compare_digest(
            token_hash[:24], daily_claims(now - timedelta(days=d)).token_id_hash[:24]
        )
        for d in (0, 1)
    )


async def consume_interaction(user_id: str) -> None:
    """Atomically debit both quotas, surviving restarts and concurrent requests."""
    now = datetime.now(UTC)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = midnight.isoformat()
    limits = (("shared", 50), (user_id, 10))
    factory = get_session_factory()
    async with factory() as db:
        for scope, limit in limits:
            key = hashlib.sha256(
                f"public-budget:{configured_hash()}:{day}:{scope}".encode()
            ).hexdigest()
            statement = (
                insert(InvitationRedemption)
                .values(
                    token_id_hash=key,
                    expires_at=midnight + timedelta(days=1),
                    max_uses=limit,
                    redeemed_count=1,
                )
                .on_conflict_do_update(
                    index_elements=["token_id_hash"],
                    set_={"redeemed_count": InvitationRedemption.redeemed_count + 1},
                    where=and_(
                        InvitationRedemption.redeemed_count < InvitationRedemption.max_uses,
                        InvitationRedemption.expires_at > now,
                    ),
                )
                .returning(InvitationRedemption.id)
            )
            if (await db.execute(statement)).scalar_one_or_none() is None:
                await db.rollback()
                raise AppError(
                    ErrorCode.QUOTA_EXCEEDED,
                    "今日演示交互额度已用完，请明天再试；资料和研究结果仍可查看。",
                    status_code=429,
                )
        await db.commit()
