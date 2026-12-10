"""Path-index actions are meaningless for unversioned repositories.

The path-index subsystem resolves complete ``RepositoryVersion``s and is disabled on conversion (the
``path_index`` label is dropped), so an unversioned repository serves directory listings dynamically
and has no index to build, compact, or report. ``build_path_index`` / ``compact_path_index`` must
reject unversioned repositories (HTTP 400) instead of dispatching a task that always fails, and
``path_index_status`` must report the subsystem as disabled rather than the stale pre-conversion
version's descriptor.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from rest_framework.serializers import ValidationError

from pulpcore.plugin.models import Domain
from pulpcore.plugin.util import set_domain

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


def _unversioned_repo(monkeypatch):
    for name in ("_generate_index_pages", "_generate_bloom_filter"):
        monkeypatch.setattr(MavenRepository, name, lambda *a, **k: None)
    repo = MavenRepository.objects.create(name=str(uuid4()))
    units = gav_units("org.example", "lib", "1.0")
    with repo.new_version() as version:
        version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    convert_to_unversioned(repo.pk)
    repo.refresh_from_db()
    assert repo.versioned is False
    return repo


def _viewset(repo, monkeypatch):
    dispatched = []
    monkeypatch.setattr(
        "pulp_maven.app.viewsets.dispatch",
        lambda *a, **k: dispatched.append((a, k)) or object(),
    )
    viewset = MavenRepositoryViewSet()
    viewset.get_object = lambda: repo
    viewset.request = SimpleNamespace(query_params={})
    return viewset, dispatched


def test_build_path_index_rejects_unversioned(domain, monkeypatch):
    repo = _unversioned_repo(monkeypatch)
    viewset, dispatched = _viewset(repo, monkeypatch)
    with pytest.raises(ValidationError):
        viewset.build_path_index(request=viewset.request, pk=str(repo.pk))
    assert not dispatched


def test_compact_path_index_rejects_unversioned(domain, monkeypatch):
    repo = _unversioned_repo(monkeypatch)
    viewset, dispatched = _viewset(repo, monkeypatch)
    with pytest.raises(ValidationError):
        viewset.compact_path_index(request=viewset.request, pk=str(repo.pk))
    assert not dispatched


def test_path_index_status_reports_disabled_for_unversioned(domain, monkeypatch):
    repo = _unversioned_repo(monkeypatch)
    viewset, _ = _viewset(repo, monkeypatch)

    response = viewset.path_index_status(request=viewset.request, pk=str(repo.pk))

    # A stale pre-conversion RepositoryVersion still exists, but the subsystem is off for an
    # unversioned repository: it must not be reported as the current path-index state.
    assert response.data["enabled"] is False
    assert response.data["ready"] is False
    assert response.data["latest_version"] is None
    assert response.data["manifest_digest"] is None
