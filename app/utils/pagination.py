"""Shared bounds for list endpoints (REST and GraphQL)."""

# Largest offset a list accepts. Far past any real page, and small enough
# that the database never sees an out-of-range integer.
MAX_LIST_OFFSET = 2_147_483_647
MAX_GRAPHQL_LIMIT = 200


def clamp_limit(limit: int, maximum: int = MAX_GRAPHQL_LIMIT) -> int:
    """Clamp a requested page size to 1..maximum."""
    return max(1, min(int(limit), maximum))


def clamp_offset(offset: int) -> int:
    """Clamp a requested offset to 0..MAX_LIST_OFFSET."""
    return max(0, min(int(offset), MAX_LIST_OFFSET))
