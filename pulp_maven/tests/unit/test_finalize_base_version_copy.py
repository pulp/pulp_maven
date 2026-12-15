"""A base_version_copy task reuses carried content instead of regenerating it."""

from uuid import uuid4

import pytest

from pulpcore.plugin.models import Domain
from pulpcore.plugin.util import set_domain

from pulp_maven.app.models import MavenArtifact, MavenRepository, _base_copy_ctx
from pulp_maven.app.tasks import base_version_copy
from pulp_maven.tests.unit.test_version_utils import gav_units

pytestmark = pytest.mark.django_db


@pytest.fixture
def domain(settings):
    default, _ = Domain.objects.get_or_create(
        name="default", defaults={"storage_class": settings.STORAGES["default"]["BACKEND"]}
    )
    set_domain(default)
    return default


@pytest.fixture
def spy(monkeypatch):
    """Record which finalize generators run."""
    calls = []
    for name in ("_ensure_packages", "_generate_metadata", "_generate_index_pages"):
        monkeypatch.setattr(
            MavenRepository, name, (lambda n: lambda self, *a, **k: calls.append(n))(name)
        )
    monkeypatch.setattr(
        MavenRepository, "_generate_bloom_filter", lambda self, *a, **k: calls.append("bloom")
    )
    return calls


def _seed(gav=("org.a", "lib", "1.0")):
    repo = MavenRepository.objects.create(name=str(uuid4()))
    units = gav_units(*gav)
    with repo.new_version() as v:
        v.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    return repo, repo.latest_version()


def test_copy_task_skips_regeneration_runs_bloom(domain, spy):
    """The copy task carries metadata/index/packages over, so only bloom (+ path index) run."""
    _, source_version = _seed()
    target = MavenRepository.objects.create(name=str(uuid4()))
    spy.clear()
    base_version_copy(str(target.pk), str(source_version.pk))
    assert "_ensure_packages" not in spy
    assert "_generate_metadata" not in spy
    assert "_generate_index_pages" not in spy
    assert "bloom" in spy
    assert not getattr(_base_copy_ctx, "active", False)  # flag cleared after the task


def test_modify_with_base_version_still_regenerates(domain, spy):
    """A plain new_version(base_version=...) (i.e. modify) is NOT the copy task: it regenerates."""
    _, source_version = _seed()
    target = MavenRepository.objects.create(name=str(uuid4()))
    spy.clear()
    with target.new_version(base_version=source_version):
        pass
    assert "_generate_metadata" in spy
    assert "_generate_index_pages" in spy


def test_normal_version_without_base_version_regenerates(domain, spy):
    """A normal version with real adds regenerates everything."""
    repo = MavenRepository.objects.create(name=str(uuid4()))
    units = gav_units("org.a", "lib", "1.0")
    spy.clear()
    with repo.new_version() as v:
        v.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    assert "_generate_metadata" in spy
    assert "_generate_index_pages" in spy


def test_base_copy_flag_cleared_on_error(domain, monkeypatch):
    """If finalize raises during a copy, the thread-local flag must not leak to later tasks."""
    for name in (
        "_ensure_packages",
        "_generate_metadata",
        "_generate_index_pages",
        "_generate_bloom_filter",
    ):
        monkeypatch.setattr(MavenRepository, name, lambda self, *a, **k: None)
    _, source_version = _seed()
    target = MavenRepository.objects.create(name=str(uuid4()))

    def boom(self, *a, **k):
        raise RuntimeError("fail during finalize")

    monkeypatch.setattr(MavenRepository, "_generate_bloom_filter", boom)
    with pytest.raises(RuntimeError):
        base_version_copy(str(target.pk), str(source_version.pk))
    assert not getattr(_base_copy_ctx, "active", False)
