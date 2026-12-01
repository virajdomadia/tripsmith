"""MCP 4.3: the owner's catalogue actions — coupons, packages, destinations, trip leaders, reviews.

Each `plan_*` validates with the site's own input model and reads the target (writes nothing,
sends nothing); each `run_*` calls the service the admin route calls. The package routes'
chains (alerts for new dates, waitlist offers after more seats) live here now and the routes
call them, so the site and an assistant run the same code. Updates take only the fields to
change, merged over the current values (`common.merged`).
"""

import os
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import ApiError
from app.models import Package, Review, User
from app.models.enums import PackageStatus
from app.schemas.admin_calendar import NewDeparture, NewDepartureInput
from app.schemas.catalog import (
    AdminPackage,
    DestinationInput,
    PackageInput,
)
from app.schemas.coupons import CouponInput
from app.schemas.leaders import LeaderInput
from app.schemas.reviews import ReviewState
from app.services import admin_coupons, alerts, reviews
from app.services.booking import waitlist
from app.services.booking.after_capture import Notify
from app.services.catalog import admin_destinations, admin_leaders, admin_packages
from app.services.catalog.cover_url import check_cover_url
from app.services.email.waitlist import walk_and_send
from app.services.owner_actions.common import changes_text, dump, fields_text, merged, need, parse
from app.services.pending_actions import Action, Ctx, Plan

# --- the chains the package routes used to hold -----------------------------------------------


async def package_status_and_alert(
    db: AsyncSession, state: Any, id: str, status: PackageStatus
) -> AdminPackage:
    was_live = await admin_packages.is_live(db, id)
    out = await admin_packages.set_status(db, id, status)
    if status is PackageStatus.LIVE and not was_live:
        # v3 C3 (R30): a package going live with dates is new dates for its destination.
        new = await alerts.upcoming_ids(db, id)
        await alerts.send_for_new_dates(db, id, new, Notify.of(state))
    return out


async def departure_and_alert(
    db: AsyncSession, state: Any, id: str, payload: NewDepartureInput
) -> NewDeparture:
    out = await admin_packages.add_departure(db, id, payload)
    await alerts.send_for_new_dates(db, id, [out.id], Notify.of(state))
    return out


async def package_update_and_alert(
    db: AsyncSession, state: Any, id: str, payload: PackageInput
) -> AdminPackage:
    before = await alerts.upcoming_ids(db, id)
    out = await admin_packages.update_package(db, id, payload)
    # P6: more seats on a date with a waitlist are offered down it at once.
    await walk_and_send(db, await waitlist.departures_with_list(db, id), Notify.of(state))
    # v3 C3 (R30): new upcoming rows in the editor email the open alerts once.
    new = await alerts.upcoming_ids(db, id) - before
    await alerts.send_for_new_dates(db, id, new, Notify.of(state))
    return out


def check_image_url(state: Any, url: str | None, *, leader: bool) -> None:
    """The routes' cover/photo URL check (only our own image store, never any URL)."""
    on_vercel = bool(os.environ.get("VERCEL"))
    if leader:
        admin_leaders.check_photo_url(url, state.settings, on_vercel=on_vercel)
    elif url is not None:
        check_cover_url(url, state.settings, on_vercel=on_vercel)


# --- coupons ------------------------------------------------------------------------------------


async def plan_coupon_create(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    payload = parse(CouponInput, args.get("input"), "the coupon")
    summary = f"Create coupon {payload.code.upper()}: {fields_text(dump(payload))}."
    return Plan(summary, {}, {"input": dump(payload)})


async def run_coupon_create(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    out = await admin_coupons.create_coupon(db, CouponInput.model_validate(args["input"]))
    return {"id": out.id, "code": out.code}


async def _coupon(db: AsyncSession, args: dict[str, Any]) -> dict[str, Any]:
    return dump(await admin_coupons.get_coupon(db, need(args, "id", "the coupon id")))


async def plan_coupon_update(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    current = await _coupon(db, args)
    payload = merged(CouponInput, current, args.get("input"))
    summary = (
        f"Update coupon {current['code']}: {changes_text(current, dump(payload), args['input'])}."
    )
    return Plan(summary, current, {"id": current["id"], "input": dump(payload)})


async def run_coupon_update(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    out = await admin_coupons.update_coupon(
        db, args["id"], CouponInput.model_validate(args["input"])
    )
    return {"id": out.id, "code": out.code}


def _active(args: dict[str, Any]) -> bool:
    active = args.get("active")
    if not isinstance(active, bool):
        raise ApiError("validation", "Pass active: true or false")
    return active


async def plan_coupon_active(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    current, active = await _coupon(db, args), _active(args)
    verb = "Turn on" if active else "Turn off"
    return Plan(
        f"{verb} coupon {current['code']} (active: {'yes' if active else 'no'}).",
        current,
        {"id": current["id"], "active": active},
    )


async def run_coupon_active(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    out = await admin_coupons.set_active(db, args["id"], args["active"])
    return {"id": out.id, "code": out.code, "active": args["active"]}


async def plan_coupon_delete(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    current = await _coupon(db, args)
    summary = f"Delete coupon {current['code']} permanently."
    return Plan(summary, current, {"id": current["id"]})


async def run_coupon_delete(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    await admin_coupons.delete_coupon(db, args["id"])
    return {"id": args["id"], "deleted": True}


# --- packages -----------------------------------------------------------------------------------


async def _package(db: AsyncSession, args: dict[str, Any]) -> dict[str, Any]:
    return dump(await admin_packages.get_package(db, need(args, "id", "the package id")))


def _pkg_name(p: dict[str, Any]) -> str:
    return f'"{p["name"]}" ({p["slug"]})'


async def plan_package_create(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    payload = parse(PackageInput, args.get("input"), "the package")
    summary = (
        f'Create a draft package "{payload.name}" ({payload.slug}); it stays a draft until you '
        f"publish it. {fields_text(dump(payload))}."
    )
    return Plan(summary, {}, {"input": dump(payload)})


async def run_package_create(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    out = await admin_packages.create_package(db, PackageInput.model_validate(args["input"]))
    return {"id": out.id, "slug": out.slug, "status": out.status.value}


async def plan_package_update(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    current = await _package(db, args)
    payload = merged(PackageInput, current, args.get("input"))
    what = changes_text(current, dump(payload), args["input"])
    summary = f"Update package {_pkg_name(current)}: {what}."
    return Plan(summary, current, {"id": current["id"], "input": dump(payload)})


async def run_package_update(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    payload = PackageInput.model_validate(args["input"])
    out = await package_update_and_alert(db, ctx.state, args["id"], payload)
    return {"id": out.id, "slug": out.slug, "status": out.status.value}


async def plan_package_status(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    current = await _package(db, args)
    try:
        status = PackageStatus(args.get("status"))
    except ValueError:
        raise ApiError("validation", "status must be draft or live") from None
    note = (
        " It goes on the public site and open new-date alerts for it are emailed."
        if status is PackageStatus.LIVE
        else " It leaves the public site, so no new bookings."
    )
    summary = f"Set package {_pkg_name(current)} to {status.value} (now {current['status']}).{note}"
    return Plan(summary, current, {"id": current["id"], "status": status.value})


async def run_package_status(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    status = PackageStatus(args["status"])
    out = await package_status_and_alert(db, ctx.state, args["id"], status)
    return {"id": out.id, "slug": out.slug, "status": out.status.value}


async def plan_package_duplicate(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> Plan:
    current = await _package(db, args)
    summary = f"Make a draft copy of package {_pkg_name(current)}."
    return Plan(summary, current, {"id": current["id"]})


async def run_package_duplicate(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    out = await admin_packages.duplicate_package(db, args["id"])
    return {"id": out.id, "slug": out.slug, "status": out.status.value}


async def plan_package_departure(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> Plan:
    current = await _package(db, args)
    payload = parse(NewDepartureInput, args.get("input"), "the departure")
    summary = (
        f"Add a departure to package {_pkg_name(current)}: {fields_text(dump(payload))}. "
        "Open new-date alerts for it are emailed."
    )
    return Plan(summary, current, {"id": current["id"], "input": dump(payload)})


async def run_package_departure(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    payload = NewDepartureInput.model_validate(args["input"])
    out = await departure_and_alert(db, ctx.state, args["id"], payload)
    return {"packageId": args["id"], "departureId": out.id}


async def plan_package_delete(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    current = await _package(db, args)
    return Plan(f"Delete package {_pkg_name(current)} permanently.", current, {"id": current["id"]})


async def run_package_delete(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    await admin_packages.delete_package(db, args["id"])
    return {"id": args["id"], "deleted": True}


# --- destinations -------------------------------------------------------------------------------


async def _destination(db: AsyncSession, args: dict[str, Any]) -> dict[str, Any]:
    return dump(
        await admin_destinations.get_destination(db, need(args, "id", "the destination id"))
    )


async def plan_destination_create(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> Plan:
    payload = parse(DestinationInput, args.get("input"), "the destination")
    check_image_url(ctx.state, payload.cover_url, leader=False)
    summary = f'Create destination "{payload.name}": {fields_text(dump(payload))}.'
    return Plan(summary, {}, {"input": dump(payload)})


async def run_destination_create(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    payload = DestinationInput.model_validate(args["input"])
    check_image_url(ctx.state, payload.cover_url, leader=False)
    out = await admin_destinations.create_destination(db, payload)
    return {"id": out.id, "slug": out.slug}


async def plan_destination_update(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> Plan:
    current = await _destination(db, args)
    payload = merged(DestinationInput, current, args.get("input"))
    check_image_url(ctx.state, payload.cover_url, leader=False)
    what = changes_text(current, dump(payload), args["input"])
    summary = f'Update destination "{current["name"]}": {what}.'
    return Plan(summary, current, {"id": current["id"], "input": dump(payload)})


async def run_destination_update(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    payload = DestinationInput.model_validate(args["input"])
    check_image_url(ctx.state, payload.cover_url, leader=False)
    out = await admin_destinations.update_destination(db, args["id"], payload)
    return {"id": out.id, "slug": out.slug}


async def plan_destination_delete(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> Plan:
    current = await _destination(db, args)
    summary = f'Delete destination "{current["name"]}" permanently.'
    return Plan(summary, current, {"id": current["id"]})


async def run_destination_delete(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    await admin_destinations.delete_destination(db, args["id"])
    return {"id": args["id"], "deleted": True}


# --- trip leaders -------------------------------------------------------------------------------


async def _leader(db: AsyncSession, args: dict[str, Any]) -> dict[str, Any]:
    return dump(await admin_leaders.get_leader(db, need(args, "id", "the leader id")))


async def plan_leader_create(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    payload = parse(LeaderInput, args.get("input"), "the trip leader")
    check_image_url(ctx.state, payload.photo_url, leader=True)
    summary = f'Add trip leader "{payload.name}": {fields_text(dump(payload))}.'
    return Plan(summary, {}, {"input": dump(payload)})


async def run_leader_create(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    payload = LeaderInput.model_validate(args["input"])
    check_image_url(ctx.state, payload.photo_url, leader=True)
    out = await admin_leaders.create_leader(db, payload)
    return {"id": out.id, "slug": out.slug}


async def plan_leader_update(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    current = await _leader(db, args)
    payload = merged(LeaderInput, current, args.get("input"))
    check_image_url(ctx.state, payload.photo_url, leader=True)
    what = changes_text(current, dump(payload), args["input"])
    summary = f'Update trip leader "{current["name"]}": {what}.'
    return Plan(summary, current, {"id": current["id"], "input": dump(payload)})


async def run_leader_update(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    payload = LeaderInput.model_validate(args["input"])
    check_image_url(ctx.state, payload.photo_url, leader=True)
    out = await admin_leaders.update_leader(db, args["id"], payload)
    return {"id": out.id, "slug": out.slug}


async def plan_leader_active(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    current, active = await _leader(db, args), _active(args)
    verb = "Show" if active else "Retire"
    summary = f'{verb} trip leader "{current["name"]}" ({"active" if active else "inactive"}).'
    return Plan(summary, current, {"id": current["id"], "active": active})


async def run_leader_active(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    out = await admin_leaders.set_active(db, args["id"], args["active"])
    return {"id": out.id, "slug": out.slug, "active": args["active"]}


async def plan_leader_delete(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
    current = await _leader(db, args)
    summary = f'Delete trip leader "{current["name"]}" permanently.'
    return Plan(summary, current, {"id": current["id"]})


async def run_leader_delete(
    db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx
) -> dict[str, Any]:
    await admin_leaders.delete_leader(db, args["id"])
    return {"id": args["id"], "deleted": True}


# --- reviews ------------------------------------------------------------------------------------


def _review_plan(publish: bool):  # noqa: ANN202 — a Planner
    async def plan(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> Plan:
        found = (
            await db.execute(
                select(Review, Package.name)
                .join(Package, Package.id == Review.package_id)
                .where(Review.id == need(args, "id", "the review id"))
            )
        ).first()
        if found is None:
            raise ApiError("not_found", "No such review")
        review, package = found
        now = ReviewState.of(review.approved, review.moderated_at).value
        verb = "Publish" if publish else "Hide"
        summary = (
            f"{verb} the {review.rating}-star review of {package} "
            f"({'on' if publish else 'from'} its page; now {now})."
        )
        return Plan(summary, {"state": now}, {"id": review.id})

    return plan


def _review_run(publish: bool):  # noqa: ANN202 — a Runner
    async def run(db: AsyncSession, user: User, args: dict[str, Any], ctx: Ctx) -> dict[str, Any]:
        out = await reviews.moderate(db, args["id"], publish=publish, by=user.id)
        return {"id": out.id, "state": out.state.value}

    return run


ACTIONS: dict[str, Action] = {
    "manageCoupon.create": Action(plan_coupon_create, run_coupon_create),
    "manageCoupon.update": Action(plan_coupon_update, run_coupon_update),
    "manageCoupon.setActive": Action(plan_coupon_active, run_coupon_active),
    "manageCoupon.delete": Action(plan_coupon_delete, run_coupon_delete),
    "managePackage.create": Action(plan_package_create, run_package_create),
    "managePackage.update": Action(plan_package_update, run_package_update),
    "managePackage.setStatus": Action(plan_package_status, run_package_status),
    "managePackage.duplicate": Action(plan_package_duplicate, run_package_duplicate),
    "managePackage.addDeparture": Action(plan_package_departure, run_package_departure),
    "managePackage.delete": Action(plan_package_delete, run_package_delete),
    "manageDestination.create": Action(plan_destination_create, run_destination_create),
    "manageDestination.update": Action(plan_destination_update, run_destination_update),
    "manageDestination.delete": Action(plan_destination_delete, run_destination_delete),
    "manageLeader.create": Action(plan_leader_create, run_leader_create),
    "manageLeader.update": Action(plan_leader_update, run_leader_update),
    "manageLeader.setActive": Action(plan_leader_active, run_leader_active),
    "manageLeader.delete": Action(plan_leader_delete, run_leader_delete),
    "manageReview.publish": Action(_review_plan(True), _review_run(True)),
    "manageReview.hide": Action(_review_plan(False), _review_run(False)),
}
