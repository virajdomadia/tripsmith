"""Enquiries sent from an AI assistant: the masked, plain-text summary the customer approves,
and (Task 3) the preview / confirm flow. No business logic lives in app/services/mcp/."""

from app.schemas.enquiries import EnquiryCreate
from app.services.format import inr, short_name

_QUOTES = str.maketrans(
    {"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'", "\u2026": "..."}
)
_MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
# type value -> (lead without a package, lead with one)
_LEADS = {
    "custom": ("Custom trip enquiry", "Custom trip enquiry about {}"),
    "contact": ("General enquiry", "General enquiry"),
    "callback": ("Callback request", "Callback request about {}"),
    "group": ("Group enquiry", "Group enquiry about {}"),
}


def mask_phone(phone: str) -> str:
    return f"ending {phone[-4:]}"


def mask_email(email: str) -> str:
    local, _, domain = email.rpartition("@")
    return f"{local[:1] if len(local) > 1 else ''}***@{domain}"


def plain_text(text: str, limit: int = 200) -> str:
    s = " ".join(text.translate(_QUOTES).split())
    return s[:limit] + "..." if len(s) > limit else s


def enquiry_summary(payload: EnquiryCreate, package_name: str | None) -> str:
    kind = payload.type.value
    none_lead, with_lead = _LEADS.get(kind, ("Enquiry", "Enquiry about {}"))
    parts = [with_lead.format(package_name) if package_name else none_lead]
    if payload.travel_month:
        parts.append(
            f"for {_MONTH_NAMES[payload.travel_month.month - 1]} {payload.travel_month.year}"
        )
    head = " ".join(parts)
    adults = f"{payload.adults} adult{'s' if payload.adults != 1 else ''}"
    pieces = [head, adults]
    if payload.children:
        pieces.append(f"{payload.children} child{'ren' if payload.children != 1 else ''}")
    pieces += [
        f"from {short_name(payload.name)}",
        f"phone {mask_phone(payload.phone)}",
        f"email {mask_email(payload.email)}",
    ]
    sentences = [", ".join(pieces) + "."]
    if payload.preferred_dates:
        sentences.append(f'Preferred dates: "{plain_text(payload.preferred_dates)}".')
    if payload.budget_paise:
        sentences.append(f"Budget: Rs {inr(payload.budget_paise // 100)[1:]} per person.")
    if payload.changes:
        sentences.append(f'Changes: "{plain_text(payload.changes)}".')
    if payload.message:
        sentences.append(f'Message: "{plain_text(payload.message)}".')
    return " ".join(sentences)
