"""Dynamic maven-metadata.xml for unversioned repositories (pulp/pulp_maven#601, #597).

An unversioned Maven repository serves the artifact-level ``maven-metadata.xml`` generated on
the fly from its live content by the content handler, rather than materializing it as a stored
``MavenMetadata`` content unit. Because it is generated at request time, the document orders
versions per the Maven version specification, so it is served correctly even for version
numbers whose Maven order differs from their lexicographic order.
"""

import hashlib
import time
import uuid
from urllib.parse import urljoin
from xml.etree import ElementTree

import pytest
import urllib3

from pulp_maven.tests.functional.utils import download_file

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


@pytest.mark.parallel
def test_unversioned_metadata_served_dynamically(
    maven_artifact_api_client,
    maven_metadata_api_client,
    maven_repo_api_client,
    random_artifact_factory,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    monitor_task,
):
    """An unversioned repo serves artifact-level maven-metadata.xml dynamically, in Maven order.

    The versions deployed have a Maven order that differs from their lexicographic order, and
    the metadata is NOT materialized as a stored content unit — both assertions fail against the
    current (materialized, lexicographically sorted) behavior.
    """
    unique = uuid.uuid4().hex
    group_id = f"com.example.{unique}"
    artifact_id = "demo-lib"
    ga_path = f"com/example/{unique}/{artifact_id}"

    repo = maven_repo_factory(versioned=False)
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)
    metadata_url = urljoin(base_url, f"{ga_path}/maven-metadata.xml")

    # Deploy versions whose correct Maven order differs from lexicographic order (#597).
    for version in ["1.2.0", "1.10.0", "1.9.0", "2.0-RC1", "2.0"]:
        artifact = random_artifact_factory(size=64)
        content = maven_artifact_api_client.upload(
            artifact=artifact.pulp_href,
            relative_path=f"{ga_path}/{version}/{artifact_id}-{version}.jar",
        )
        monitor_task(
            maven_repo_api_client.modify(
                repo.pulp_href, {"add_content_units": [content.pulp_href]}
            ).task
        )

    downloaded = download_file(metadata_url)
    assert downloaded.response_obj.status == 200
    root = ElementTree.fromstring(downloaded.body)
    assert root.findtext("groupId") == group_id
    assert root.findtext("artifactId") == artifact_id

    versioning = root.find("versioning")
    # Versions are listed in Maven order (ascending), not lexicographic order (#597).
    listed = [v.text for v in versioning.findall("versions/version")]
    assert listed == ["1.2.0", "1.9.0", "1.10.0", "2.0-RC1", "2.0"]
    # latest = highest version; release = highest version that is not a SNAPSHOT.
    assert versioning.findtext("latest") == "2.0"
    assert versioning.findtext("release") == "2.0"

    # The checksum sidecars are served and match the dynamically generated document.
    for ext, hash_func in [
        (".md5", hashlib.md5),
        (".sha1", hashlib.sha1),
        (".sha256", hashlib.sha256),
    ]:
        checksum = download_file(metadata_url + ext)
        assert checksum.response_obj.status == 200
        assert checksum.body.decode().strip() == hash_func(downloaded.body).hexdigest()

    # The artifact-level maven-metadata.xml is generated on the fly, not stored as content.
    stored = maven_metadata_api_client.list(group_id=group_id, artifact_id=artifact_id)
    assert not any(
        m.filename == "maven-metadata.xml" and m.version is None for m in stored.results
    ), "artifact-level maven-metadata.xml must not be materialized for unversioned repositories"


@pytest.mark.parallel
def test_unversioned_metadata_serves_cache_headers(
    maven_artifact_api_client,
    maven_repo_api_client,
    random_artifact_factory,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    monitor_task,
):
    """Dynamically generated metadata (and its sidecars) carry revalidation headers.

    Because the document is produced per request rather than served from a stored file, the
    content handler must attach the caching validators a normal file response would have, so the
    CDN and pulp's content cache can revalidate unchanged metadata instead of regenerating and
    re-sending it: an ``ETag`` over the served bytes, a ``Last-Modified`` derived from the live
    content, and a ``Cache-Control`` that forces revalidation (live content must never be served
    stale). Both the XML document and each checksum sidecar must carry them, and because the
    bytes are deterministic for unchanged content the ETag must be stable across requests.
    """
    unique = uuid.uuid4().hex
    artifact_id = "demo-lib"
    ga_path = f"com/example/{unique}/{artifact_id}"

    repo = maven_repo_factory(versioned=False)
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)
    metadata_url = urljoin(base_url, f"{ga_path}/maven-metadata.xml")

    for version in ["1.0", "2.0"]:
        artifact = random_artifact_factory(size=64)
        content = maven_artifact_api_client.upload(
            artifact=artifact.pulp_href,
            relative_path=f"{ga_path}/{version}/{artifact_id}-{version}.jar",
        )
        monitor_task(
            maven_repo_api_client.modify(
                repo.pulp_href, {"add_content_units": [content.pulp_href]}
            ).task
        )

    document = download_file(metadata_url)
    assert document.response_obj.status == 200
    headers = document.response_obj.headers

    assert headers.get("Cache-Control") == "public, max-age=0, must-revalidate"
    assert headers.get("Last-Modified"), "dynamic metadata must carry a Last-Modified validator"
    # The ETag is the digest of the bytes actually served, quoted per RFC 7232.
    assert headers.get("ETag") == f'"{hashlib.sha256(document.body).hexdigest()}"'

    # Unchanged content regenerates byte-identical bytes, so the validator is stable.
    document_again = download_file(metadata_url)
    assert document_again.response_obj.headers.get("ETag") == headers.get("ETag")

    # Each checksum sidecar carries the same caching contract, with an ETag over its own bytes.
    for ext in [".md5", ".sha1", ".sha256"]:
        sidecar = download_file(metadata_url + ext)
        assert sidecar.response_obj.status == 200
        sidecar_headers = sidecar.response_obj.headers
        assert sidecar_headers.get("Cache-Control") == "public, max-age=0, must-revalidate"
        assert sidecar_headers.get("ETag") == f'"{hashlib.sha256(sidecar.body).hexdigest()}"'


@pytest.mark.parallel
def test_unversioned_metadata_checksum_consistent_across_requests(
    maven_artifact_api_client,
    maven_repo_api_client,
    random_artifact_factory,
    maven_repo_factory,
    maven_distribution_factory,
    distribution_base_url,
    monitor_task,
):
    """A checksum sidecar fetched a second after the document still matches the document.

    A Maven client fetches ``maven-metadata.xml`` and its checksum sidecar as separate requests.
    Because the document is generated at request time, its ``lastUpdated`` stamp (and therefore
    every byte and checksum) must depend only on the live content, not on the wall clock -- or a
    client whose two requests straddle a one-second boundary computes a checksum over a document
    that no longer matches the separately generated sidecar, and checksum verification fails
    (fatally under ``checksumPolicy=fail``). Sleeping past a full second between the two requests
    deterministically crosses that boundary.
    """
    unique = uuid.uuid4().hex
    artifact_id = "demo-lib"
    ga_path = f"com/example/{unique}/{artifact_id}"

    repo = maven_repo_factory(versioned=False)
    distribution = maven_distribution_factory(repository=repo.pulp_href)
    base_url = distribution_base_url(distribution.base_url)
    metadata_url = urljoin(base_url, f"{ga_path}/maven-metadata.xml")

    for version in ["1.0", "2.0"]:
        artifact = random_artifact_factory(size=64)
        content = maven_artifact_api_client.upload(
            artifact=artifact.pulp_href,
            relative_path=f"{ga_path}/{version}/{artifact_id}-{version}.jar",
        )
        monitor_task(
            maven_repo_api_client.modify(
                repo.pulp_href, {"add_content_units": [content.pulp_href]}
            ).task
        )

    document = download_file(metadata_url)
    assert document.response_obj.status == 200

    # The client's two requests straddle a one-second boundary; the content is unchanged between
    # them, so the sidecar must still describe the document the client already downloaded.
    time.sleep(1.1)

    for ext, hash_func in [
        (".md5", hashlib.md5),
        (".sha1", hashlib.sha1),
        (".sha256", hashlib.sha256),
    ]:
        sidecar = download_file(metadata_url + ext)
        assert sidecar.response_obj.status == 200
        assert sidecar.body.decode().strip() == hash_func(document.body).hexdigest(), (
            f"{ext} sidecar does not match a document fetched one second earlier -- "
            f"maven-metadata.xml generation is not deterministic for unchanged content"
        )
