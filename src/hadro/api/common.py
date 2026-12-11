"""Helpers shared by the S3 and GCS front-ends: byte ranges and listing pages."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from ..storage import ObjectInfo

_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def parse_range(
    header: str | None, size: int, invalid: Callable[[int], Exception]
) -> tuple[int, int] | None:
    """Return an inclusive (start, end) range, or None to send the whole object.

    ``invalid(size)`` builds the exception raised for an unsatisfiable range.
    """
    if not header:
        return None
    match = _RANGE.match(header.strip())
    if match is None:
        return None  # like S3 and GCS, ignore malformed and multi-range headers
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:  # suffix range: the last N bytes
        length = int(last)
        if length == 0:
            raise invalid(size)
        return max(size - length, 0), size - 1
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    if start >= size or (last and int(last) < start):
        raise invalid(size)
    return start, end


@dataclass
class Page:
    contents: list[ObjectInfo] = field(default_factory=list)
    prefixes: list[str] = field(default_factory=list)
    truncated: bool = False
    last: str | None = None  # the last key or prefix returned; the next page starts after it


def paginate(
    objects: Iterable[ObjectInfo],
    prefix: str,
    delimiter: str,
    pivot: str,
    limit: int,
    include_trailing: bool = False,
) -> Page:
    """Group sorted ``objects`` into one page of keys and common prefixes.

    Keys at or before ``pivot`` are skipped, keys under a ``delimiter`` after
    ``prefix`` are rolled up into common prefixes, and keys and prefixes together
    are capped at ``limit``. With ``include_trailing``, an object whose key is
    itself a common prefix (a GCS folder placeholder such as ``b/``) is returned
    as well as the prefix.

    Iterating ``objects`` may raise ``KeyError`` for a missing bucket; it is not caught.
    """
    page = Page()
    for obj in objects:
        key = obj.key
        if pivot and key <= pivot:
            continue
        common = None
        if delimiter:
            index = key.find(delimiter, len(prefix))
            if index >= 0:
                common = key[: index + len(delimiter)]
                if common == page.last or (pivot and common == pivot):
                    continue  # already reported this prefix
        if len(page.contents) + len(page.prefixes) >= limit:
            page.truncated = True
            break
        if common is not None:
            page.prefixes.append(common)
            if include_trailing and key == common:
                page.contents.append(obj)
            page.last = common
        else:
            page.contents.append(obj)
            page.last = key
    return page
