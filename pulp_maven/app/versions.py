"""Rebuild-suffix helpers and catalog query parsing (no Django models).

CI unit tests use ``pytest -p no:pulpcore``. Import this module, not ``catalog``:
``catalog`` pulls in Django models and fails collection with AppRegistryNotReady.
"""

import functools
import re

# Trailing last-segment ".letters-..." is a rebuild/release qualifier (not hard-coded to "rhlw").
# 5.3.17.rhlw-00001 and 5.3.17.rhlw-00001-n0001 both strip to 5.3.17.
BUILD_SUFFIX_PATTERN = r"\.[a-zA-Z]+-[^.]+$"
BUILD_SUFFIX_RE = re.compile(BUILD_SUFFIX_PATTERN)

PACKAGE_INDEX_ORDERING_FIELDS = frozenset({"group_id", "artifact_id", "last_updated"})
DEFAULT_PACKAGE_INDEX_ORDERING = ("group_id", "artifact_id")


def strip_build_suffix(version):
    """Return ``version`` with a trailing rebuild suffix removed, else unchanged."""
    if not version:
        return version
    return BUILD_SUFFIX_RE.sub("", version)


def rebuild_release(version):
    """Return the rebuild qualifier without the leading dot, or an empty string."""
    if not version:
        return ""
    base = strip_build_suffix(version)
    if version == base:
        return ""
    if version.startswith(base + "."):
        return version[len(base) + 1 :]
    return ""


# Maven ComparableVersion (maven-artifact 3.8.8+/3.9, including MNG-7644), see
# https://maven.apache.org/pom.html#version-order-specification
# Parsed items are int (number), str (qualifier rank) or list (``-`` / digit-letter sublist).
_QUALIFIERS = ("alpha", "beta", "milestone", "rc", "snapshot", "", "sp")
_QUALIFIER_ALIASES = {"ga": "", "final": "", "release": "", "cr": "rc"}
_SHORT_QUALIFIERS = {"a": "alpha", "b": "beta", "m": "milestone"}
_RELEASE_RANK = str(_QUALIFIERS.index(""))


def _qualifier_rank(value, followed_by_digit):
    if followed_by_digit and value in _SHORT_QUALIFIERS:
        value = _SHORT_QUALIFIERS[value]
    value = _QUALIFIER_ALIASES.get(value, value)
    if value in _QUALIFIERS:
        return str(_QUALIFIERS.index(value))
    # Unknown qualifiers sort after all known ones, lexically.
    return f"{len(_QUALIFIERS)}-{value}"


def _is_null(item):
    return item == 0 or item == _RELEASE_RANK or item == []


def _normalize(items):
    """Drop trailing null items (0, "", ga, final, ...), looking past nested lists."""
    for i in range(len(items) - 1, -1, -1):
        if _is_null(items[i]):
            del items[i]
        elif not isinstance(items[i], list):
            break


def _parse_version(version):
    root = items = []
    stack = [root]
    is_digit = False
    start = 0

    def token_item(token, digit):
        return int(token) if digit else _qualifier_rank(token, False)

    def open_sublist():
        nonlocal items
        sub = []
        items.append(sub)
        stack.append(sub)
        items = sub

    for i, c in enumerate(version):
        if c in ".-":
            items.append(0 if i == start else token_item(version[start:i], is_digit))
            start = i + 1
            if c == "-":
                open_sublist()
        elif c in "0123456789":
            if not is_digit and i > start:
                if items:  # MNG-7644: treat ".X" as "-X" for any string qualifier X
                    open_sublist()
                items.append(_qualifier_rank(version[start:i], True))
                start = i
                open_sublist()
            is_digit = True
        else:
            if is_digit and i > start:
                items.append(int(version[start:i]))
                start = i
                open_sublist()
            is_digit = False
    if len(version) > start:
        if not is_digit and items:  # MNG-7644, as above
            open_sublist()
        items.append(token_item(version[start:], is_digit))
    for sub in reversed(stack):
        _normalize(sub)
    return root


def _compare(left, right):
    """Maven Item.compareTo; ``right`` may be None (missing, padded item)."""
    if isinstance(left, int):
        if right is None:
            return 0 if left == 0 else 1
        if isinstance(right, int):
            return (left > right) - (left < right)
        return 1  # number > qualifier, number > sublist ("1.1" > "1-sp", "1.1" > "1-1")
    if isinstance(left, str):
        if right is None:
            right = _RELEASE_RANK
        if isinstance(right, str):
            return (left > right) - (left < right)
        return -1  # qualifier < number, qualifier < sublist
    # left is a list
    if right is None:
        for item in left:
            result = _compare(item, None)
            if result:
                return result
        return 0
    if isinstance(right, int):
        return -1
    if isinstance(right, str):
        return 1
    for i in range(max(len(left), len(right))):
        lhs = left[i] if i < len(left) else None
        rhs = right[i] if i < len(right) else None
        result = -_compare(rhs, lhs) if lhs is None else _compare(lhs, rhs)
        if result:
            return result
    return 0


@functools.total_ordering
class ComparableVersion:
    """A Maven version ordered per the Maven version order specification."""

    def __init__(self, version):
        self.version = version or ""
        self._items = _parse_version(self.version.lower())

    def __eq__(self, other):
        return _compare(self._items, other._items) == 0

    def __lt__(self, other):
        return _compare(self._items, other._items) < 0

    __hash__ = None

    def __repr__(self):
        return f"ComparableVersion({self.version!r})"


def version_sort_key(version):
    """Sort key ordering versions per Maven; the raw string breaks ties (``1`` vs ``1.0``)."""
    return ComparableVersion(version), version or ""


def parse_package_search(search):
    """Parse the catalog ``search`` query value.

    Returns ``None`` when the parameter should not filter. Otherwise:

    * ``("or", term)`` — no ``:``; ``group_id`` or ``artifact_id`` contains ``term``
    * ``("and", group_term, artifact_term)`` — split on ``:``. Empty terms mean that
      side is unconstrained. A third segment (Maven version) is ignored.

    ``:`` and whitespace-only values are a no-op. Parts are stripped.
    """
    if search is None:
        return None
    term = str(search).strip()
    if not term or term == ":":
        return None
    if ":" not in term:
        return ("or", term)
    parts = term.split(":", 2)
    group_term = parts[0].strip()
    artifact_term = parts[1].strip() if len(parts) > 1 else ""
    if not group_term and not artifact_term:
        return None
    return ("and", group_term, artifact_term)


def normalize_package_index_ordering(raw_values):
    """Turn ``ordering`` query values into ``order_by`` arguments.

    ``group_id`` without ``artifact_id`` implies the same-direction ``artifact_id``
    so package-name sort is ``ORDER BY group_id, artifact_id``. Unknown fields
    raise ``ValueError``.
    """
    fields = []
    for item in raw_values:
        if not item:
            continue
        for part in str(item).split(","):
            part = part.strip()
            if part:
                fields.append(part)

    if not fields:
        return list(DEFAULT_PACKAGE_INDEX_ORDERING)

    normalized = []
    seen = set()
    for field in fields:
        descending = field.startswith("-")
        name = field[1:] if descending else field
        if name not in PACKAGE_INDEX_ORDERING_FIELDS:
            raise ValueError(f"Unknown ordering field: '{name}'.")
        if name in seen:
            continue
        seen.add(name)
        normalized.append(f"-{name}" if descending else name)

    names = [term[1:] if term.startswith("-") else term for term in normalized]
    if "group_id" in names and "artifact_id" not in names:
        group_term = next(term for term in normalized if term.lstrip("-") == "group_id")
        artifact_term = "-artifact_id" if group_term.startswith("-") else "artifact_id"
        normalized.insert(normalized.index(group_term) + 1, artifact_term)

    have = {term.lstrip("-") for term in normalized}
    if "group_id" not in have:
        normalized.append("group_id")
    if "artifact_id" not in have:
        normalized.append("artifact_id")
    return normalized
