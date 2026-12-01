"""Helpers every owner action shares: argument checks, partial updates, plain summaries."""

from typing import Any

from pydantic import BaseModel, ValidationError

from app.errors import ApiError
from app.services.account_actions import day, rs

__all__ = ["day", "rs", "need", "parse", "merged", "changes_text", "dump"]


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


def _short(value: Any) -> str:
    text = value if isinstance(value, str) else str(value)
    text = " ".join(text.split())
    return text if len(text) <= 60 else text[:57] + "..."


def changes_text(before: dict[str, Any], after: dict[str, Any], sent: dict[str, Any]) -> str:
    """`field: old -> new` for each field the owner sent that changes; lists and objects by
    name only."""
    parts = []
    for key in sent:
        new, old = after.get(key), before.get(key)
        if old == new:
            continue
        if isinstance(new, dict | list) or isinstance(old, dict | list):
            parts.append(f"{key} (changed)")
        else:
            parts.append(f'{key}: "{_short(old)}" -> "{_short(new)}"')
    return "; ".join(parts) or "nothing (the values are the same)"
