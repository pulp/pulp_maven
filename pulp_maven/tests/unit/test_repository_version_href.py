"""MavenRepositoryViewSet resolves repository-version hrefs regardless of extra URL kwargs.

pulpcore 3.126.1 renamed the API version URL kwarg from ``version`` to ``pulp_api_version``.
Kwargs that are not part of the version's identity must not end up in the ORM lookup.
"""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from pulp_maven.app.models import MavenRepository
from pulp_maven.app.viewsets import MavenRepositoryViewSet

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "extra_kwargs",
    [
        {},
        {"api_root": "pulp", "version": "v3"},  # pulpcore < 3.126.1
        {"api_root": "pulp", "pulp_api_version": "v3"},  # pulpcore >= 3.126.1
    ],
)
def test_repository_version_href_ignores_api_kwargs(extra_kwargs):
    repo = MavenRepository.objects.create(name=str(uuid4()))
    version = repo.latest_version()
    kwargs = {"repository_pk": str(repo.pk), "number": str(version.number), **extra_kwargs}

    with patch("django.urls.resolve", return_value=SimpleNamespace(kwargs=kwargs)):
        found = MavenRepositoryViewSet()._repository_version_from_href(
            f"/pulp/api/v3/repositories/maven/maven/{repo.pk}/versions/{version.number}/"
        )

    assert found.pk == version.pk
