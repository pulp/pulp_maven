"""Unversioned metadata/package queries join explicit coordinate arrays, not pk-unnest + EXISTS.

For a versioned repository the changed set is a RepositoryContent-backed queryset, and
``_same_coordinates`` wraps it in a correlated ``EXISTS`` the planner turns into a join. For an
unversioned repository the changed set is an ``unnest`` of a pk array, which PostgreSQL estimates at
200 rows; the same ``EXISTS`` then seq-scans the whole artifact table at scale. The unversioned
paths instead join the already-known ``(group_id, artifact_id[, version])`` coordinate arrays on the
indexed coordinate columns and return the needed columns directly (``_live_coordinate_rows``), with
no pk round trip. These tests pin that the unversioned finalize takes the coordinate-join path
(never ``_same_coordinates``) and that packages and metadata are still produced correctly (parity).
Wall-clock gains need scale not available in CI.
"""

from uuid import uuid4

import pytest

from pulpcore.plugin.models import ContentArtifact, Domain
from pulpcore.plugin.util import set_domain

from pulp_maven.app import models as maven_models
from pulp_maven.app.models import MavenArtifact, MavenMetadata, MavenPackage, MavenRepository
from pulp_maven.app.tasks import PREFIXES_TXT_FILENAME, convert_to_unversioned
from pulp_maven.tests.unit.test_version_utils import FILES, gav_units, read

pytestmark = pytest.mark.django_db


@pytest.fixture
def domain(settings):
    default, _ = Domain.objects.get_or_create(
        name="default", defaults={"storage_class": settings.STORAGES["default"]["BACKEND"]}
    )
    set_domain(default)
    return default


def _unversioned_repo(monkeypatch, *gavs):
    for name in ("_generate_index_pages", "_generate_bloom_filter"):
        monkeypatch.setattr(MavenRepository, name, lambda *a, **k: None)
    repo = MavenRepository.objects.create(name=str(uuid4()))
    if gavs:
        units = [u for gav in gavs for u in gav_units(*gav)]
        with repo.new_version() as version:
            version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    convert_to_unversioned(repo.pk)
    repo.refresh_from_db()
    assert repo.versioned is False
    return repo


def _add(repo, *gavs):
    units = [u for gav in gavs for u in gav_units(*gav)]
    with repo.new_version() as version:
        version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    return version


def _remove(repo, units):
    with repo.new_version() as version:
        version.remove_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    return version


def test_unversioned_finalize_uses_coordinate_join_not_same_coordinates(domain, monkeypatch):
    """An unversioned finalize never routes coordinate matching through _same_coordinates."""
    repo = _unversioned_repo(monkeypatch)

    def forbidden(*a, **k):
        raise AssertionError("_same_coordinates called on an unversioned repository")

    monkeypatch.setattr(maven_models, "_same_coordinates", forbidden)

    calls = {"n": 0}
    real = maven_models._live_coordinate_rows

    def counting(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(maven_models, "_live_coordinate_rows", counting)

    _add(repo, ("org.example", "lib", "1.0"))

    assert calls["n"] > 0, "coordinate-join helper was never used"


def test_unversioned_packages_and_metadata_are_correct(domain, monkeypatch):
    """Unversioned finalize materializes packages, version-level SNAPSHOT metadata and prefixes.txt.

    The artifact-level maven-metadata.xml is NOT materialized -- an unversioned repository serves it
    dynamically from live content in the content handler (pulp/pulp_maven#601). Packages and the
    version-level SNAPSHOT metadata still match the versioned behavior.
    """
    repo = _unversioned_repo(monkeypatch)
    _add(repo, ("org.example", "lib", "1.0"), ("org.example", "lib", "2.0"))
    _add(repo, ("com.other", "tool", "1.0-SNAPSHOT"))

    pkg_rels = repo.latest_version().content  # unversioned current content
    packages = MavenPackage.objects.filter(pk__in=pkg_rels)
    assert sorted(packages.values_list("group_id", "artifact_id", "version", "name")) == [
        ("com.other", "tool", "1.0-SNAPSHOT", "tool library"),
        ("org.example", "lib", "1.0", "lib library"),
        ("org.example", "lib", "2.0", "lib library"),
    ]
    metadata = MavenMetadata.objects.filter(pk__in=pkg_rels)
    # No artifact-level (version=None) maven-metadata.xml is materialized; only the version-level
    # SNAPSHOT metadata and the repository-level prefixes.txt remain.
    assert set(metadata.values_list("group_id", "artifact_id", "version", "filename")) == {
        ("", "", None, PREFIXES_TXT_FILENAME),
        *[("com.other", "tool", "1.0-SNAPSHOT", f) for f in sorted(FILES)],
    }
    paths = dict(
        ContentArtifact.objects.filter(content__in=metadata).values_list(
            "relative_path", "artifact__file"
        )
    )
    assert (
        read(paths[PREFIXES_TXT_FILENAME])
        == "## repository-prefixes/2.0\n/com/other\n/org/example\n"
    )


def test_unversioned_remove_updates_packages_and_metadata(domain, monkeypatch):
    """Removing a GA's files from an unversioned repo drops its packages and metadata."""
    repo = _unversioned_repo(monkeypatch)
    first = [u for u in gav_units("org.example", "lib", "1.0")]
    with repo.new_version() as version:
        version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in first]))
    _add(repo, ("com.other", "tool", "1.0"))

    _remove(repo, first)

    live_content = repo.latest_version().content
    assert not MavenPackage.objects.filter(pk__in=live_content, group_id="org.example").exists()
    assert not MavenMetadata.objects.filter(pk__in=live_content, group_id="org.example").exists()
    assert MavenPackage.objects.filter(pk__in=live_content, group_id="com.other").exists()
