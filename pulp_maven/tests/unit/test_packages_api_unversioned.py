"""The packages catalog reads the live membership of an unversioned repository.

The ``packages`` / ``packages_flat`` / ``metrics`` endpoints resolve the default repository version
and read packages from it. For an unversioned repository the current content is the live membership
(``version_added IS NULL``), not any ``RepositoryVersion`` — a converted repository keeps its old
versions as inert history, so resolving the "latest version" to one of those froze the package list
at conversion time (new deploys missing, removed packages lingering). These tests pin that the
default resolution returns the membership and that the catalog reads the live content through it.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from pulpcore.plugin.models import Domain
from pulpcore.plugin.util import set_domain

from pulp_maven.app.catalog import distinct_ga_qs, maven_packages_in_version
from pulp_maven.app.models import MavenArtifact, MavenRepository
from pulp_maven.app.tasks import convert_to_unversioned
from pulp_maven.app.viewsets import MavenRepositoryViewSet
from pulp_maven.tests.unit.test_version_utils import gav_units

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


def _remove_ga(repo, group_id, artifact_id, version):
    units = MavenArtifact.objects.filter(
        group_id=group_id, artifact_id=artifact_id, version=version
    )
    with repo.new_version() as v:
        v.remove_content(units)


def test_default_version_resolution_is_the_live_membership(domain, monkeypatch):
    """With no repository_version param, an unversioned repo resolves to its membership."""
    repo = _unversioned_repo(monkeypatch, ("org.example", "lib", "1.0"))
    viewset = MavenRepositoryViewSet()
    viewset.request = SimpleNamespace(query_params={})

    resolved = viewset._requested_repository_version(repo)

    # A RepositoryMembership has no version number; a (stale) RepositoryVersion would.
    assert getattr(resolved, "number", None) is None
    assert resolved.repository.pk == repo.pk


def test_catalog_reflects_live_content_after_conversion(domain, monkeypatch):
    """Packages added after conversion appear; removed packages disappear."""
    repo = _unversioned_repo(monkeypatch, ("org.example", "lib", "1.0"))
    _add(repo, ("com.new", "tool", "2.0"))
    _remove_ga(repo, "org.example", "lib", "1.0")

    membership = repo.latest_version()
    gavs = sorted(
        maven_packages_in_version(membership).values_list("group_id", "artifact_id", "version")
    )

    assert gavs == [("com.new", "tool", "2.0")]


def test_distinct_ga_qs_last_updated_ordering_works_on_membership(domain, monkeypatch):
    """last_updated ordering (which annotates the grouped membership) works for unversioned."""
    repo = _unversioned_repo(monkeypatch, ("org.example", "lib", "1.0"))
    membership = repo.latest_version()
    content_qs = maven_packages_in_version(membership)

    rows = list(distinct_ga_qs(content_qs, membership, ordering=["-last_updated"]))

    assert [(r["group_id"], r["artifact_id"]) for r in rows] == [("org.example", "lib")]
