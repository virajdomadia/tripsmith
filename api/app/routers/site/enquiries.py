"""POST /enquiries — public, rate-limited (04 §rate limiting: 5 / 10 min / IP, and since review
2026-11-29 M1, 5 a day per inbox: the visitor copy goes to whatever address is given)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.infra.client_ip import RateLimited, client_ip
from app.infra.db import get_session
from app.infra.ratelimit import RateLimiter
from app.schemas.enquiries import EnquiryCreate, EnquiryCreated
from app.services.assistant_enquiry import ASSISTANT_UA_PREFIX
from app.services.enquiries import hash_ip, mailbox, submit_enquiry

ENQUIRY_LIMIT = 5
ENQUIRY_WINDOW_SECONDS = 600
INBOX_LIMIT = 5  # per inbox (aliases folded), per day
INBOX_WINDOW_SECONDS = 86400
INBOX_REFUSED = "Too many enquiries right now. Try again later, or WhatsApp us"


async def enquiry_rate_limit(request: Request) -> None:
    """Router dependency: runs before the body is parsed, so junk cannot probe rules for free."""
    limiter: RateLimiter = request.app.state.rate_limiter
    result = await limiter.hit(
        f"enquiry:{client_ip(request)}", limit=ENQUIRY_LIMIT, window_seconds=ENQUIRY_WINDOW_SECONDS
    )
    if not result.allowed:
        raise RateLimited(result.retry_after)


router = APIRouter(tags=["public"], dependencies=[Depends(enquiry_rate_limit)])


@router.post(
    "/enquiries",
    operation_id="submitEnquiry",
    status_code=status.HTTP_201_CREATED,
    response_model_by_alias=True,
)
async def post_enquiry(
    payload: EnquiryCreate,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_session)],
) -> EnquiryCreated:
    response.headers["Cache-Control"] = "no-store"
    state = request.app.state
    settings = state.settings
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    inbox = hash_ip(f"email:{mailbox(payload.email)}", secret=secret)
    limiter: RateLimiter = state.rate_limiter
    hit = await limiter.hit(
        f"enquiry-email:{inbox}", limit=INBOX_LIMIT, window_seconds=INBOX_WINDOW_SECONDS
    )
    if not hit.allowed:  # degraded passes: the site fails open
        raise RateLimited(hit.retry_after, INBOX_REFUSED)
    user_agent = request.headers.get("user-agent")
    return await submit_enquiry(
        db,
        payload,
        ip=client_ip(request),
        # Review 2026-11-29 L5: `mcp:<client>` marks an assistant enquiry; a browser can't claim it.
        user_agent=user_agent.removeprefix(ASSISTANT_UA_PREFIX) if user_agent else None,
        sender=state.email_sender,
        settings=settings,
        pdf=state.pdf,
    )
