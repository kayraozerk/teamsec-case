"""Page number pagination for the list endpoints (plan §7.3, K30).

NEDEN not DRF's PageNumberPagination: the contract fixes the body (`count`, `page`,
`page_size`, `next` as a relative path) and these few lines are easier to read than the
overrides needed to get it.
"""

from adapter.tenancy import InvalidRequest

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
# NEDEN a digit limit: a huge number would overflow PostgreSQL's OFFSET (bigint) -> 500.
MAX_DIGITS = 9


def _positive_int(request, name: str, default: int) -> int:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    # NEDEN stricter than int(): int() also accepts " 5", "+5" and "1_0".
    if not (raw.isascii() and raw.isdigit() and len(raw) <= MAX_DIGITS and int(raw) > 0):
        raise InvalidRequest(f"{name} must be a positive integer")
    return int(raw)


def page_params(request) -> tuple[int, int]:
    page = _positive_int(request, "page", 1)
    # NEDEN capped, not rejected: the client still gets data and sees the real `page_size`.
    size = min(_positive_int(request, "page_size", DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE)
    return page, size


def _next_link(request, page: int) -> str:
    query = request.query_params.copy()
    query["page"] = str(page + 1)
    return f"{request.path}?{query.urlencode()}"


def paginate(request, queryset) -> tuple[dict, list]:
    """(pagination part of the body, rows of the requested page). `queryset` must be ordered.

    A page past the end is an empty page, not an error.
    """
    page, size = page_params(request)
    count = queryset.count()
    rows = list(queryset[(page - 1) * size : page * size])
    link = _next_link(request, page) if page * size < count else None
    return {"count": count, "page": page, "page_size": size, "next": link}, rows
