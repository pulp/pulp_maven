"""Maven version ordering for dynamically generated metadata (pulp/pulp_maven#597).

Django-free: imports ``pulp_maven.app.versions`` only, so it runs under
``pytest -p no:pulpcore``.
"""

from pulp_maven.app.versions import compare_maven_versions, maven_version_key


def _sorted(versions):
    return sorted(versions, key=maven_version_key)


def test_numeric_segments_compare_as_integers():
    assert _sorted(["1.10.0", "1.2.0", "1.9.0"]) == ["1.2.0", "1.9.0", "1.10.0"]


def test_release_sorts_above_prerelease_qualifiers():
    assert _sorted(["2.0", "2.0-RC1"]) == ["2.0-RC1", "2.0"]
    assert _sorted(["1.0", "1.0-SNAPSHOT"]) == ["1.0-SNAPSHOT", "1.0"]


def test_qualifier_ordering_follows_maven_spec():
    assert _sorted(["1.0-rc1", "1.0-alpha1", "1.0", "1.0-beta1"]) == [
        "1.0-alpha1",
        "1.0-beta1",
        "1.0-rc1",
        "1.0",
    ]


def test_trailing_zeros_are_equivalent():
    assert compare_maven_versions("1", "1.0") == 0
    assert compare_maven_versions("1.0.0", "1") == 0


def test_numeric_is_newer_than_qualifier_at_same_position():
    assert compare_maven_versions("1-1", "1-alpha") == 1
