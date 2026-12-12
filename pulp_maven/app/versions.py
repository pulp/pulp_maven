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

# Maven version-order qualifier ranks (older -> newer); "" is the release (no qualifier).
# See https://maven.apache.org/pom.html#version-order-specification
_MAVEN_QUALIFIER_RANKS = {
    "alpha": 0,
    "a": 0,
    "beta": 1,
    "b": 1,
    "milestone": 2,
    "m": 2,
    "rc": 3,
    "cr": 3,
    "snapshot": 4,
    "": 5,
    "ga": 5,
    "final": 5,
    "release": 5,
    "sp": 6,
}
# Unknown qualifiers sort after all known ones, lexically among themselves.
_MAVEN_UNKNOWN_RANK = 7
_MAVEN_TOKEN_RE = re.compile(r"\d+|[a-z]+")


def _maven_qualifier_rank(token):
    rank = _MAVEN_QUALIFIER_RANKS.get(token)
    if rank is None:
        return (_MAVEN_UNKNOWN_RANK, token)
    return (rank, "")


def _maven_version_items(version):
    """Split a Maven version into typed items: ``("int", n)`` or ``("str", qualifier)``.

    Separators (``.`` and ``-``) and digit/letter transitions both start a new item, so
    ``1.0-rc1`` becomes ``[("int", 1), ("int", 0), ("str", "rc"), ("int", 1)]``.
    """
    items = []
    for part in re.split(r"[.\-]", (version or "").lower()):
        for token in _MAVEN_TOKEN_RE.findall(part):
            if token.isdigit():
                items.append(("int", int(token)))
            else:
                items.append(("str", token))
    return items


def _maven_item_key(item):
    # At a given position a qualifier (type 0) is older than a number (type 1).
    kind, value = item
    if kind == "int":
        return (1, value, (0, ""))
    return (0, 0, _maven_qualifier_rank(value))


def _maven_pad(kind):
    # The implied item when one version is shorter than the other: a missing number is 0,
    # a missing qualifier is the release (""), so "1.0" > "1.0-RC1" and "1" == "1.0".
    return ("int", 0) if kind == "int" else ("str", "")


def compare_maven_versions(left, right):
    """Compare two Maven version strings per the Maven version-order specification.

    Returns -1, 0 or 1. Unlike a plain string sort, numeric segments compare as integers
    (``1.10.0`` > ``1.9.0``) and pre-release qualifiers sort below the release
    (``2.0-RC1`` < ``2.0``, ``1.0-SNAPSHOT`` < ``1.0``). See pulp/pulp_maven#597.
    """
    left_items = _maven_version_items(left)
    right_items = _maven_version_items(right)
    for i in range(max(len(left_items), len(right_items))):
        a = left_items[i] if i < len(left_items) else _maven_pad(right_items[i][0])
        b = right_items[i] if i < len(right_items) else _maven_pad(left_items[i][0])
        key_a, key_b = _maven_item_key(a), _maven_item_key(b)
        if key_a < key_b:
            return -1
        if key_a > key_b:
            return 1
    return 0


# Usable as ``sorted(versions, key=maven_version_key)``.
maven_version_key = functools.cmp_to_key(compare_maven_versions)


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


def version_sort_key(version):
    """Order Maven-like versions with numeric tokens compared as integers."""
    if not version:
        return ()
    key = []
    for token in re.split(r"([.-])", version):
        if token.isdigit():
            key.append((0, int(token)))
        else:
            key.append((1, token))
    return tuple(key)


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
