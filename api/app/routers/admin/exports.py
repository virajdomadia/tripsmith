"""`GET /admin/exports/{token}` (MCP 4.3 `exportCsv`): a CSV by signed link, no cookie.

The token is `services/mcp/owner.export_url`'s: what to export, HMAC-signed with its own key
derived from `SESSION_SECRET`, valid 10 minutes. The CSVs are the admin pages' own exports.
"""

import datetime as dt
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.infra.cache import NO_STORE
from app.infra.db import get_session
from app.routers.site.guards import same_origin_write
from app.schemas.admin_bookings import BookingFilters
from app.schemas.admin_enquiries import EnquiryFilters
from app.schemas.reports import ReportSection
from app.services import admin_enquiries, reports
from app.services.booking import desk
from app.services.mcp.owner import export_key
from app.services.oauth import read_request

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(same_origin_write)])
GONE = "This download link has expired. Ask your assistant for a new one."


def _csv(lines: object, filename: str) -> StreamingResponse:
    return StreamingResponse(
        lines,  # type: ignore[arg-type]
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', **NO_STORE},
    )


@router.get("/exports/{token}", include_in_schema=False)
async def export_route(
    token: str, request: Request, db: Annotated[AsyncSession, Depends(get_session)]
) -> StreamingResponse:
    keys = tuple(export_key(k) for k in request.app.state.settings.verify_secrets())
    fields = read_request(token, keys)
    if fields is None:
        raise ApiError("not_found", GONE)
    kind = fields.get("kind")
    if kind == "bookings":
        f = BookingFilters.model_validate(fields.get("filters") or {})
        return _csv(desk.bookings_csv(await desk.csv_records(db, f)), desk.csv_filename())
    if kind == "enquiries":
        e = EnquiryFilters.model_validate(fields.get("filters") or {})
        records = await admin_enquiries.csv_records(db, e)
        return _csv(admin_enquiries.csv_lines(records), admin_enquiries.csv_filename())
    if kind == "report":
        section = ReportSection(fields["section"])
        start = fields.get("from")
        end = fields.get("to")
        report = await reports.get_reports(
            db,
            dt.date.fromisoformat(start) if start else None,
            dt.date.fromisoformat(end) if end else None,
            demo=True,
        )
        head, rows = reports.section_csv(report, section)
        return _csv(
            admin_enquiries.csv_lines(rows, headers=head), reports.csv_filename(report, section)
        )
    raise ApiError("not_found", GONE)
