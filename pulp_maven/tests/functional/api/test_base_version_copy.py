"""The repository `copy` action reproduces a base_version without regenerating its metadata.

A copy carries the base version's maven-metadata.xml over verbatim, so the served bytes must be
identical to the source -- in particular the volatile ``<lastUpdated>`` must NOT change. If finalize
regenerated the metadata on the copy, the bytes (and lastUpdated) would differ.
"""

import uuid
from urllib.parse import urljoin, urlsplit

import pytest
import requests
import urllib3

from pulp_maven.tests.functional.utils import download_file

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _uid():
    return uuid.uuid4().hex[:8]


def _copy(bindings_cfg, repo_href, base_version_href, monitor_task):
    parts = urlsplit(bindings_cfg.host)
    url = urljoin(f"{parts.scheme}://{parts.netloc}", repo_href) + "copy/"
    response = requests.post(
        url,
        json={"base_version": base_version_href},
        auth=(bindings_cfg.username, bindings_cfg.password),
        verify=False,
    )
    assert response.status_code == 202, response.text
    monitor_task(response.json()["task"])


@pytest.mark.parallel
def test_copy_reuses_maven_metadata(
    maven_repo_factory,
    maven_distribution_factory,
    maven_artifact_api_client,
    maven_repo_api_client,
    random_artifact_factory,
    monitor_task,
    distribution_base_url,
    bindings_cfg,
):
    uid = _uid()
    rel = f"com/{uid}/mylib/1.0.0/mylib-1.0.0.jar"
    meta_path = f"com/{uid}/mylib/maven-metadata.xml"

    # Source repo with one artifact -> maven-metadata.xml is generated on add.
    source = maven_repo_factory()
    source_distro = maven_distribution_factory(repository=source.pulp_href)
    source_url = distribution_base_url(source_distro.base_url)
    artifact = random_artifact_factory(size=64)
    content = maven_artifact_api_client.upload(artifact=artifact.pulp_href, relative_path=rel)
    add_task = maven_repo_api_client.modify(
        source.pulp_href, {"add_content_units": [content.pulp_href]}
    ).task
    monitor_task(add_task)
    source = maven_repo_api_client.read(source.pulp_href)
    source_body = download_file(urljoin(source_url, meta_path)).body
    assert b"<lastUpdated>" in source_body

    # Copy the source version into a fresh target repo via the copy action.
    target = maven_repo_factory()
    target_distro = maven_distribution_factory(repository=target.pulp_href)
    target_url = distribution_base_url(target_distro.base_url)
    _copy(bindings_cfg, target.pulp_href, source.latest_version_href, monitor_task)
    target = maven_repo_api_client.read(target.pulp_href)
    assert target.latest_version_href.endswith("/versions/1/")

    target_body = download_file(urljoin(target_url, meta_path)).body

    # Byte-identical: the copy reused the carried maven-metadata.xml rather than regenerating it
    # (which would mint a new <lastUpdated> and diverge from the source).
    assert target_body == source_body


@pytest.mark.parallel
def test_copy_rejects_unversioned_target(
    maven_repo_factory,
    bindings_cfg,
):
    """An unversioned repository (which serves state dynamically) rejects the copy action."""
    source = maven_repo_factory()
    target = maven_repo_factory(versioned=False)

    parts = urlsplit(bindings_cfg.host)
    url = urljoin(f"{parts.scheme}://{parts.netloc}", target.pulp_href) + "copy/"
    response = requests.post(
        url,
        json={"base_version": source.latest_version_href},
        auth=(bindings_cfg.username, bindings_cfg.password),
        verify=False,
    )
    assert response.status_code == 400, response.text
