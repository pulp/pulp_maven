import pytest

from pulp_maven.app.versions import (
    ComparableVersion,
    normalize_package_index_ordering,
    parse_package_search,
    rebuild_release,
    strip_build_suffix,
    version_sort_key,
)


@pytest.mark.parametrize(
    "version,expected",
    [
        ("5.3.18", "5.3.18"),
        ("5.3.18.rhlw-00003", "5.3.18"),
        ("5.3.17.rhlw-00001", "5.3.17"),
        ("5.3.17.rhlw-00001-n0001", "5.3.17"),
        ("5.3.18.lw-1", "5.3.18"),
        ("0.1.rhlw-00003", "0.1"),
        ("5.3.18.anything", "5.3.18.anything"),
        ("5.3.18-anything", "5.3.18-anything"),
        ("4.3.0-redhat-1", "4.3.0-redhat-1"),
        ("5.3.180", "5.3.180"),
        ("1.0.rhlw-00003.extra", "1.0.rhlw-00003.extra"),
        ("1.0.0.abc-1", "1.0.0"),
        ("1.0.0.ABC-99", "1.0.0"),
        ("1.0.foo-bar", "1.0"),
        ("1.0.rhlw-", "1.0.rhlw-"),
        ("", ""),
        (None, None),
    ],
)
def test_strip_build_suffix(version, expected):
    assert strip_build_suffix(version) == expected


@pytest.mark.parametrize(
    "version,expected",
    [
        ("5.3.18", ""),
        ("5.3.18.rhlw-00003", "rhlw-00003"),
        ("5.3.17.rhlw-00001", "rhlw-00001"),
        ("5.3.17.rhlw-00001-n0001", "rhlw-00001-n0001"),
        ("5.3.18.lw-1", "lw-1"),
        ("0.1.rhlw-00003", "rhlw-00003"),
        ("5.3.18.anything", ""),
        ("5.3.18-anything", ""),
        ("4.3.0-redhat-1", ""),
        ("5.3.180", ""),
        ("1.0.rhlw-00003.extra", ""),
        ("1.0.foo-bar", "foo-bar"),
        ("1.0.rhlw-", ""),
        ("", ""),
        (None, ""),
    ],
)
def test_rebuild_release(version, expected):
    assert rebuild_release(version) == expected


@pytest.mark.parametrize(
    "versions,expected",
    [
        # Lexical sort would put 1.10 before 1.2 and 1.9.
        (["1.10", "1.9", "1.2"], ["1.2", "1.9", "1.10"]),
        # Lexical sort would put 5.3.18 before 5.3.9 ('1' < '9').
        (["5.3.18", "5.3.9", "5.3.180"], ["5.3.9", "5.3.18", "5.3.180"]),
        (["5.3.180", "1.0.0", "5.3.18"], ["1.0.0", "5.3.18", "5.3.180"]),
        ([], []),
        ([""], [""]),
    ],
)
def test_version_sort_key_orders_numeric_tokens(versions, expected):
    assert sorted(versions, key=version_sort_key) == expected


def test_version_sort_key_newest_first():
    """Catalog versions / latest_releases use this key with reverse=True."""
    assert sorted(["1.10", "1.9", "1.2"], key=version_sort_key, reverse=True) == [
        "1.10",
        "1.9",
        "1.2",
    ]


def test_version_sort_key_empty_and_none():
    assert sorted(["1.0", None, ""], key=version_sort_key) == [None, "", "1.0"]


@pytest.mark.parametrize(
    "versions,expected",
    [
        # Issue #597 table.
        (["1.10.0", "1.2.0", "1.9.0"], ["1.2.0", "1.9.0", "1.10.0"]),
        (["2.0", "2.0-RC1"], ["2.0-RC1", "2.0"]),
        (["1.0", "1.0-SNAPSHOT"], ["1.0-SNAPSHOT", "1.0"]),
        # Maven qualifier order; unknown qualifiers sort after "sp", lexically.
        (
            ["1-xyz", "1-abc", "1-sp", "1", "1-snapshot", "1-rc", "1-milestone", "1-beta"]
            + ["1-alpha"],
            ["1-alpha", "1-beta", "1-milestone", "1-rc", "1-snapshot", "1", "1-sp"]
            + ["1-abc", "1-xyz"],
        ),
        (["1.0", "1.0-alpha1", "1.0-beta-2"], ["1.0-alpha1", "1.0-beta-2", "1.0"]),
        (["1-foo10", "1-foo2"], ["1-foo2", "1-foo10"]),
        # Maven spec: "1-1" < "1.1"; "1-sp" < "1-1".
        (["1.1", "1-1", "1-sp"], ["1-sp", "1-1", "1.1"]),
        (["1.0.0.rhlw-00003", "1.0.0"], ["1.0.0", "1.0.0.rhlw-00003"]),
    ],
)
def test_version_sort_key_follows_maven_order(versions, expected):
    assert sorted(versions, key=version_sort_key) == expected


@pytest.mark.parametrize(
    "left,right",
    [
        ("1", "1.0"),
        ("1", "1.0.0"),
        ("1", "1-ga"),
        ("1", "1-final"),
        ("1", "1-release"),
        ("1", "1.0-0"),
        ("1-cr", "1-rc"),
        ("1-a1", "1-alpha-1"),
        ("1-b2", "1-beta-2"),
        ("1-m3", "1-milestone-3"),
        ("1.0-RC1", "1.0-rc1"),
    ],
)
def test_comparable_version_equivalents(left, right):
    assert ComparableVersion(left) == ComparableVersion(right)


def test_version_sort_key_is_deterministic_for_equal_versions():
    assert sorted(["1.0", "1"], key=version_sort_key) == ["1", "1.0"]
    assert sorted(["1", "1.0"], key=version_sort_key) == ["1", "1.0"]


@pytest.mark.parametrize(
    "raw,expected",
    [
        ([], ["group_id", "artifact_id"]),
        ([""], ["group_id", "artifact_id"]),
        (["group_id"], ["group_id", "artifact_id"]),
        (["group_id,artifact_id"], ["group_id", "artifact_id"]),
        (["-group_id"], ["-group_id", "-artifact_id"]),
        (["last_updated"], ["last_updated", "group_id", "artifact_id"]),
        (["-last_updated"], ["-last_updated", "group_id", "artifact_id"]),
        (["-last_updated", "artifact_id"], ["-last_updated", "artifact_id", "group_id"]),
        (["artifact_id"], ["artifact_id", "group_id"]),
    ],
)
def test_normalize_package_index_ordering(raw, expected):
    assert normalize_package_index_ordering(raw) == expected


def test_normalize_package_index_ordering_rejects_unknown():
    with pytest.raises(ValueError, match="Unknown ordering field"):
        normalize_package_index_ordering(["name"])


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ("", None),
        ("   ", None),
        (":", None),
        (" : ", None),
        ("::", None),
        ("oo", ("or", "oo")),
        ("  ba  ", ("or", "ba")),
        ("junit", ("or", "junit")),
        ("foo:junit", ("and", "foo", "junit")),
        ("foo : junit", ("and", "foo", "junit")),
        ("FOO:JUNIT", ("and", "FOO", "JUNIT")),
        ("foo:", ("and", "foo", "")),
        (":junit", ("and", "", "junit")),
        (" :junit", ("and", "", "junit")),
        ("foo.bar:bar-junit:1.2.3", ("and", "foo.bar", "bar-junit")),
        ("foo::1.0", ("and", "foo", "")),
    ],
)
def test_parse_package_search(raw, expected):
    assert parse_package_search(raw) == expected


def test_version_sort_key_treats_non_ascii_digits_as_qualifiers():
    # "²".isdigit() is True but int("²") raises; must not break metadata generation.
    assert sorted(["1.²", "1.1"], key=version_sort_key) == ["1.²", "1.1"]


_MNG_7644_QUALIFIERS = ["abc", "alpha", "a", "beta", "b", "def", "milestone", "m", "RC"]


@pytest.mark.parametrize("x", _MNG_7644_QUALIFIERS)
def test_dot_qualifier_compares_like_hyphen_qualifier(x):
    """MNG-7644 (Maven 3.8.8+/3.9): treat ``.X`` as ``-X`` for any string qualifier X."""
    assert ComparableVersion(f"1.0.0.{x}1") < ComparableVersion(f"1.0.0-{x}2")
    assert ComparableVersion(f"2-{x}") == ComparableVersion(f"2.0.{x}")
    assert ComparableVersion(f"2-{x}") == ComparableVersion(f"2.0.0.{x}")
    assert ComparableVersion(f"2.0.{x}") == ComparableVersion(f"2.0.0.{x}")


def test_dot_qualifier_ordering_from_maven_docs():
    versions = ["1.0.1", "1.0-RC3", "1.0.RC2"]
    assert sorted(versions, key=version_sort_key) == ["1.0.RC2", "1.0-RC3", "1.0.1"]


def test_rebuild_suffix_still_sorts_after_base_and_by_build_number():
    versions = ["1.0.1", "1.0.0.rhlw-00010", "1.0.0", "1.0.0.rhlw-00002"]
    assert sorted(versions, key=version_sort_key) == [
        "1.0.0",
        "1.0.0.rhlw-00002",
        "1.0.0.rhlw-00010",
        "1.0.1",
    ]


def test_sublist_vs_missing_item_checks_every_element():
    """Maven compares a sublist against padding item by item, not just its first item."""
    assert ComparableVersion("rc") < ComparableVersion("rc-0.1a-00a")
    assert ComparableVersion("a1-m3-0.cr-a1") < ComparableVersion("a1-m3")
