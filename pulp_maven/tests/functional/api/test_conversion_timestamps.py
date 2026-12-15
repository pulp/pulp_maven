"""Converting a Maven repository between versioned and unversioned must preserve
the packages API timestamps (``last_updated`` and ``latest_releases[].created_at``).

A conversion is a storage-model change, not a content change: it must be transparent
to packages API consumers (content-sources keys off ``last_updated``). See PULP-3072.
"""

import time
import uuid
from urllib.parse import urljoin, urlsplit

import pytest
import requests
import urllib3

from pulp_maven.tests.functional.utils import download_file

# The dev/CI deployment serves content/actions over https with a self-signed cert;
# match the other functional tests and silence the warning.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


def _server_base(bindings_cfg):
    parts = urlsplit(bindings_cfg.host)
    return f"{parts.scheme}://{parts.netloc}"


def _packages(bindings_cfg, repo_href):
    """Return the packages API rows keyed by (group_id, artifact_id)."""
    url = urljoin(bindings_cfg.host + "/", f"{repo_href}packages/".lstrip("/"))
    response = requests.get(
        url, params={"limit": 100}, auth=(bindings_cfg.username, bindings_cfg.password)
    )
    assert response.status_code == 200, response.text
    return {(p["group_id"], p["artifact_id"]): p for p in response.json()["results"]}


def _add_poms(
    maven_artifact_api_client, maven_repo_api_client, pom_file_factory, monitor_task, repo, gavs
):
    hrefs = []
    for group_id, artifact_id, version in gavs:
        group_path = group_id.replace(".", "/") + f"/{artifact_id}/{version}"
        pom_path = pom_file_factory(group_id=group_id, artifact_id=artifact_id, version=version)
        content = maven_artifact_api_client.upload(
            file=str(pom_path), relative_path=f"{group_path}/{artifact_id}-{version}.pom"
        )
        hrefs.append(content.pulp_href)
    monitor_task(maven_repo_api_client.modify(repo.pulp_href, {"add_content_units": hrefs}).task)
    return maven_repo_api_client.read(repo.pulp_href)


def _convert(bindings_cfg, repo_href, action, monitor_task):
    url = urljoin(_server_base(bindings_cfg), repo_href) + f"{action}/"
    response = requests.post(url, auth=(bindings_cfg.username, bindings_cfg.password), verify=False)
    assert response.status_code == 202, response.text
    monitor_task(response.json()["task"])


def _assert_timestamps_equal(before, after, keys):
    for key in keys:
        assert key in after, f"{key} missing after conversion"
        assert after[key]["last_updated"] == before[key]["last_updated"], (
            f"{key} last_updated changed: {before[key]['last_updated']} -> "
            f"{after[key]['last_updated']}"
        )
        b_rel = {r["version"]: r["created_at"] for r in before[key]["latest_releases"]}
        a_rel = {r["version"]: r["created_at"] for r in after[key]["latest_releases"]}
        assert a_rel == b_rel, f"{key} per-release created_at changed: {b_rel} -> {a_rel}"


@pytest.mark.parallel
def test_convert_to_unversioned_preserves_package_timestamps(
    maven_artifact_api_client,
    maven_repo_api_client,
    maven_repo_factory,
    pom_file_factory,
    monitor_task,
    bindings_cfg,
):
    """convert_to_unversioned must not reset last_updated/created_at to the conversion time."""
    group_id = f"com.example.{uuid.uuid4().hex[:8]}"
    repo = maven_repo_factory()
    assert repo.versioned is True
    repo = _add_poms(
        maven_artifact_api_client,
        maven_repo_api_client,
        pom_file_factory,
        monitor_task,
        repo,
        [(group_id, "demo-lib", "1.0.0"), (group_id, "demo-lib", "2.0.0")],
    )

    before = _packages(bindings_cfg, repo.pulp_href)
    assert (group_id, "demo-lib") in before

    # Ensure a measurable gap between membership creation and the conversion.
    time.sleep(1)
    _convert(bindings_cfg, repo.pulp_href, "convert_to_unversioned", monitor_task)
    repo = maven_repo_api_client.read(repo.pulp_href)
    assert repo.versioned is False

    after = _packages(bindings_cfg, repo.pulp_href)
    assert after.keys() == before.keys()
    _assert_timestamps_equal(before, after, before.keys())


@pytest.mark.parallel
def test_convert_to_versioned_preserves_added_package_timestamps(
    maven_artifact_api_client,
    maven_repo_api_client,
    maven_repo_factory,
    pom_file_factory,
    monitor_task,
    bindings_cfg,
):
    """convert_to_versioned must preserve the timestamp of content added while unversioned
    (the delta carried into the new version) as well as the carried-forward content."""
    group_id = f"com.example.{uuid.uuid4().hex[:8]}"
    repo = maven_repo_factory()
    # Package alpha enters while versioned; it carries forward through both conversions.
    repo = _add_poms(
        maven_artifact_api_client,
        maven_repo_api_client,
        pom_file_factory,
        monitor_task,
        repo,
        [(group_id, "alpha", "1.0.0")],
    )
    _convert(bindings_cfg, repo.pulp_href, "convert_to_unversioned", monitor_task)
    repo = maven_repo_api_client.read(repo.pulp_href)
    assert repo.versioned is False

    # Package beta is the post-conversion delta: added only while unversioned.
    repo = _add_poms(
        maven_artifact_api_client,
        maven_repo_api_client,
        pom_file_factory,
        monitor_task,
        repo,
        [(group_id, "beta", "1.0.0")],
    )

    before = _packages(bindings_cfg, repo.pulp_href)
    assert (group_id, "alpha") in before
    assert (group_id, "beta") in before

    time.sleep(1)
    _convert(bindings_cfg, repo.pulp_href, "convert_to_versioned", monitor_task)
    repo = maven_repo_api_client.read(repo.pulp_href)
    assert repo.versioned is True

    after = _packages(bindings_cfg, repo.pulp_href)
    _assert_timestamps_equal(before, after, [(group_id, "alpha"), (group_id, "beta")])


@pytest.mark.parallel
def test_convert_to_versioned_from_born_unversioned_repository(
    maven_artifact_api_client,
    maven_repo_api_client,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    pom_file_factory,
    monitor_task,
    bindings_cfg,
):
    """convert_to_versioned must work for a repository created unversioned that never had a
    repository version (GitHub #609).

    A born-unversioned repository has no base version to build on. The conversion must treat
    the live content as the first version's content, producing a repository that looks like any
    other versioned one: an empty version 0 baseline with all current content in version 1. The
    packages API timestamps of that content must be preserved across the conversion (PULP-3072).
    """
    group_id = f"com.example.{uuid.uuid4().hex[:8]}"
    repo = maven_repo_factory(versioned=False)
    assert repo.versioned is False

    # Seed live content via modify(); no repository version is created for an unversioned repo.
    repo = _add_poms(
        maven_artifact_api_client,
        maven_repo_api_client,
        pom_file_factory,
        monitor_task,
        repo,
        [(group_id, "gamma", "1.0.0"), (group_id, "gamma", "2.0.0")],
    )

    before = _packages(bindings_cfg, repo.pulp_href)
    assert (group_id, "gamma") in before

    # Ensure a measurable gap between membership creation and the conversion.
    time.sleep(1)
    # Before the fix this task raises
    # ValueError("Repository has no version to build on; cannot convert to versioned.")
    # and monitor_task surfaces the failure.
    _convert(bindings_cfg, repo.pulp_href, "convert_to_versioned", monitor_task)

    repo = maven_repo_api_client.read(repo.pulp_href)
    assert repo.versioned is True
    # The converted repo looks like a normal versioned repo: an empty version 0 baseline with
    # all current content in version 1 (not content-in-version-0).
    assert repo.latest_version_href is not None
    assert repo.latest_version_href.rstrip("/").endswith("versions/1")

    after = _packages(bindings_cfg, repo.pulp_href)
    assert (group_id, "gamma") in after
    _assert_timestamps_equal(before, after, [(group_id, "gamma")])

    # The converted repo serves versioned directory listings from index pages generated for the
    # new version (there were none to carry forward from a born-unversioned repo).
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)
    ga_dir = group_id.replace(".", "/") + "/gamma/"
    listing = download_file(urljoin(base_url, ga_dir)).body.decode()
    assert "1.0.0/" in listing
    assert "2.0.0/" in listing
