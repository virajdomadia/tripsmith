"""MCP 4.3: every owner action an assistant can preview, keyed `"<tool>.<action>"`.

`CONFIRMABLE` are approved in the assistant with `confirmAction`; `MONEY` only on the admin
site's approval page (spec "Two approval levels"). `LINKS` are things MCP never does (file
uploads, traveller names and ages): they answer with the admin page that does them.
"""

from collections.abc import Callable

from app.services.mcp_actions import MONEY
from app.services.owner_actions import bookings, catalogue, enquiries
from app.services.pending_actions import Action

ACTIONS: dict[str, Action] = {**bookings.ACTIONS, **enquiries.ACTIONS, **catalogue.ACTIONS}
CONFIRMABLE: dict[str, Action] = {k: a for k, a in ACTIONS.items() if k not in MONEY}
ON_SITE: dict[str, Action] = {k: a for k, a in ACTIONS.items() if k in MONEY}

# "<tool>.<action>" → the admin path for it, from the call's arguments
LINKS: dict[str, Callable[[dict[str, str]], str]] = {
    "manageBooking.editTravellers": lambda a: f"/admin/bookings/{a.get('ref', '')}",
    "managePackage.imagesLink": lambda a: f"/admin/packages/{a.get('id', '')}",
    "manageDestination.coverLink": lambda a: f"/admin/destinations/{a.get('id', '')}",
    "manageLeader.photoLink": lambda a: f"/admin/leaders/{a.get('id', '')}",
}

if not MONEY <= ACTIONS.keys():  # a renamed money action must never fall into CONFIRMABLE
    raise RuntimeError(f"money actions missing: {sorted(MONEY - ACTIONS.keys())}")
