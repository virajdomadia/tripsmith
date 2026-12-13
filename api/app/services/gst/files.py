"""A GST document as a PDF: issue its number (committed), read what it prints in a short
transaction, then render with no connection held — the voucher's pattern (B7)."""

import asyncio
import logging
from typing import TYPE_CHECKING

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.errors import ApiError
from app.infra.email import EmailAttachment
from app.models import Booking, BookingAddon, DateChange, GstDocument, Payment, Refund
from app.models.enums import PaymentProvider
from app.services.booking.addons import AddonFact
from app.services.booking.changes import departure_dates
from app.services.booking.voucher import load_booking_facts, offline_reference
from app.services.format import inr, long_date
from app.services.gst.documents import NO_DOCUMENT, DocRef, issue, off_the_bill
from app.services.pdf.names import gst_filename

if TYPE_CHECKING:
    from app.services.pdf.gst import GstFacts

log = logging.getLogger(__name__)


def render_gst_document(facts: "GstFacts") -> bytes:
    """pdf/gst.py's renderer, imported on the first render: fpdf2 and fontTools cost about a
    second of CPU, and a cold start that serves no PDF should not pay it."""
    from app.services.pdf.gst import render_gst_document as render

    return render(facts)


async def gst_facts(db: AsyncSession, ref: str, doc: DocRef) -> "GstFacts":
    # fpdf2 loads on the first render, not on every cold start
    from app.services.pdf.gst import GstFacts

    try:
        booking = (await db.execute(select(Booking).where(Booking.ref == ref))).scalar_one()
        facts = await load_booking_facts(db, ref)
        if facts is None:
            raise ApiError("not_found", NO_DOCUMENT)
        payment_label = invoice_number = invoice_dated = reason = date_change = None
        if doc.payment_id:
            p = (await db.execute(select(Payment).where(Payment.id == doc.payment_id))).scalar_one()
            if doc.kind == "invoice" and p.date_change_id is not None:
                date_change = await _change_words(db, p.date_change_id)
            if p.provider == PaymentProvider.OFFLINE:
                offline = offline_reference(p)
                payment_label = f"Offline · {offline}" if offline else "Offline"
            else:
                payment_label = f"Razorpay · {p.razorpay_payment_id}"
        if doc.refund_id:
            r = (await db.execute(select(Refund).where(Refund.id == doc.refund_id))).scalar_one()
            reason = r.reason
        if doc.kind == "credit_note":
            # The invoice it credits: an Add extras invoice when it refunds an add-on bought
            # that way (P8b), else the booking's first invoice.
            bought_by = (
                await db.execute(
                    select(BookingAddon.payment_id).where(BookingAddon.refund_id == doc.refund_id)
                )
            ).scalar_one_or_none()
            which = (
                GstDocument.payment_id == bought_by
                if bought_by
                else GstDocument.payment_id.is_(None)
            )
            inv = (
                await db.execute(
                    select(GstDocument).where(
                        GstDocument.booking_id == booking.id, GstDocument.kind == "invoice", which
                    )
                )
            ).scalar_one_or_none()
            if inv is not None:
                invoice_number, invoice_dated = inv.number, inv.dated
        invoice_addons: tuple[AddonFact, ...] = ()
        if doc.kind == "invoice":
            # The first invoice: the checkout add-ons, less any taken off the price while the
            # booking was on its deposit (P5) — the price it invoices never had them.
            covered = and_(BookingAddon.payment_id.is_(None), ~off_the_bill())
            if doc.payment_id is not None:
                covered = BookingAddon.payment_id == doc.payment_id
            rows = (
                await db.execute(
                    select(BookingAddon)
                    .where(BookingAddon.booking_id == booking.id, covered)
                    .order_by(BookingAddon.position, BookingAddon.id)
                )
            ).scalars()
            invoice_addons = tuple(
                AddonFact(r.name, r.basis, r.travellers, r.nights, r.amount_paise) for r in rows
            )
        return GstFacts(
            doc=doc,
            booking=facts,
            billing_state=booking.billing_state,
            gstin=booking.gstin,
            company_name=booking.company_name,
            payment_label=payment_label,
            invoice_number=invoice_number,
            invoice_dated=invoice_dated,
            refund_reason=reason,
            invoice_addons=invoice_addons,
            date_change=date_change,
        )
    finally:
        await db.rollback()


async def _change_words(db: AsyncSession, change_id: str) -> str:
    """P7: "moved from 13 Nov 2026 to 20 Nov 2026 · fee ₹2,000" for a supplementary invoice
    (words, not an arrow: the PDF font has none)."""
    c = (await db.execute(select(DateChange).where(DateChange.id == change_id))).scalar_one()
    dates = await departure_dates(db, [c.from_departure_id, c.to_departure_id])
    fee = f" · fee {inr(c.fee_paise // 100)}" if c.fee_paise else ""
    return (
        f"moved from {long_date(dates[c.from_departure_id])} to "
        f"{long_date(dates[c.to_departure_id])}{fee}"
    )


# ASYNC109: the caller can't wrap this in `asyncio.timeout` — the bound must cover the render
# only, never cancel the issue and its commit halfway.
async def document_pdf(
    db: AsyncSession,
    ref: str,
    key: str,
    *,
    timeout: float | None = None,  # noqa: ASYNC109
    may_issue: bool = True,
) -> tuple[bytes, str]:
    """(PDF bytes, filename) for document `key` of booking `ref`, numbering it if the event
    missed it (unless `may_issue` is False: a read-only owner). `timeout` bounds the render
    only — never the issue and its commit."""
    doc = await issue(db, ref, key, may_issue=may_issue)
    facts = await gst_facts(db, ref, doc)
    render = asyncio.to_thread(render_gst_document, facts)
    pdf = await (asyncio.wait_for(render, timeout) if timeout else render)
    return pdf, gst_filename(ref, doc.number or key)


async def extras_invoice_attachment(
    db: AsyncSession, ref: str, razorpay_payment_id: str, settings: Settings
) -> EmailAttachment | None:
    """P8b: the tax invoice for one Add extras payment, or None (logged) — never raises. The
    render is bounded by `PDF_RENDER_TIMEOUT` (V7, Q-2)."""
    try:
        payment_id = (
            await db.execute(
                select(Payment.id).where(Payment.razorpay_payment_id == razorpay_payment_id)
            )
        ).scalar_one_or_none()
        await db.rollback()
        if payment_id is None:
            return None
        pdf, name = await document_pdf(
            db, ref, f"invoice-{payment_id}", timeout=settings.pdf_render_timeout
        )
    except ApiError:
        return None  # nothing it paid for joined the booking: no invoice
    except Exception:
        log.exception("Extras invoice for %s could not be issued; emailing without it", ref)
        return None
    return EmailAttachment(filename=name, content=pdf)


async def invoice_attachment(
    db: AsyncSession, ref: str, settings: Settings
) -> EmailAttachment | None:
    """The tax invoice for the fully-paid email, or None (logged) — never raises."""
    try:
        pdf, name = await document_pdf(db, ref, "invoice", timeout=settings.pdf_render_timeout)
    except ApiError:
        return None  # not fully paid: no invoice yet
    except Exception:
        log.exception("Invoice for %s could not be issued; emailing without it", ref)
        return None
    return EmailAttachment(filename=name, content=pdf)
