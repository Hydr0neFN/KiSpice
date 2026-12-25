"""What the server and the features share: the fields of a request, and the answers that are not JSON."""

from __future__ import annotations

import math
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from .expr import number
from .session import Session

Query = Dict[str, List[str]]
Answer = Callable[[Session, "re.Match[str]", Query, Any], Any]  # session, match of the path, query, body
Route = Tuple[str, str, Answer]  # method, pattern of the path, function


class Problem(Exception):
    """An answer with an error status."""

    def __init__(self, status: int, text: str, **more: Any):
        super().__init__(text)
        self.status, self.more = status, more


class Raw:
    """An answer that is not JSON."""

    def __init__(self, data: bytes, kind: str, name: str = ""):
        self.data, self.kind, self.name = data, kind, name


def one(query: Query, name: str, default: Any = None) -> Any:
    return query[name][0] if query.get(name) else default


def number_of(query: Query, name: str) -> Optional[float]:
    text = one(query, name)
    if text in (None, ""):
        return None
    try:
        value = float(text)
    except ValueError:
        raise Problem(400, "%s must be a number" % name) from None
    if not math.isfinite(value):
        raise Problem(400, "%s must be a finite number" % name)
    return value


def need(body: Any, *names: str) -> List[Any]:
    """Return the named fields of a request. Raise a clear error when one is missing."""
    if not isinstance(body, dict):
        raise Problem(400, "the request needs a JSON object")
    missing = [n for n in names if n not in body]
    if missing:
        raise Problem(400, "the request has no %s" % ", ".join(missing))
    return [body[n] for n in names]


def as_object(body: Any) -> Dict[str, Any]:
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise Problem(400, "the request needs a JSON object")
    return body


def as_list(value: Any, name: str) -> List[Any]:
    if not isinstance(value, list):
        raise Problem(400, "%s must be a list" % name)
    return value


def analysis_in(body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    value = body.get("analysis")
    if value is not None and not isinstance(value, dict):
        raise Problem(400, "analysis must be an object")
    return value


def integer(body: Dict[str, Any], name: str, default: int) -> int:
    value = body.get(name)
    if value in (None, ""):
        return default
    try:
        if isinstance(value, bool):
            raise ValueError()
        return int(value)
    except (ValueError, TypeError, OverflowError):
        raise Problem(400, "%s must be an integer" % name) from None


def real(body: Dict[str, Any], name: str, default: Optional[float] = None) -> Optional[float]:
    value = body.get(name)
    return default if value in (None, "") else number(value)
