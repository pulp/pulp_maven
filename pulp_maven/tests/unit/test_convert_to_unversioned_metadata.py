"""convert_to_unversioned carries metadata/packages over verbatim instead of regenerating them.

The forward conversion seeds the unversioned state from the versioned repository's latest complete
version (``set_content`` excluding only the HTML index pages), so the ``MavenMetadata`` (including
maven-metadata.xml) and ``MavenPackage`` units are carried over. Those units were produced by the
same generator at the last versioned deploy, so regenerating them in the unversioned finalize is
redundant -- and at production scale (millions of artifacts) ``_generate_metadata`` over every
carried GA would dominate the conversion. The conversion therefore skips packages/metadata
regeneration (``_conversion_ctx``), exactly as the reverse conversion does.
"""

from uuid import uuid4

import pytest

from pulpcore.plugin.models import Domain
from pulpcore.plugin.util import set_domain

from pulp_maven.app.models import MavenArtifact, MavenMetadata, MavenPackage, MavenRepository
from pulp_maven.app.tasks import convert_to_unversioned
from pulp_maven.tests.unit.test_version_utils import gav_units

pytestmark = pytest.mark.django_db


@pytest.fixture
def domain(settings):
    default, _ = Domain.objects.get_or_create(
        name="default", defaults={"storage_class": settings.STORAGES["default"]["BACKEND"]}
    )
    set_domain(default)
    return default


def _versioned_repo_with_content(monkeypatch, *gavs):
    """A versioned repository whose finalize really generated metadata/packages for ``gavs``."""
    for name in ("_generate_index_pages", "_generate_bloom_filter"):
        monkeypatch.setattr(MavenRepository, name, lambda *a, **k: None)
    repo = MavenRepository.objects.create(name=str(uuid4()))
    units = [u for gav in gavs for u in gav_units(*gav)]
    with repo.new_version() as version:
        version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    return repo


def test_convert_to_unversioned_skips_metadata_regeneration(domain, monkeypatch):
    """The forward conversion must not re-run packages/metadata generation (carried over verbatim)."""
    repo = _versioned_repo_with_content(monkeypatch, ("org.a", "lib", "1.0"))

    def forbidden(self, *args, **kwargs):
        raise AssertionError("packages/metadata regenerated during convert_to_unversioned")

    monkeypatch.setattr(MavenRepository, "_ensure_packages", forbidden)
    monkeypatch.setattr(MavenRepository, "_generate_metadata", forbidden)

    before_meta = set(MavenMetadata.objects.values_list("pk", flat=True))
    before_pkgs = set(MavenPackage.objects.values_list("pk", flat=True))

    convert_to_unversioned(repo.pk)  # must not call the forbidden generators

    repo.refresh_from_db()
    assert repo.versioned is False
    # The carried maven-metadata.xml is live in the unversioned membership...
    live = repo.latest_version().content
    assert MavenMetadata.objects.filter(pk__in=live, filename="maven-metadata.xml").exists()
    # ...and nothing new was minted during the conversion.
    assert set(MavenMetadata.objects.values_list("pk", flat=True)) == before_meta
    assert set(MavenPackage.objects.values_list("pk", flat=True)) == before_pkgs
