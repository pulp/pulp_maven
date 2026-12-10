"""_prefix_in_version checks prefix membership with an indexed exact-match .exists().

The old form filtered a non-sargable superset (``group_id__startswith`` of the dotted prefix, which
also matches ``io.c9x`` for prefix ``io.c9``) and then re-checked each row in Python while streaming
a ``WITH HOLD`` cursor via ``.iterator()`` — so it built the whole result before the first row and
never exited early. A two-segment prefix matches exactly ``group_id = "io.c9"`` or
``group_id LIKE "io.c9.%"``; both are sargable on the ``group_id`` index, so one ``.exists()`` probe
replaces the stream. These tests pin that no cursor is streamed and that membership stays exact.
"""

from uuid import uuid4

import pytest
from django.db.models.query import QuerySet

from pulpcore.plugin.models import Domain
from pulpcore.plugin.util import set_domain

from pulp_maven.app.models import MavenArtifact, MavenRepository, _prefix_in_version
from pulp_maven.app.version_utils import present_in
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
def repository(domain, monkeypatch):
    for name in ("_generate_index_pages", "_generate_bloom_filter"):
        monkeypatch.setattr(MavenRepository, name, lambda *a, **k: None)
    return MavenRepository.objects.create(name=str(uuid4()))


def _present(repository, *gavs):
    units = [u for gav in gavs for u in gav_units(*gav)]
    with repository.new_version() as version:
        version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))
    return present_in(repository.latest_version())


def test_prefix_in_version_does_not_stream_a_cursor(repository, monkeypatch):
    """Membership is a single .exists() probe, not an .iterator() stream."""
    present = _present(repository, ("io.c9.foo", "lib", "1.0"))

    def forbidden(self, *a, **k):
        raise AssertionError("_prefix_in_version streamed a cursor instead of using .exists()")

    monkeypatch.setattr(QuerySet, "iterator", forbidden)

    assert _prefix_in_version("/io/c9", present) is True


def test_prefix_in_version_is_exact_for_two_segment_prefixes(repository):
    """A prefix matches its exact group and dotted descendants, not lexical neighbours."""
    present = _present(
        repository,
        ("io.c9", "a", "1.0"),  # exact two-segment group
        ("io.c9.deep", "b", "1.0"),  # dotted descendant
        ("io.c9x.other", "c", "1.0"),  # lexical neighbour, different prefix
    )
    assert _prefix_in_version("/io/c9", present) is True
    assert _prefix_in_version("/io/c9x", present) is True
    assert _prefix_in_version("/io/absent", present) is False


def test_prefix_in_version_single_segment_is_exact(repository):
    """A one-segment prefix only matches that exact dotless group_id."""
    present = _present(repository, ("commons-fileupload", "lib", "1.0"))
    assert _prefix_in_version("/commons-fileupload", present) is True
    assert _prefix_in_version("/commons", present) is False
