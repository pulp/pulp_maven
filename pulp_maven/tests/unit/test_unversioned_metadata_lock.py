"""Advisory locking for metadata generation on unversioned repositories.

An unversioned deploy runs in-request with no repository lock, so two deploys to the same repository
can each read a GA's current versions (and the repository's single prefixes.txt) and then overwrite
them with a stale view. The fix takes a single transaction-scoped per-repository advisory lock around
the metadata/prefixes read-and-write, so concurrent unversioned deploys to the same repository
serialize.

A single per-repository lock (rather than one per affected GA) is used deliberately: every finalize
must also update the repository's one prefixes.txt, so all metadata generation in a repository
already serialized there -- the per-GA locks bought no real parallelism. They were also unbounded
(one per changed GA): a large add, or a conversion that counts every GA as added, could take tens of
thousands of advisory locks in one transaction and exhaust PostgreSQL's shared lock table
(``out of shared memory``), failing the whole operation and affecting unrelated sessions. One lock
per transaction removes that failure mode.
"""

from uuid import uuid4

import pytest

from pulpcore.plugin.models import Domain
from pulpcore.plugin.util import set_domain

from pulp_maven.app.models import MavenArtifact, MavenRepository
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
    return MavenRepository.objects.create(name=str(uuid4()), versioned=False)


def _versioned_repo(monkeypatch):
    for name in ("_generate_index_pages", "_generate_bloom_filter"):
        monkeypatch.setattr(MavenRepository, name, lambda *a, **k: None)
    return MavenRepository.objects.create(name=str(uuid4()))


def _record_locks(monkeypatch):
    recorded = []
    monkeypatch.setattr(
        MavenRepository,
        "_advisory_xact_lock",
        staticmethod(lambda key: recorded.append(key)),
    )
    return recorded


def _deploy(repo, *gavs):
    units = [unit for gav in gavs for unit in gav_units(*gav)]
    with repo.new_version() as new_version:
        new_version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))


def test_unversioned_finalize_takes_single_repository_lock(domain, monkeypatch):
    """Finalizing an unversioned change takes exactly one per-repository metadata lock."""
    repo = _unversioned_repo(monkeypatch)
    recorded = _record_locks(monkeypatch)

    _deploy(repo, ("org.b", "lib", "1.0"), ("org.a", "lib", "1.0"))

    assert recorded == [repo._metadata_lock_key()]


def test_lock_count_is_bounded_regardless_of_ga_count(domain, monkeypatch):
    """Many changed GAs in one finalize still take exactly one lock (not one per GA).

    Guards the blocker fix: per-GA locks were unbounded and could exhaust the shared lock table.
    """
    repo = _unversioned_repo(monkeypatch)
    recorded = _record_locks(monkeypatch)

    _deploy(
        repo,
        ("org.a", "lib", "1.0"),
        ("org.b", "lib", "1.0"),
        ("org.c", "lib", "1.0"),
        ("org.d", "lib", "1.0"),
        ("org.e", "lib", "1.0"),
    )

    assert len(recorded) == 1


def test_versioned_finalize_takes_no_advisory_lock(domain, monkeypatch):
    """Versioned repositories already hold the repository lock, so no advisory lock is taken."""
    repo = _versioned_repo(monkeypatch)
    recorded = _record_locks(monkeypatch)

    _deploy(repo, ("org.a", "lib", "1.0"))

    assert recorded == []


def test_distinct_repositories_get_distinct_lock_keys(domain, monkeypatch):
    """Different repositories lock on different keys, so deploys across repositories stay parallel."""
    repo_one = _unversioned_repo(monkeypatch)
    repo_two = _unversioned_repo(monkeypatch)

    assert repo_one._metadata_lock_key() != repo_two._metadata_lock_key()
