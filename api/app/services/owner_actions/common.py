"""Helpers every owner action shares: argument checks, partial updates, plain summaries."""

import datetime as dt
from typing import Any

from pydantic import BaseModel, ValidationError

from app.errors import ApiError
from app.services.account_actions import day, rs
from app.services.assistant_enquiry import plain_text

__all__ = [
    "day",
    "rs",
    "need",
    "parse",
    "merged",
    "changes_text",
    "dump",
    "fields_text",
    "show",
    "text",
]


def need(args: dict[str, Any], key: str, what: str | None = None) -> str:
    value = args.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ApiError("validation", f"Pass {what or key}", field_errors={key: "Required"})
    return value.strip()


def parse[M: BaseModel](model: type[M], data: Any, what: str = "the details") -> M:
    """`data` as `model`, the site's own validation; errors in the site's words."""
    try:
        return model.model_validate(data if isinstance(data, dict) else {})
    except ValidationError as exc:
        fields = {".".join(str(p) for p in e["loc"]) or "body": e["msg"] for e in exc.errors()}
        raise ApiError("validation", f"Check {what}", field_errors=fields) from None


def dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True)


def merged[M: BaseModel](model: type[M], current: dict[str, Any], changes: Any) -> M:
    """An update: the current values (the admin read model, by alias) with `changes` on top,
    validated as the site's input model. Fields the input doesn't take are ignored."""
    if not isinstance(changes, dict) or not changes:
        raise ApiError("validation", "Pass input: the fields to change")
    names = {f.alias or n for n, f in model.model_fields.items()}
    unknown = sorted(set(changes) - names)
    if unknown:
        raise ApiError("validation", f"These fields can't be set: {', '.join(unknown)}")
    base = {k: v for k, v in current.items() if k in names}
    return parse(model, {**base, **changes})


def text(value: str) -> str:
    """Free text for a summary, whole: never cut (review v4 H1); only spacing is evened out."""
    return plain_text(value, 10**9)


def show(key: str, value: Any) -> str:
    """One value as a summary shows it, in full: rupees for `*Paise`, days for dates, lists
    item by item."""
    if value is None or value == "" or value == [] or value == {}:
        return "(none)"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int) and key.endswith("Paise"):
        return rs(value)
    if isinstance(value, str):
        try:
            return day(dt.date.fromisoformat(value)) if len(value) == 10 else f'"{text(value)}"'
        except ValueError:
            return f'"{text(value)}"'
    if isinstance(value, dict):
        return "{" + fields_text(value, empty=True) + "}"
    if isinstance(value, list):
        return "[" + "; ".join(show(key, v) for v in value) + "]"
    return str(value)


def fields_text(values: dict[str, Any], *, empty: bool = False) -> str:
    """`key: value` for every field (a create shows all of what it will save)."""
    shown = (f"{k}: {show(k, v)}" for k, v in values.items() if empty or show(k, v) != "(none)")
    return ", ".join(shown)


def _item(value: Any, i: int) -> str:
    """A list item's name in a change: its date, name or title, else its position."""
    if isinstance(value, dict):
        for k in ("date", "name", "title", "question", "day"):
            if value.get(k) not in (None, ""):
                return show(k, value[k])
    return f"#{i + 1}"


def _diff(path: str, key: str, old: Any, new: Any, out: list[str]) -> None:
    if old == new:
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for k in new:
            _diff(f"{path} {k}", k, old.get(k), new[k], out)
    elif isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        for i, (o, n) in enumerate(zip(old, new, strict=True)):
            _diff(f"{path} {_item(n, i)}", key, o, n, out)
    elif show(key, old) != show(key, new):  # None and [] are both "(none)": no change
        out.append(f"{path}: {show(key, old)} -> {show(key, new)}")


def changes_text(before: dict[str, Any], after: dict[str, Any], sent: dict[str, Any]) -> str:
    """`field: old -> new` for every field the save changes, every value in full and lists item
    by item (review v4 H1: nothing that runs is left out of the summary)."""
    parts: list[str] = []
    # what was sent first, then anything else the save would change (the site's validation
    # may reorder a list, say): every change is shown, asked for or not
    for key in [*sent, *(k for k in after if k not in sent)]:
        _diff(key, key, before.get(key), after.get(key), parts)
    return "; ".join(parts) or "nothing (the values are the same)"
