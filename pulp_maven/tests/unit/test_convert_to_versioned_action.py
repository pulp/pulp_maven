"""The convert_to_versioned viewset action dispatches for unversioned repos and rejects versioned.

Mirrors convert_to_unversioned: a POST detail action that dispatches the repository-locked task for
an unversioned repository, and raises ValidationError (HTTP 400) without dispatching for a versioned
one.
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


def _no_index(monkeypatch):
    for name in ("_generate_index_pages", "_generate_bloom_filter"):
        monkeypatch.setattr(MavenRepository, name, lambda *a, **k: None)


def _versioned_repo(monkeypatch, *gavs):
    _no_index(monkeypatch)
    repo = MavenRepository.objects.create(name=str(uuid4()))
    units = [u for gav in gavs for u in gav_units(*gav)]
    with repo.new_version() as version:
        version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    return repo


def _unversioned_repo(monkeypatch, *gavs):
    repo = _versioned_repo(monkeypatch, *gavs)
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


def test_action_dispatches_for_unversioned(domain, monkeypatch):
    repo = _unversioned_repo(monkeypatch, ("org.a", "lib", "1.0"))
    viewset, dispatched = _viewset(repo, monkeypatch)
    # Bypass OperationPostponedResponse (needs a real Task + URL plumbing); the action logic under
    # test is the guard + dispatch call.
    monkeypatch.setattr(
        "pulp_maven.app.viewsets.OperationPostponedResponse", lambda result, request: result
    )

    viewset.convert_to_versioned(request=viewset.request, pk=str(repo.pk))

    assert len(dispatched) == 1
    # dispatched with the convert_to_versioned task and an exclusive lock on the repository
    args, kwargs = dispatched[0]
    assert kwargs["kwargs"] == {"repository_pk": str(repo.pk)}
    assert kwargs["exclusive_resources"] == [repo]


def test_action_rejects_versioned(domain, monkeypatch):
    repo = _versioned_repo(monkeypatch, ("org.a", "lib", "1.0"))
    viewset, dispatched = _viewset(repo, monkeypatch)

    with pytest.raises(ValidationError):
        viewset.convert_to_versioned(request=viewset.request, pk=str(repo.pk))
    assert not dispatched
