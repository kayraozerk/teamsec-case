"""Query parameter whitelist (plan §7.3): anything not listed here is a 400."""

from adapter.tenancy import InvalidRequest

PAGE_PARAMS = ("page", "page_size")
MAX_TEXT_LENGTH = 64  # the longest id the contract allows (rule V002), so nothing longer can match

# resource -> {query parameter: (model column or lookup, allowed values or None for any text)}
ALLOWED_FILTERS = {
    "loans": {
        "loan_account_number": ("loan_account_number", None),
        # NEDEN contains, ignoring case: people type the part of the number they remember.
        "search": ("loan_account_number__icontains", None),
        "status": ("loan_status", ("ACTIVE", "CLOSED")),
    },
    "installments": {
        "loan_account_number": ("loan_account_number", None),
        "status": ("installment_status", ("OPEN", "PAID")),
    },
}


def check_params(request, allowed) -> None:
    """NEDEN reject instead of ignore: a typo such as `?staus=PAID` would otherwise return
    unfiltered data that the client believes is filtered."""
    params = request.query_params
    # NEDEN `tenant_id` is always accepted: it is checked (403) by tenant_from_request.
    unknown = sorted(set(params) - set(allowed) - {"tenant_id"})
    if unknown:
        raise InvalidRequest(f"unknown parameter: {', '.join(unknown)}")
    for name in params:
        # NEDEN one value per name: `.get()` would silently pick the last one.
        if len(params.getlist(name)) > 1:
            raise InvalidRequest(f"parameter given more than once: {name}")
        # NEDEN NUL: PostgreSQL text cannot hold it, the query would end in a 500.
        if "\x00" in params[name]:
            raise InvalidRequest(f"invalid character in parameter: {name}")


def filter_conditions(request, resource: str) -> dict:
    """The whitelisted filters of this request as ORM keyword arguments."""
    conditions = {}
    for name, (column, choices) in ALLOWED_FILTERS[resource].items():
        value = request.query_params.get(name)
        if value is None:
            continue
        if not value:
            raise InvalidRequest(f"{name} must not be empty")
        if choices and value not in choices:
            raise InvalidRequest(f"{name} must be one of {', '.join(choices)}")
        if len(value) > MAX_TEXT_LENGTH:
            raise InvalidRequest(f"{name} must not be longer than {MAX_TEXT_LENGTH} characters")
        conditions[column] = value
    return conditions
