"""Pull-through on a converted unversioned repository must ignore stale versioned rows.

Converting a versioned repository to unversioned leaves its old ``RepositoryContent`` rows in
place as inert history. Those rows have ``version_added`` set and ``version_removed`` NULL, so the
pull-through "already present" check — which filtered on ``version_removed__isnull=True`` — matched
content that had since been removed from the live unversioned state, and pull-through never added
it back. The live state for an unversioned repository is the ``version_added__isnull=True`` rows.
"""

from uuid import uuid4

import pytest

from pulpcore.plugin.models import ContentArtifact, Domain
from pulpcore.plugin.util import set_domain

from pulp_maven.app.models import MavenArtifact, MavenRepository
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


def test_pull_through_readds_content_removed_after_conversion(domain, monkeypatch):
    """Content removed from a converted unversioned repo is not seen as already present."""
    for name in ("_generate_index_pages", "_generate_bloom_filter"):
        monkeypatch.setattr(MavenRepository, name, lambda *a, **k: None)
    repo = MavenRepository.objects.create(name=str(uuid4()))
    units = gav_units("org.example", "lib", "1.0")
    jar = units[0]
    with repo.new_version() as version:
        version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))

    # Convert to unversioned (seeds the live state, leaves old versioned rows as history).
    convert_to_unversioned(repo.pk)
    repo.refresh_from_db()
    assert repo.versioned is False

    # Remove the jar from the live unversioned state; its stale versioned row (version_added set,
    # version_removed NULL) remains.
    with repo.new_version() as version:
        version.remove_content(MavenArtifact.objects.filter(pk=jar.pk))

    dispatched = []
    monkeypatch.setattr(
        "pulpcore.plugin.tasking.dispatch",
        lambda *a, **k: dispatched.append((a, k)) or object(),
    )
    jar_ca = ContentArtifact.objects.get(content=jar)

    result = repo.pull_through_add_content(jar_ca)

    # The jar is no longer live, so pull-through must proceed to add it (dispatch a task), rather
    # than treat the stale versioned row as "already present" and return None.
    assert dispatched, "pull-through treated a removed unit as already present"
    assert result is not None
