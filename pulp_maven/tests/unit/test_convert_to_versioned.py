"""convert_to_versioned reconstitutes an unversioned repository's live content as a new version.

The reverse of ``convert_to_unversioned``. The subtle correctness requirement ("the trap"): a
package removed from the live membership *after* the forward conversion must NOT reappear in the new
version. Versioned content is range-computed, and the old inert versions still hold un-tombstoned
carry-forward rows for such packages, so a naive "promote the ``version_added IS NULL`` rows"
approach would resurrect them. ``convert_to_versioned`` instead rebuilds the version via
``new_version().set_content(<live content>)`` so the versioned machinery tombstones removals.
"""

from uuid import uuid4

import pytest

from pulpcore.plugin.models import Domain
from pulpcore.plugin.util import set_domain

from pulp_maven.app.models import (
    MavenArtifact,
    MavenIndexPage,
    MavenMetadata,
    MavenRepository,
)
from pulp_maven.app.tasks import convert_to_unversioned, convert_to_versioned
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
    """A plain versioned repository seeded with one version of ``gavs``."""
    _no_index(monkeypatch)
    repo = MavenRepository.objects.create(name=str(uuid4()))
    if gavs:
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


def _version_gavs(version):
    """GAV tuples of a version's content (cast to MavenArtifact, which carries the coordinates)."""
    return set(
        MavenArtifact.objects.filter(
            pk__in=version.content.values_list("pk", flat=True)
        ).values_list("group_id", "artifact_id", "version")
    )


def test_removed_after_conversion_package_is_absent(domain, monkeypatch):
    # Seed versioned {A, B}; convert; add C, remove B from the live membership; convert back.
    repo = _unversioned_repo(monkeypatch, ("org.a", "lib", "1.0"), ("org.b", "lib", "1.0"))
    _add(repo, ("org.c", "lib", "1.0"))
    _remove_ga(repo, "org.b", "lib", "1.0")

    convert_to_versioned(repo.pk)
    repo.refresh_from_db()

    assert repo.versioned is True
    gavs = _version_gavs(repo.latest_version())
    assert ("org.b", "lib", "1.0") not in gavs  # the trap: must not be resurrected
    assert ("org.a", "lib", "1.0") in gavs
    assert ("org.c", "lib", "1.0") in gavs  # added-after-conversion present


def test_new_version_number_increments_when_content_diverged(domain, monkeypatch):
    # Content diverges from the pre-conversion version, so a new numbered version is warranted.
    # (If content were unchanged, new_version() would produce an empty version that pulpcore
    # discards, leaving the old version as latest -- still correctly versioned, just no new number.)
    repo = _unversioned_repo(monkeypatch, ("org.a", "lib", "1.0"))
    _add(repo, ("org.c", "lib", "1.0"))
    old_latest = repo.versions.complete().latest().number

    convert_to_versioned(repo.pk)
    repo.refresh_from_db()

    assert repo.latest_version().number == old_latest + 1
    assert _version_gavs(repo.latest_version()) == {
        ("org.a", "lib", "1.0"),
        ("org.c", "lib", "1.0"),
    }


def test_no_orphan_rows_remain(domain, monkeypatch):
    from pulpcore.plugin.models import RepositoryContent, RepositoryContentArtifact

    repo = _unversioned_repo(monkeypatch, ("org.a", "lib", "1.0"))

    convert_to_versioned(repo.pk)

    assert not RepositoryContent.objects.filter(
        repository_id=repo.pk, version_added__isnull=True
    ).exists()
    assert not RepositoryContentArtifact.objects.filter(repository_id=repo.pk).exists()


def test_already_versioned_raises(domain, monkeypatch):
    repo = _versioned_repo(monkeypatch, ("org.a", "lib", "1.0"))
    with pytest.raises(ValueError):
        convert_to_versioned(repo.pk)


def test_retry_safe_after_reconstitution_failure(domain, monkeypatch):
    repo = _unversioned_repo(monkeypatch, ("org.a", "lib", "1.0"))

    # Force the reconstitution to raise once, inside the atomic block.
    original = MavenRepository.finalize_new_version
    state = {"failed": False}

    def flaky(self, new_version):
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("boom")
        return original(self, new_version)

    monkeypatch.setattr(MavenRepository, "finalize_new_version", flaky)
    with pytest.raises(RuntimeError):
        convert_to_versioned(repo.pk)
    repo.refresh_from_db()
    assert repo.versioned is False  # flip rolled back with the atomic block

    # A clean re-run succeeds.
    monkeypatch.setattr(MavenRepository, "finalize_new_version", original)
    convert_to_versioned(repo.pk)
    repo.refresh_from_db()
    assert repo.versioned is True
    assert ("org.a", "lib", "1.0") in _version_gavs(repo.latest_version())


def test_born_unversioned_repository_converts(domain, monkeypatch):
    """A repository created unversioned that never had a version converts (GitHub #609).

    With no base version to build on, the live content becomes version 1 on top of a freshly
    created empty version 0 -- the same shape as any repository created versioned.
    """
    _no_index(monkeypatch)
    repo = MavenRepository.objects.create(name=str(uuid4()), versioned=False)
    units = gav_units("org.a", "lib", "1.0")
    with repo.new_version() as membership:
        membership.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    assert repo.versioned is False
    assert not repo.versions.complete().exists()

    convert_to_versioned(repo.pk)
    repo.refresh_from_db()

    assert repo.versioned is True
    # Empty version 0 baseline plus the live content in version 1.
    assert sorted(repo.versions.complete().values_list("number", flat=True)) == [0, 1]
    assert _version_gavs(repo.versions.complete().get(number=0)) == set()
    latest = repo.latest_version()
    assert latest.number == 1
    assert ("org.a", "lib", "1.0") in _version_gavs(latest)


def test_convert_preserves_content_and_regenerates_artifact_metadata(domain, monkeypatch):
    """convert_to_versioned preserves live content and regenerates artifact-level metadata.

    Unversioned repositories no longer materialize the artifact-level ``maven-metadata.xml`` --
    they serve it dynamically from live content (pulp/pulp_maven#601). A versioned repository
    serves it from stored content, so converting back to versioned must regenerate it: every live
    non-index unit carries forward (nothing dropped) and each changed GA gets a
    ``maven-metadata.xml`` listing all its versions.

    Regression guard (the original bug): ``convert_to_versioned`` deleted the
    ``version_added IS NULL`` membership rows only *after* finalize, so ``remove_duplicates`` saw
    each carried ``MavenMetadata`` unit as a duplicate of its own live row and removed it, leaving
    every changed GA with no ``maven-metadata.xml``. Deleting the live rows before finalize fixes it;
    this test still pins that every changed GA ends up with a materialized ``maven-metadata.xml``.
    """
    from pulpcore.plugin.models import Content, RepositoryContent

    index_type = MavenIndexPage.get_pulp_type()

    repo = _unversioned_repo(monkeypatch, ("org.a", "lib", "1.0"))
    _add(repo, ("org.a", "lib", "2.0"))

    live = set(
        RepositoryContent.objects.filter(
            repository_id=repo.pk, version_added__isnull=True
        ).values_list("content_id", flat=True)
    )
    # The unversioned repository does not materialize the artifact-level maven-metadata.xml.
    assert not MavenMetadata.objects.filter(
        pk__in=live, filename="maven-metadata.xml", version=None
    ).exists()
    live_non_index = set(
        Content.objects.filter(pk__in=live)
        .exclude(pulp_type=index_type)
        .values_list("pk", flat=True)
    )

    convert_to_versioned(repo.pk)
    repo.refresh_from_db()

    new_content = repo.latest_version().content
    new_non_index = set(
        Content.objects.filter(pk__in=new_content)
        .exclude(pulp_type=index_type)
        .values_list("pk", flat=True)
    )
    # Every live non-index unit carries forward -- nothing is dropped by the conversion.
    assert live_non_index <= new_non_index
    # The now-versioned repository materializes org.a:lib's artifact-level maven-metadata.xml.
    assert MavenMetadata.objects.filter(
        pk__in=new_content,
        group_id="org.a",
        artifact_id="lib",
        filename="maven-metadata.xml",
        version=None,
    ).exists()


def test_index_pages_carry_forward(domain, monkeypatch):
    """The base version's index pages are carried into the new version, not tombstoned.

    (Regeneration of index pages for directories changed while unversioned is delegated to
    finalize_new_version's _generate_index_pages, exercised by its own tests; here the generators
    are stubbed to isolate the carry-forward.)
    """
    _no_index(monkeypatch)
    repo = MavenRepository.objects.create(name=str(uuid4()))
    units = gav_units("org.a", "lib", "1.0")
    page = MavenIndexPage.objects.create(path="org/a/lib/", sha256="0" * 64)
    with repo.new_version() as version:
        version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
        version.add_content(MavenIndexPage.objects.filter(pk=page.pk))
    convert_to_unversioned(
        repo.pk
    )  # forward conversion excludes the index page from the membership
    repo.refresh_from_db()

    convert_to_versioned(repo.pk)
    repo.refresh_from_db()

    assert repo.versioned is True
    assert page.pk in set(repo.latest_version().content.values_list("pk", flat=True))


def test_version_build_is_diff_scoped(domain, monkeypatch):
    """The new version marks only the post-conversion delta, not every unit.

    This is the property that keeps the build off a full-set ``pk__in`` (PostgreSQL's 65535-param
    cap) at scale: only the changed GA's content gets ``version_added`` rows; the rest carries
    forward from the base version.
    """
    from pulpcore.plugin.models import RepositoryContent

    repo = _unversioned_repo(
        monkeypatch,
        ("org.a", "lib", "1.0"),
        ("org.b", "lib", "1.0"),
        ("org.c", "lib", "1.0"),
    )
    _add(repo, ("org.d", "lib", "1.0"))

    convert_to_versioned(repo.pk)
    repo.refresh_from_db()
    nv = repo.latest_version()

    added_artifact_groups = set(
        MavenArtifact.objects.filter(
            pk__in=RepositoryContent.objects.filter(
                repository_id=repo.pk, version_added=nv
            ).values_list("content_id", flat=True)
        ).values_list("group_id", flat=True)
    )
    assert added_artifact_groups == {"org.d"}  # only the changed GA, not org.a/b/c
