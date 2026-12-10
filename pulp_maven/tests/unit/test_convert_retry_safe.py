"""Converting a repository to unversioned must be retry-safe.

``convert_to_unversioned`` flips ``versioned`` to False and then seeds the unversioned current
state from the repository's latest version. If the flip is committed independently of the seed, a
crash during seeding leaves the repository flipped but empty, and a retry hits the
"already unversioned" guard and can never recover. Wrapping the flip and the seed in one
transaction makes a seed failure roll the flip back, so the repository stays versioned and the
task is safely retryable.
"""

from uuid import uuid4

import pytest

from pulpcore.plugin.models import Domain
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


def test_convert_rolls_back_flip_when_seeding_fails_then_retries(domain, monkeypatch):
    """A seed failure leaves the repo versioned, and a second convert succeeds."""
    for name in ("_generate_index_pages", "_generate_bloom_filter"):
        monkeypatch.setattr(MavenRepository, name, lambda *a, **k: None)
    repo = MavenRepository.objects.create(name=str(uuid4()))
    units = gav_units("org.example", "lib", "1.0")
    with repo.new_version() as version:
        version.add_content(MavenArtifact.objects.filter(pk__in=[u.pk for u in units]))

    # Fail the seed exactly once, after the flip would have happened.
    real_finalize = MavenRepository.finalize_new_version
    calls = {"n": 0}

    def flaky_finalize(self, new_version):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("injected seed failure")
        return real_finalize(self, new_version)

    monkeypatch.setattr(MavenRepository, "finalize_new_version", flaky_finalize)

    with pytest.raises(RuntimeError, match="injected seed failure"):
        convert_to_unversioned(repo.pk)

    # The flip must have rolled back with the failed seed.
    repo.refresh_from_db()
    assert repo.versioned is True, "flip was committed despite seed failure — not retry-safe"

    # Retry succeeds now that finalize no longer raises.
    convert_to_unversioned(repo.pk)
    repo.refresh_from_db()
    assert repo.versioned is False
