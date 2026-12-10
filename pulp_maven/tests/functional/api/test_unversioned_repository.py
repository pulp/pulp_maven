"""Tests that an unversioned Maven repository can be created and served."""

import concurrent.futures
import hashlib
import os
import re
import uuid
from urllib.parse import urljoin, urlsplit

import pytest
import requests
import urllib3

from pulp_maven.tests.functional.utils import download_file

# The dev/CI deployment serves over https with a self-signed cert; match the other
# functional tests (download_file uses verify_ssl=False) and silence the warning.
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Mirrors pulp_maven.app.path_index.config.S3_BACKENDS (see test_path_index_errors.py).
S3_BACKENDS = {
    "storages.backends.s3.S3Storage",
    "storages.backends.s3boto3.S3Boto3Storage",
}

_HREF_RE = re.compile(r'href="([^"]+)"')


def _server_base(bindings_cfg):
    """Scheme + host of the running Pulp instance, derived from the bindings config.

    Using the configured host (rather than a hardcoded ``http://localhost``) avoids the
    http->https redirect that trips certificate verification on the self-signed CI cert.
    """
    parts = urlsplit(bindings_cfg.host)
    return f"{parts.scheme}://{parts.netloc}"


def _crawl_index_links(base_url):
    """Walk every directory index page under ``base_url`` and map each to its child links.

    Both the versioned ``path_index`` HTML pages and the dynamic unversioned directory
    listings are rendered by pulpcore's ``Handler.render_html``: child links look like
    ``./<name>`` (with a trailing slash for subdirectories) plus a ``../`` parent link.
    This normalizes out the ``./`` prefix, drops the ``../`` parent link, and recurses into
    every subdirectory, returning ``{dir_path: frozenset(child_names)}``.
    """
    pages = {}

    def visit(path):
        response = download_file(urljoin(base_url, path))
        assert response.response_obj.status == 200, f"{path!r}: {response.response_obj.status}"
        children = set()
        subdirs = []
        for href in _HREF_RE.findall(response.body.decode()):
            name = href[2:] if href.startswith("./") else href
            if name in ("", "../"):  # skip the parent link
                continue
            children.add(name)
            if name.endswith("/"):
                subdirs.append(name)
        pages[path] = frozenset(children)
        for name in subdirs:
            visit(path + name)

    visit("")
    return pages


@pytest.mark.parallel
def test_create_unversioned_repository(maven_repo_factory, maven_repo_api_client):
    """An unversioned Maven repository can be created and reports versioned=False."""
    repo = maven_repo_factory(versioned=False)
    assert repo.versioned is False
    # A versioned repository remains the default.
    versioned_repo = maven_repo_factory()
    assert versioned_repo.versioned is True


@pytest.mark.parallel
def test_unversioned_repository_versioned_is_immutable(maven_repo_factory, maven_repo_api_client):
    """The versioned flag cannot be changed after the repository is created."""
    repo = maven_repo_factory(versioned=False)
    with pytest.raises(Exception) as exc:
        maven_repo_api_client.partial_update(repo.pulp_href, {"versioned": True})
    assert "creation" in str(exc.value)


@pytest.mark.parallel
def test_unversioned_repository_serves_content_and_listings(
    maven_artifact_api_client,
    maven_repo_api_client,
    random_artifact_factory,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    monitor_task,
):
    """An unversioned Maven repo serves uploaded files and dynamic directory listings."""
    group_path = f"com/example/{uuid.uuid4().hex}/1.0.0"
    repo = maven_repo_factory(versioned=False)
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)

    filenames = ["demo-lib-1.0.0.jar", "demo-lib-1.0.0.pom"]
    shas = {}
    hrefs = []
    for filename in filenames:
        artifact = random_artifact_factory(size=64)
        shas[filename] = artifact.sha256
        content = maven_artifact_api_client.upload(
            artifact=artifact.pulp_href,
            relative_path=f"{group_path}/{filename}",
        )
        hrefs.append(content.pulp_href)

    monitor_task(maven_repo_api_client.modify(repo.pulp_href, {"add_content_units": hrefs}).task)

    # Each file is served directly with the correct bytes.
    for filename, expected_sha256 in shas.items():
        downloaded = download_file(urljoin(base_url, f"{group_path}/{filename}"))
        assert downloaded.response_obj.status == 200
        assert hashlib.sha256(downloaded.body).hexdigest() == expected_sha256

    # The directory listing is rendered dynamically (no pre-generated index.html) and lists
    # exactly the immediate children.
    listing = download_file(urljoin(base_url, f"{group_path}/")).body.decode()
    assert "demo-lib-1.0.0.jar" in listing
    assert "demo-lib-1.0.0.pom" in listing


@pytest.mark.parallel
def test_unversioned_repository_updates_maven_metadata(
    maven_artifact_api_client,
    maven_repo_api_client,
    random_artifact_factory,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    monitor_task,
):
    """Adding an artifact version to an unversioned repo refreshes maven-metadata.xml."""
    ga_path = f"com/example/{uuid.uuid4().hex}/demo-lib"
    repo = maven_repo_factory(versioned=False)
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)
    metadata_url = urljoin(base_url, f"{ga_path}/maven-metadata.xml")

    def add_version(version):
        artifact = random_artifact_factory(size=64)
        relative_path = f"{ga_path}/{version}/demo-lib-{version}.jar"
        content = maven_artifact_api_client.upload(
            artifact=artifact.pulp_href, relative_path=relative_path
        )
        monitor_task(
            maven_repo_api_client.modify(
                repo.pulp_href, {"add_content_units": [content.pulp_href]}
            ).task
        )

    # The first version shows up in generated metadata.
    add_version("1.0.0")
    first = download_file(metadata_url)
    assert first.response_obj.status == 200
    assert "1.0.0" in first.body.decode()

    # Adding a second version updates the same maven-metadata.xml to list both versions.
    add_version("2.0.0")
    updated = download_file(metadata_url).body.decode()
    assert "1.0.0" in updated
    assert "2.0.0" in updated


@pytest.mark.parallel
def test_unversioned_repository_upload_with_repository(
    maven_artifact_api_client,
    random_artifact_factory,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
):
    """Uploading a MavenArtifact directly to an unversioned repo (one call) serves it."""
    group_path = f"com/example/{uuid.uuid4().hex}/1.0.0"
    repo = maven_repo_factory(versioned=False)
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)

    artifact = random_artifact_factory(size=64)
    relative_path = f"{group_path}/demo-lib-1.0.0.jar"
    # Supplying repository= uploads the content and adds it to the repository in one call.
    content = maven_artifact_api_client.upload(
        artifact=artifact.pulp_href,
        relative_path=relative_path,
        repository=repo.pulp_href,
    )
    assert content.pulp_href is not None

    downloaded = download_file(urljoin(base_url, relative_path))
    assert downloaded.response_obj.status == 200
    assert hashlib.sha256(downloaded.body).hexdigest() == artifact.sha256


@pytest.mark.parallel
def test_unversioned_repository_concurrent_maven_deploy(
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    bindings_cfg,
    pulp_settings,
):
    """Concurrent Maven deploys to the same unversioned repo all succeed and are served.

    The deploy API adds to an unversioned repository within the request without taking an
    exclusive repository lock, so parallel deploys do not serialize behind one another; the path
    index serializes only per relative path. Deploying distinct paths concurrently must therefore
    land every artifact.
    """
    repo = maven_repo_factory(versioned=False)
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)
    auth = (bindings_cfg.username, bindings_cfg.password)
    server = _server_base(bindings_cfg)
    if pulp_settings.DOMAIN_ENABLED:
        deploy_base = f"{server}/pulp/maven/default/{repo.name}"
    else:
        deploy_base = f"{server}/pulp/maven/{repo.name}"

    group = f"com/example/{uuid.uuid4().hex}/demo-lib"
    bodies = {f"{group}/{i}.0.0/demo-lib-{i}.0.0.jar": os.urandom(64) for i in range(1, 9)}

    def put(item):
        path, body = item
        return path, requests.put(f"{deploy_base}/{path}", data=body, auth=auth, verify=False)

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(bodies)) as executor:
        results = list(executor.map(put, bodies.items()))

    for path, response in results:
        assert response.status_code == 201, f"{path}: {response.text}"

    # Every concurrently deployed file is served with the bytes it was deployed with.
    for path, body in bodies.items():
        downloaded = download_file(urljoin(base_url, path))
        assert downloaded.response_obj.status == 200
        assert downloaded.body == body


@pytest.mark.parallel
def test_unversioned_repository_base_version_seeds_content(
    maven_artifact_api_client,
    maven_repo_api_client,
    random_artifact_factory,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    monitor_task,
):
    """Modifying an unversioned repo with a base_version copies artifacts and metadata.

    This is the migration aid: a user switches an existing (versioned) repository's content
    over to an unversioned repository by passing that repository's version as base_version.
    The pre-generated HTML index pages are NOT copied -- the unversioned repo renders listings
    dynamically -- and maven-metadata.xml is regenerated for the seeded artifacts.
    """
    ga_path = f"com/example/{uuid.uuid4().hex}/demo-lib"
    relative_path = f"{ga_path}/1.0.0/demo-lib-1.0.0.jar"

    # Build a versioned repository that holds one artifact version (its finalize generates
    # MavenPackage/MavenMetadata and MavenIndexPage HTML listings).
    source_repo = maven_repo_factory()
    assert source_repo.versioned is True
    artifact = random_artifact_factory(size=64)
    content = maven_artifact_api_client.upload(
        artifact=artifact.pulp_href, relative_path=relative_path
    )
    monitor_task(
        maven_repo_api_client.modify(
            source_repo.pulp_href, {"add_content_units": [content.pulp_href]}
        ).task
    )
    source_repo = maven_repo_api_client.read(source_repo.pulp_href)
    base_version = source_repo.latest_version_href

    # Switch an unversioned repository to that content via base_version.
    repo = maven_repo_factory(versioned=False)
    monitor_task(maven_repo_api_client.modify(repo.pulp_href, {"base_version": base_version}).task)

    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)

    # The seeded artifact is served with the correct bytes.
    downloaded = download_file(urljoin(base_url, relative_path))
    assert downloaded.response_obj.status == 200
    assert hashlib.sha256(downloaded.body).hexdigest() == artifact.sha256

    # maven-metadata.xml was regenerated for the seeded version.
    metadata = download_file(urljoin(base_url, f"{ga_path}/maven-metadata.xml"))
    assert metadata.response_obj.status == 200
    assert "1.0.0" in metadata.body.decode()

    # The directory listing is rendered dynamically and lists the seeded file.
    listing = download_file(urljoin(base_url, f"{ga_path}/1.0.0/")).body.decode()
    assert "demo-lib-1.0.0.jar" in listing


@pytest.mark.parallel
def test_convert_versioned_repository_to_unversioned(
    maven_artifact_api_client,
    maven_repo_api_client,
    random_artifact_factory,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    monitor_task,
    bindings_cfg,
):
    """The convert-to-unversioned API flips a versioned repo and serves its content dynamically."""
    ga_path = f"com/example/{uuid.uuid4().hex}/demo-lib"
    relative_path = f"{ga_path}/1.0.0/demo-lib-1.0.0.jar"

    # Build a versioned repository with one artifact version.
    repo = maven_repo_factory()
    assert repo.versioned is True
    artifact = random_artifact_factory(size=64)
    content = maven_artifact_api_client.upload(
        artifact=artifact.pulp_href, relative_path=relative_path
    )
    monitor_task(
        maven_repo_api_client.modify(
            repo.pulp_href, {"add_content_units": [content.pulp_href]}
        ).task
    )
    repo = maven_repo_api_client.read(repo.pulp_href)
    assert repo.latest_version_href is not None

    # Convert via the API action (not in bindings), then wait for the repository-locked task.
    convert_url = urljoin(_server_base(bindings_cfg), repo.pulp_href) + "convert_to_unversioned/"
    auth = (bindings_cfg.username, bindings_cfg.password)
    response = requests.post(convert_url, auth=auth, verify=False)
    assert response.status_code == 202, response.text
    monitor_task(response.json()["task"])

    # The repository is now unversioned.
    repo = maven_repo_api_client.read(repo.pulp_href)
    assert repo.versioned is False

    # Its content is still served, now dynamically from the path index.
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)
    downloaded = download_file(urljoin(base_url, relative_path))
    assert downloaded.response_obj.status == 200
    assert hashlib.sha256(downloaded.body).hexdigest() == artifact.sha256

    # maven-metadata.xml was regenerated for the seeded content.
    metadata = download_file(urljoin(base_url, f"{ga_path}/maven-metadata.xml"))
    assert metadata.response_obj.status == 200
    assert "1.0.0" in metadata.body.decode()

    # Converting an already-unversioned repository is rejected.
    again = requests.post(convert_url, auth=auth, verify=False)
    assert again.status_code == 400


@pytest.mark.parallel
def test_unversioned_index_pages_match_versioned_path_index(
    maven_artifact_api_client,
    maven_repo_api_client,
    maven_distro_api_client,
    random_artifact_factory,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    monitor_task,
    bindings_cfg,
    pulp_settings,
):
    """Unversioned serving reproduces the index pages of a versioned path_index repository.

    A versioned repository with ``path_index`` enabled pre-generates HTML index pages and
    publishes a binary path index. An unversioned repository instead renders directory
    listings dynamically from pulpcore's content path index. This proves the two produce the
    same browsable tree -- every index page lists the same links -- across both routes to an
    unversioned repository:

    1. seeding a fresh unversioned repository from the versioned repository's latest version
       via ``base_version``; and
    2. converting the versioned repository itself in place via ``convert_to_unversioned``.

    The versioned side builds a Maven ``path_index`` repository, which is only active on an
    S3-backed domain; skip on the filesystem and Azure CI variants (mirrors
    test_path_index_errors.py).
    """
    if pulp_settings.STORAGES["default"]["BACKEND"] not in S3_BACKENDS:
        pytest.skip("Maven path indexes require an S3 storage backend on the domain")

    uid = uuid.uuid4().hex[:8]

    # A versioned repository with the experimental path index enabled.
    source_repo = maven_repo_factory(pulp_labels={"path_index": "true"})
    assert source_repo.versioned is True

    # Ten repository versions, each adding a new artifact version under two separate groups so
    # several nested directories (and therefore several nested index pages) are generated.
    groups = ("com", "org")
    for v in range(1, 11):
        hrefs = []
        for group in groups:
            relative_path = f"{group}/{uid}/lib-{group}/{v}.0/lib-{group}-{v}.0.jar"
            artifact = random_artifact_factory(size=32)
            content = maven_artifact_api_client.upload(
                artifact=artifact.pulp_href, relative_path=relative_path
            )
            hrefs.append(content.pulp_href)
        monitor_task(
            maven_repo_api_client.modify(source_repo.pulp_href, {"add_content_units": hrefs}).task
        )

    source_repo = maven_repo_api_client.read(source_repo.pulp_href)
    base_version = source_repo.latest_version_href

    # Serve the versioned repository and crawl every index page it presents.
    distribution = maven_distribution_factory(repository=source_repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)
    versioned_pages = _crawl_index_links(base_url)
    # Sanity: the tree is genuinely nested (root, group, artifact, and version directories).
    assert any(path.count("/") >= 3 for path in versioned_pages), sorted(versioned_pages)

    # Route 1: a fresh unversioned repository seeded from the versioned repo's latest version.
    new_repo = maven_repo_factory(versioned=False)
    monitor_task(
        maven_repo_api_client.modify(new_repo.pulp_href, {"base_version": base_version}).task
    )
    # Point the same distribution at the unversioned repository.
    monitor_task(
        maven_distro_api_client.partial_update(
            distribution.pulp_href, {"repository": new_repo.pulp_href}
        ).task
    )
    unversioned_pages = _crawl_index_links(base_url)
    assert unversioned_pages == versioned_pages

    # Route 2: convert the original versioned repository in place to unversioned.
    convert_url = (
        urljoin(_server_base(bindings_cfg), source_repo.pulp_href) + "convert_to_unversioned/"
    )
    auth = (bindings_cfg.username, bindings_cfg.password)
    response = requests.post(convert_url, auth=auth, verify=False)
    assert response.status_code == 202, response.text
    monitor_task(response.json()["task"])
    converted = maven_repo_api_client.read(source_repo.pulp_href)
    assert converted.versioned is False
    # Conversion drops the path_index label so the content app serves listings dynamically from
    # the unversioned current state rather than the frozen version-keyed path index.
    assert "path_index" not in (converted.pulp_labels or {})

    # Point the distribution back at the now-unversioned original repository.
    monitor_task(
        maven_distro_api_client.partial_update(
            distribution.pulp_href, {"repository": source_repo.pulp_href}
        ).task
    )
    converted_pages = _crawl_index_links(base_url)
    assert converted_pages == versioned_pages

    # Content added AFTER conversion must appear in the dynamically rendered listings. A stale
    # frozen path index (the pre-conversion behavior) would still serve the old pages and omit
    # this file -- so this also proves the path_index label was effectively removed.
    new_path = f"com/{uid}/lib-com/11.0/lib-com-11.0.jar"
    artifact = random_artifact_factory(size=32)
    content = maven_artifact_api_client.upload(artifact=artifact.pulp_href, relative_path=new_path)
    monitor_task(
        maven_repo_api_client.modify(
            source_repo.pulp_href, {"add_content_units": [content.pulp_href]}
        ).task
    )
    post_write_pages = _crawl_index_links(base_url)
    assert "11.0/" in post_write_pages[f"com/{uid}/lib-com/"]
    assert f"com/{uid}/lib-com/11.0/" in post_write_pages


@pytest.mark.parallel
def test_unversioned_repository_maven_deploy_put(
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    bindings_cfg,
    pulp_settings,
):
    """The maven deploy PUT path adds content to an unversioned repo and refreshes metadata."""
    repo = maven_repo_factory(versioned=False)
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)

    ga = f"com/example/{uuid.uuid4().hex}/demo-lib"
    jar_path = f"{ga}/1.0.0/demo-lib-1.0.0.jar"
    server = _server_base(bindings_cfg)
    if pulp_settings.DOMAIN_ENABLED:
        deploy_base = f"{server}/pulp/maven/default/{repo.name}"
    else:
        deploy_base = f"{server}/pulp/maven/{repo.name}"

    body = os.urandom(64)
    auth = (bindings_cfg.username, bindings_cfg.password)
    put = requests.put(f"{deploy_base}/{jar_path}", data=body, auth=auth, verify=False)
    assert put.status_code == 201, put.text

    # The deployed file is served from the distribution with the uploaded bytes.
    downloaded = download_file(urljoin(base_url, jar_path))
    assert downloaded.response_obj.status == 200
    assert downloaded.body == body

    # finalize generated maven-metadata.xml for the deployed version.
    metadata = download_file(urljoin(base_url, f"{ga}/maven-metadata.xml"))
    assert metadata.response_obj.status == 200
    assert "1.0.0" in metadata.body.decode()
