"""Generated maven-metadata.xml orders versions per Maven, not lexically (issue #597)."""

from xml.etree.ElementTree import fromstring

import pytest

from pulp_maven.app.tasks import _build_maven_metadata_xml


def _versioning(versions):
    root = fromstring(_build_maven_metadata_xml("g", "a", versions))
    return (
        [v.text for v in root.find("versioning/versions")],
        root.findtext("versioning/latest") or "",
        root.findtext("versioning/release") or "",
    )


@pytest.mark.parametrize(
    "versions,expected",
    [
        (
            {"1.9.0", "1.10.0", "1.2.0", "2.0-RC1", "1.0-SNAPSHOT"},
            (["1.0-SNAPSHOT", "1.2.0", "1.9.0", "1.10.0", "2.0-RC1"], "2.0-RC1", "2.0-RC1"),
        ),
        ({"2.0-RC1", "2.0"}, (["2.0-RC1", "2.0"], "2.0", "2.0")),
        ({"1.0-SNAPSHOT", "1.0"}, (["1.0-SNAPSHOT", "1.0"], "1.0", "1.0")),
        (
            {"1.1-SNAPSHOT", "1.0-SNAPSHOT"},
            (["1.0-SNAPSHOT", "1.1-SNAPSHOT"], "1.1-SNAPSHOT", ""),
        ),
    ],
)
def test_metadata_versions_follow_maven_order(versions, expected):
    assert _versioning(versions) == expected
