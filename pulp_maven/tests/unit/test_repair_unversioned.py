"""Repair actions must handle unversioned repositories.

``repair_packages`` logged a version number read off ``latest_version()``, which for an unversioned
repository is a ``RepositoryMembership`` with no ``.number`` — raising ``AttributeError`` instead of
completing. ``repair_index_pages`` regenerates the pre-generated HTML index, which an unversioned
repository does not use (it renders directory pages dynamically from the path index), so the action
must reject unversioned repositories with HTTP 400 rather than dispatch a no-op/ill-defined task.
"""

from uuid import uuid4

import pytest
from rest_framework.serializers import ValidationError

from pulpcore.plugin.models import Domain
from pulpcore.plugin.util import set_domain

from pulp_maven.app.models import MavenArtifact, MavenIndexPage, MavenRepository
from pulp_maven.app.tasks import convert_to_unversioned, repair_index_pages, repair_packages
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


def _unversioned_repo_with_content(monkeypatch):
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


def test_repair_packages_completes_on_unversioned_repo(domain, monkeypatch):
    """repair_packages must not read a version number that an unversioned repo lacks."""
    repo = _unversioned_repo_with_content(monkeypatch)
    # No AttributeError; the task runs to completion.
    repair_packages(repo.pk)


def test_repair_index_pages_rejects_unversioned_repo(domain, monkeypatch):
    """The viewset action returns HTTP 400 (ValidationError) for an unversioned repository."""
    repo = _unversioned_repo_with_content(monkeypatch)
    dispatched = []
    monkeypatch.setattr(
        "pulp_maven.app.viewsets.dispatch",
        lambda *a, **k: dispatched.append((a, k)) or object(),
    )

    viewset = MavenRepositoryViewSet()
    viewset.get_object = lambda: repo

    with pytest.raises(ValidationError):
        viewset.repair_index_pages(request=None, pk=str(repo.pk))

    assert not dispatched, "repair_index_pages dispatched a task for an unversioned repository"


def test_repair_index_pages_task_rejects_unversioned_repo(domain, monkeypatch):
    """The task guards unversioned repositories itself, protecting callers that bypass the viewset.

    Unversioned repositories render directory pages dynamically from the path index, so adding
    stored MavenIndexPage units is meaningless. The viewset rejects the action, but a direct task
    call must not slip through and add pages.
    """
    repo = _unversioned_repo_with_content(monkeypatch)

    with pytest.raises(ValueError):
        repair_index_pages(repo.pk)

    repo.refresh_from_db()
    assert repo.versioned is False
    assert not MavenIndexPage.objects.filter(pk__in=repo.latest_version().content).exists()
