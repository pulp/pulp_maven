import datetime
import hashlib
import logging
import re
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from xml.etree.ElementTree import Element, SubElement, tostring

from asgiref.sync import sync_to_async
from django.db import IntegrityError, connection, transaction
from django.db.models import Exists, OuterRef
from redis.exceptions import RedisError

from pulpcore.plugin.models import (
    Artifact,
    ContentArtifact,
)
from pulpcore.plugin.tasking import add_and_remove

from pulp_maven.app.bloom import (
    BLOOM_FILTER_CONFIG_LABEL,
    add_paths_to_bloom_filter,
    bloom_filter_config_key,
    bloom_filter_key,
    get_redis_connection,
    grown_bloom_filter_capacity,
    mark_bloom_filter_not_ready,
    parse_bloom_filter_config,
    redis_bloom_filter_matches_config,
    replace_bloom_filter,
)
from pulp_maven.app.models import (
    MavenArtifact,
    MavenMetadata,
    MavenPackage,
    MavenRepository,
)
from pulp_maven.app.util import PulpListingParser
from pulp_maven.app.version_utils import bulk_create_content, present_in

log = logging.getLogger(__name__)

METADATA_FILENAMES = [
    "maven-metadata.xml",
    "maven-metadata.xml.md5",
    "maven-metadata.xml.sha1",
    "maven-metadata.xml.sha256",
]
PREFIXES_TXT_FILENAME = ".meta/prefixes.txt"


# Transaction-scoped temp table carrying each unit's original membership timestamp across a
# versioned<->unversioned conversion (PULP-3072). PostgreSQL temp tables are per-session, so
# concurrent conversions in separate worker connections never collide on this name; ON COMMIT DROP
# removes it when the conversion transaction ends.
_MEMBERSHIP_DATES_TEMP_TABLE = "pulp_maven_3072_membership_dates"


def _capture_membership_dates(relationships):
    """Snapshot ``(content_id, original pulp_created)`` for ``relationships`` into a transaction-scoped
    temp table, entirely in the database (PULP-3072).

    ``relationships`` is a ``RepositoryContent`` queryset whose rows carry the authentic membership
    timestamps: the versioned history rows of the base version for the forward conversion, and the
    live unversioned rows for the reverse. The snapshot is taken with a single ``INSERT ... SELECT``
    so none of the -- potentially millions of -- rows is ever materialized in the worker's memory.
    Must be called inside the conversion's ``transaction.atomic()`` block (ON COMMIT DROP binds the
    table's lifetime to that transaction, and the later restore reads it in the same transaction).

    The table is deliberately left unindexed: the restore ``UPDATE`` hash-joins it (a sequential
    scan of the snapshot), so a primary key on ``content_id`` would never be used and its btree would
    add tens of seconds of index-maintenance to the bulk insert at millions of rows. PostgreSQL still
    estimates the snapshot's size from its page count without ANALYZE, so the hash join is chosen
    regardless.
    """
    select_sql, params = relationships.values_list(
        "content_id", "pulp_created"
    ).query.sql_with_params()
    with connection.cursor() as cursor:
        cursor.execute(f"DROP TABLE IF EXISTS {_MEMBERSHIP_DATES_TEMP_TABLE}")
        cursor.execute(
            f"CREATE TEMP TABLE {_MEMBERSHIP_DATES_TEMP_TABLE} "
            "(content_id uuid, pulp_created timestamp with time zone) ON COMMIT DROP"
        )
        cursor.execute(
            f"INSERT INTO {_MEMBERSHIP_DATES_TEMP_TABLE} (content_id, pulp_created) {select_sql}",
            params,
        )


def _restore_membership_dates(repository, added_version=None):
    """Reset ``RepositoryContent.pulp_created`` on freshly-created membership rows to each unit's
    captured original membership time via one set-based ``UPDATE`` (PULP-3072).

    Converting a repository between versioned and unversioned re-creates ``RepositoryContent`` rows
    whose ``pulp_created`` would otherwise default to the conversion time, resetting the packages API
    ``last_updated``/``created_at`` for every affected package. The originals are read from the temp
    table populated by ``_capture_membership_dates``. The rows to fix are the live unversioned rows
    (``version_added IS NULL``) when ``added_version`` is ``None``, or the rows added in
    ``added_version`` (a ``RepositoryVersion``) otherwise. The ``UPDATE`` joins the membership table
    to the snapshot on ``content_id`` -- served by the ``unique_unversioned_repository_content``
    partial index (forward) or the ``repository_id``/``version_added`` indexes (reverse) -- so it is
    a single index-driven pass in the database rather than millions of rows streamed through the
    worker and rewritten batch by batch. Units absent from the snapshot (e.g. index pages, which are
    not carried over) are left untouched. Must run inside the conversion's ``transaction.atomic()``
    block, after ``_capture_membership_dates``.
    """
    if added_version is None:
        predicate = "rc.version_added_id IS NULL"
        predicate_params = []
    elif added_version.pk is None:
        # The delta was empty, so pulpcore discarded the new (empty) RepositoryVersion: there are no
        # newly-added rows to restore.
        return
    else:
        predicate = "rc.version_added_id = %s"
        predicate_params = [added_version.pk]
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            UPDATE core_repositorycontent AS rc
               SET pulp_created = snap.pulp_created
              FROM {_MEMBERSHIP_DATES_TEMP_TABLE} AS snap
             WHERE rc.content_id = snap.content_id
               AND rc.repository_id = %s
               AND {predicate}
               AND rc.pulp_created IS DISTINCT FROM snap.pulp_created
            """,
            [repository.pk, *predicate_params],
        )


def convert_to_unversioned(repository_pk):
    """Convert a versioned MavenRepository into an unversioned one in place.

    Runs under an exclusive repository lock. The repository's current served content (its latest
    complete version) is captured, the repository is flipped to unversioned, and that content is
    seeded as the unversioned current state -- maven artifacts, packages and metadata, but not the
    pre-generated HTML index pages, which an unversioned repository renders dynamically from the
    path index. Existing repository versions are left in place as inert history; unversioned reads
    ignore them (their RepositoryContent rows have version_added set, unlike unversioned rows).

    The repository must not be served or deployed to while this runs. The exclusive task lock does
    not block Maven deploys, which take no repository lock, so a deploy overlapping the conversion
    can succeed and still lose its content. Remove the repository from its distributions before
    converting and add it back once the task finishes.
    """
    from pulp_maven.app.models import _conversion_ctx

    repository = MavenRepository.objects.get(pk=repository_pk)
    if not repository.versioned:
        raise ValueError("Repository is already unversioned.")
    # Capture the served content before flipping: latest_version() returns a RepositoryMembership
    # once the repository is unversioned, so the RepositoryVersion must be read while still versioned.
    base_version = repository.latest_version()
    # Drop the experimental `path_index` label: it selects the version-keyed path index subsystem,
    # which only resolves complete RepositoryVersions. The converted repository keeps its old
    # versions as inert history, so leaving the label set would make the content app keep serving
    # index pages from the frozen path index of the latest old version instead of rendering them
    # dynamically from the (now authoritative) unversioned current state.
    pulp_labels = dict(repository.pulp_labels or {})
    pulp_labels.pop("path_index", None)
    # Flip and seed atomically so a seed failure rolls the flip back: otherwise the repository is
    # left unversioned but empty, and a retry hits the "already unversioned" guard and can never
    # recover. The guard above and base_version are read before the block, while still versioned.
    with transaction.atomic():
        # Snapshot each unit's original membership timestamp before seeding re-creates its
        # RepositoryContent row (PULP-3072): the seeded rows would otherwise default pulp_created to
        # the conversion time. Captured into a transaction-scoped temp table so the restore scales to
        # millions of artifacts without materializing them in the memory-limited worker. Taken inside
        # the atomic block because the temp table's ON COMMIT DROP binds it to this transaction, and
        # from the base version's history rows, which the flip below does not touch.
        _capture_membership_dates(base_version._content_relationships())
        # Repository.save() has a BEFORE_UPDATE lifecycle hook that forbids changing `versioned`
        # after creation. This conversion deliberately flips it, so bypass the hook with a direct
        # UPDATE and mirror the changes on the in-memory instance for new_version() below.
        MavenRepository.objects.filter(pk=repository.pk).update(
            versioned=False, pulp_labels=pulp_labels
        )
        repository.versioned = False
        repository.pulp_labels = pulp_labels
        # The maven new_version(base_version=...) override seeds the unversioned current state from
        # the version's content (excluding MavenIndexPage). _conversion_ctx tells
        # finalize_new_version to skip packages/metadata regeneration: the maven-metadata.xml and
        # package units are carried over from the versioned version verbatim (they were produced by
        # the same generator at the last deploy), so regenerating them is redundant and, at millions
        # of artifacts, would dominate the conversion.
        _conversion_ctx.active = True
        try:
            with repository.new_version(base_version=base_version):
                pass
        finally:
            _conversion_ctx.active = False
        # Preserve the original membership timestamps on the seeded unversioned rows so the
        # conversion is transparent to packages API consumers (PULP-3072).
        _restore_membership_dates(repository)


def convert_to_versioned(repository_pk):
    """Convert an unversioned MavenRepository back into a versioned one in place.

    The inverse of ``convert_to_unversioned``. A new ``RepositoryVersion`` is built from the
    repository's current live membership by applying only the post-conversion *delta* on top of the
    pre-conversion latest version, so the work scales with the number of changes rather than the
    repository size:

    - The pre-conversion latest version is the base; its content -- including its ``MavenIndexPage``
      directory listings -- carries forward into the new version.
    - Content added while unversioned (``added``) is added; content removed while unversioned
      (``removed``, excluding index pages so they carry forward) is tombstoned. This correctly
      handles the subtle case where a package removed after the forward conversion must not reappear:
      ``remove_content`` tombstones the base's carry-forward row rather than leaving it live.
    - maven-metadata.xml and packages are already present in the carried content, so their
      regeneration is skipped (``_conversion_ctx``); index pages are regenerated only for the
      directories touched by the delta (``finalize_new_version`` auto-scopes them and rebuilds from
      the carried-forward pages).

    The delta is computed with ``Exists``/``~Exists`` subqueries, never a ``pk__in`` over the full
    live set, so it does not hit PostgreSQL's bind-parameter cap on large repositories.

    A repository created unversioned that never had a repository version (GitHub #609) has no base to
    build on. In that case the entire live content becomes the first version's content on top of a
    freshly created empty version 0, so the result is indistinguishable from a repository that was
    created versioned.

    The repository must not be served or deployed to while this runs. The exclusive task lock does
    not block Maven deploys, which take no repository lock, so a deploy overlapping the conversion
    can succeed and still lose its content. Remove the repository from its distributions before
    converting and add it back once the task finishes.
    """
    from pulpcore.plugin.models import (
        Content,
        RepositoryContent,
        RepositoryContentArtifact,
    )

    from pulp_maven.app.models import MavenIndexPage, _conversion_ctx

    repository = MavenRepository.objects.get(pk=repository_pk)
    if repository.versioned:
        raise ValueError("Repository is already versioned.")
    base = repository.versions.complete().order_by("number").last()

    # Post-conversion delta, expressed as subqueries so neither the live set nor the base set is
    # ever materialized into a pk__in (which would exceed PostgreSQL's 65535-parameter cap at scale).
    live_rel = RepositoryContent.objects.filter(
        repository_id=repository.pk, version_added__isnull=True, content_id=OuterRef("pk")
    )
    if base is None:
        # Born-unversioned repository (GitHub #609): no base version. Every live unit is "added"
        # into the first version and nothing is removed; the empty version 0 baseline is created in
        # the atomic block below so the live content lands in version 1.
        added = Content.objects.filter(Exists(live_rel))
        removed = Content.objects.none()
    else:
        base_rel = base._content_relationships().filter(content_id=OuterRef("pk"))
        added = Content.objects.filter(Exists(live_rel)).filter(~Exists(base_rel))
        removed = (
            Content.objects.filter(Exists(base_rel))
            .filter(~Exists(live_rel))
            .exclude(pulp_type=MavenIndexPage.get_pulp_type())
        )

    # Flip and rebuild atomically so a failure rolls the flip back: otherwise the repository is left
    # versioned without a version reflecting its content, and a retry hits the "already versioned"
    # guard and can never recover. The guards and base are read before the block.
    with transaction.atomic():
        # Repository.save() has a BEFORE_UPDATE lifecycle hook that forbids changing `versioned`
        # after creation. This conversion deliberately flips it, so bypass the hook with a direct
        # UPDATE, then refresh_from_db() to load versioned=True AND reset the lifecycle change
        # snapshot -- otherwise the repository.save() that new_version() performs would see
        # `versioned` as changed and trip the hook.
        MavenRepository.objects.filter(pk=repository.pk).update(versioned=True)
        repository.refresh_from_db()
        if base is None:
            # The repository was created unversioned and never had a version 0 (GitHub #609): maven
            # skips create_initial_version() for unversioned repositories. Create the empty version 0
            # baseline now (it advances next_version to 1) so the live content, carried by the
            # new_version() below, lands in version 1 -- matching every other versioned repository.
            repository.create_initial_version()
        # new_version() seeds content_ids from the base version (so its content, including index
        # pages, carries forward); add/remove apply only the delta. _conversion_ctx tells
        # finalize_new_version to skip packages/metadata regeneration (carried over verbatim).
        _conversion_ctx.active = True
        try:
            with repository.new_version() as new_version:
                new_version.add_content(added)
                new_version.remove_content(removed)
                # Snapshot the original membership timestamps of the live unversioned rows before they
                # are deleted (PULP-3072): the delta content (``added``) gets brand-new
                # version_added=new_version rows whose pulp_created would default to the conversion
                # time, resetting the packages API last_updated/created_at for those packages. Into a
                # transaction-scoped temp table so it scales without materializing the live set.
                _capture_membership_dates(
                    RepositoryContent.objects.filter(
                        repository_id=repository.pk, version_added__isnull=True
                    )
                )
                # Drop the live membership rows (version_added IS NULL) here, inside the version
                # block and before finalize. add_content/remove_content evaluate their querysets
                # immediately, so the delta is already applied. If these rows survived into finalize,
                # the repository is already versioned, so remove_duplicates' present_in() matches
                # them (version_removed IS NULL, and not excluded by version_added=new_version) and
                # removes every newly carried MavenMetadata unit as a duplicate of its own live row,
                # leaving each changed GA with no maven-metadata.xml.
                RepositoryContent.objects.filter(
                    repository_id=repository.pk, version_added__isnull=True
                ).delete()
        finally:
            _conversion_ctx.active = False
        # Restore the original membership timestamps on the delta rows added into the new version, so
        # content added while unversioned keeps its original packages API timestamp (PULP-3072).
        # Carried-forward rows keep their own (earlier) pulp_created and are not matched here.
        _restore_membership_dates(repository, added_version=new_version)
        # Drop the now-superseded unversioned-only path index. It is ignored by versioned serving
        # but stale.
        # Delete the path index directory (is_dir=True) rows before the file (is_dir=False) rows.
        # The refcount-maintenance trigger (rca_maintain_dirs_delete_trigger) fires FOR EACH ROW only
        # on file-row deletes; for each one it walks the ancestor directories decrementing child_count
        # and deleting any that reach zero. Deleting the whole index in one statement therefore does,
        # per file row, an ancestor walk plus cascade deletes, with every file under a common ancestor
        # contending on the same near-root directory rows -- O(rows x depth) at millions of artifacts.
        # With the directory rows already gone, each file-row delete finds no parent to update and the
        # trigger EXITs after a single no-op probe: no walk, no cascade, no hot-row contention.
        rca = RepositoryContentArtifact.objects.filter(repository_id=repository.pk)
        rca.filter(is_dir=True).delete()
        rca.filter(is_dir=False).delete()


def _compute_prefix(group_id):
    """Return the repository prefix for a Maven group ID.

    The prefix is the first two slash-separated segments of the group path,
    or the full path if the group ID has fewer than two segments.

    Examples:
        com.fasterxml.jackson.core -> /com/fasterxml
        com.springframework.boot   -> /com/springframework
        commons-fileupload         -> /commons-fileupload
    """
    group_path = group_id.replace(".", "/")
    segments = group_path.split("/")
    if len(segments) >= 2:
        return f"/{segments[0]}/{segments[1]}"
    return f"/{group_path}"


def _save_prefixes_txt(prefixes, pulp_domain):
    """Build .meta/prefixes.txt content, save as MavenMetadata, return list of PKs."""
    # This magic header is a format marker. First line MUST be exactly this string.
    # Maven clients look for this exact string to confirm the file is a valid
    # prefixes list (not an HTML error page, etc).
    # "2.0" is the format version from the Sonatype spec.
    # The "##" prefix means it's treated as a comment/header by parsers, not as
    # a prefix entry.
    lines = ["## repository-prefixes/2.0"] + sorted(prefixes)
    content_bytes = ("\n".join(lines) + "\n").encode("utf-8")

    artifact = _save_artifact(content_bytes, pulp_domain)

    metadata_content = MavenMetadata(
        group_id="",
        artifact_id="",
        version=None,
        filename=PREFIXES_TXT_FILENAME,
        sha256=artifact.sha256,
        _pulp_domain=pulp_domain,
    )

    try:
        with transaction.atomic():
            metadata_content.save()
    except IntegrityError:
        metadata_content = MavenMetadata.objects.get(
            group_id="",
            artifact_id="",
            version=None,
            filename=PREFIXES_TXT_FILENAME,
            sha256=artifact.sha256,
            _pulp_domain=pulp_domain,
        )

    try:
        with transaction.atomic():
            ContentArtifact.objects.create(
                artifact=artifact,
                content=metadata_content,
                relative_path=PREFIXES_TXT_FILENAME,
            )
    except IntegrityError:
        pass

    return [metadata_content.pk]


def _save_artifact(content_bytes, pulp_domain):
    """Write bytes to a temp file and create a Pulp Artifact via init_and_validate."""
    with tempfile.NamedTemporaryFile() as tmp:
        tmp.write(content_bytes)
        tmp.flush()
        artifact = Artifact.init_and_validate(tmp.name)
        artifact.pulp_domain = pulp_domain
        try:
            with transaction.atomic():
                artifact.save()
        except IntegrityError:
            artifact = Artifact.objects.get(
                sha256=artifact.sha256,
                pulp_domain=pulp_domain,
            )
    return artifact


def _save_artifacts_batch(pages, pulp_domain):
    """Save a collection of (dir_path, html_bytes) pairs as Artifacts.

    Follows the same pattern as pulpcore's sync pipeline ArtifactSaver stage:
    batch-query which sha256 digests already exist, then only open temp files
    for genuinely new content.  This avoids the file-descriptor accumulation that
    occurs when checking existence one-at-a-time in a tight loop — existing
    artifacts are returned with zero file opens.

    Args:
        pages: iterable of (dir_path, html_bytes) pairs.
        pulp_domain: the Domain instance to scope Artifacts to.

    Returns:
        dict mapping dir_path -> Artifact.
    """
    # Map each unique sha256 to one representative (dir_path, html_bytes).
    # Multiple directories can share the same sha256 (identical listings).
    sha256_to_repr: dict = {}
    dir_to_sha256: dict = {}
    for dir_path, html_bytes in pages:
        digest = hashlib.sha256(html_bytes).hexdigest()
        dir_to_sha256[dir_path] = digest
        if digest not in sha256_to_repr:
            sha256_to_repr[digest] = (dir_path, html_bytes)

    # Batch-check existence — one DB query per 1 000 sha256s to keep
    # the IN clause at a manageable size.
    sha256_to_artifact: dict = {}
    all_digests = list(sha256_to_repr.keys())
    for i in range(0, len(all_digests), 1000):
        for artifact in Artifact.objects.filter(
            sha256__in=all_digests[i : i + 1000],
            pulp_domain=pulp_domain,
        ):
            sha256_to_artifact[artifact.sha256] = artifact

    # Prepare only the artifacts that do not already exist, in parallel. Database
    # insertion remains batched in the calling thread.
    new_items = [
        (digest, html_bytes)
        for digest, (_, html_bytes) in sha256_to_repr.items()
        if digest not in sha256_to_artifact
    ]
    if new_items:
        from pulpcore.plugin.util import get_domain, set_domain

        # ContextVar values (including the domain set by pulpcore's task runner) do
        # NOT propagate to ThreadPoolExecutor worker threads.  Capture the domain in
        # the calling thread and set it explicitly at the start of each worker.
        # Context.run() cannot be used here: a single Context object cannot be
        # entered concurrently by multiple threads (raises "cannot enter context:
        # already entered" when more than one worker fires at the same time).
        current_domain = get_domain()

        pending_artifacts = []

        def flush_pending():
            pending_artifacts.sort(key=lambda artifact: artifact.sha256)
            try:
                artifacts = Artifact.objects.bulk_get_or_create(pending_artifacts)
                sha256_to_artifact.update({artifact.sha256: artifact for artifact in artifacts})
            finally:
                # bulk_create bypasses Artifact.save(), including its file cleanup.
                for artifact in pending_artifacts:
                    artifact.file.close()
                pending_artifacts.clear()

        with tempfile.TemporaryDirectory() as temp_dir:

            def _upload(digest, html_bytes):
                set_domain(current_domain)
                with tempfile.NamedTemporaryFile(dir=temp_dir, delete=False) as tmp:
                    tmp.write(html_bytes)
                    tmp.flush()
                    artifact = Artifact.init_and_validate(
                        tmp.name,
                        expected_digests={"sha256": digest},
                    )
                artifact.pulp_domain = pulp_domain
                return artifact

            with ThreadPoolExecutor(max_workers=10) as pool:
                futures = {pool.submit(_upload, digest, data) for digest, data in new_items}
                for future in as_completed(futures):
                    pending_artifacts.append(future.result())
                    if len(pending_artifacts) >= 500:
                        flush_pending()

            if pending_artifacts:
                flush_pending()

    return {dir_path: sha256_to_artifact[digest] for dir_path, digest in dir_to_sha256.items()}


def _parse_index_pages(page_sources):
    """Return parsed entries and failures keyed by digest for index page Artifacts."""
    from pulpcore.plugin.util import get_domain, set_domain

    # Artifact files resolve their storage via the current domain ContextVar, which
    # does NOT propagate to ThreadPoolExecutor workers. Without this, every read in a
    # non-default domain with its own storage hits the default domain's backend.
    current_domain = get_domain()

    def parse_page(digest, artifact):
        set_domain(current_domain)
        parser = PulpListingParser()
        with artifact.file.open("rb") as handle:
            parser.feed(handle.read().decode("utf-8"))
        parser.close()
        return digest, parser.entries

    result = {}
    failures = {}
    with ThreadPoolExecutor(max_workers=10) as pool:
        futures = {
            pool.submit(parse_page, digest, artifact): digest for digest, artifact in page_sources
        }
        for future in as_completed(futures):
            digest = futures[future]
            try:
                _, entries = future.result()
            except Exception as exc:
                failures[digest] = exc
            else:
                result[digest] = entries

    return result, failures


async def aadd_and_remove(*args, **kwargs):
    return await sync_to_async(add_and_remove)(*args, **kwargs)


def _add_and_remove_skip_metadata(*args, **kwargs):
    """Wrapper around add_and_remove that skips metadata generation."""
    from pulp_maven.app.models import _pull_through_ctx

    _pull_through_ctx.active = True
    try:
        return add_and_remove(*args, **kwargs)
    finally:
        _pull_through_ctx.active = False


async def pull_through_aadd_and_remove(*args, **kwargs):
    """Async add_and_remove that skips metadata generation for pull-through content."""
    return await sync_to_async(_add_and_remove_skip_metadata)(*args, **kwargs)


def repair_metadata(repository_pk):
    """
    Regenerate all maven-metadata.xml and checksum files for a repository.

    Scans every MavenArtifact in the latest version, groups them by
    (group_id, artifact_id), and creates a new repository version with
    fresh metadata replacing any stale entries.

    Args:
        repository_pk (str): Primary key of the MavenRepository.
    """
    repository = MavenRepository.objects.get(pk=repository_pk)
    latest_version = repository.latest_version()

    if not latest_version:
        return

    all_pairs = defaultdict(set)
    for row in (
        MavenArtifact.objects.filter(pk__in=latest_version.content)
        .values("group_id", "artifact_id", "version")
        .distinct()
    ):
        all_pairs[(row["group_id"], row["artifact_id"])].add(row["version"])

    has_metadata = MavenMetadata.objects.filter(
        pk__in=latest_version.content,
        filename__in=METADATA_FILENAMES,
    ).exists()
    has_prefixes_txt = MavenMetadata.objects.filter(
        pk__in=latest_version.content,
        filename=PREFIXES_TXT_FILENAME,
    ).exists()

    if not all_pairs and not has_metadata and not has_prefixes_txt:
        return

    from pulp_maven.app.models import _pull_through_ctx

    _pull_through_ctx.active = True
    try:
        with repository.new_version() as new_version:
            entries = [
                _metadata_entry(group_id, artifact_id, sorted(version_set))
                for (group_id, artifact_id), version_set in all_pairs.items()
                if version_set
            ]
            snapshot_filenames = defaultdict(list)
            for group_id, artifact_id, version, filename in (
                MavenArtifact.objects.filter(
                    pk__in=latest_version.content, version__endswith="-SNAPSHOT"
                )
                .values_list("group_id", "artifact_id", "version", "filename")
                .iterator()
            ):
                snapshot_filenames[(group_id, artifact_id, version)].append(filename)
            entries.extend(
                _version_level_metadata_entry(*gav, filenames)
                for gav, filenames in snapshot_filenames.items()
            )
            new_metadata_pks = _save_metadata_batch(entries, repository.pulp_domain)

            new_pks = set(new_metadata_pks)

            # Remove metadata for (group_id, artifact_id) pairs that no
            # longer have any MavenArtifact in the repository, regardless
            # of the metadata's version field.
            orphaned = MavenMetadata.objects.filter(
                pk__in=new_version.content,
                filename__in=METADATA_FILENAMES,
            ).exclude(
                Exists(
                    MavenArtifact.objects.filter(
                        present_in(new_version),
                        group_id=OuterRef("group_id"),
                        artifact_id=OuterRef("artifact_id"),
                    )
                )
            )
            new_version.remove_content(orphaned)

            # Remove stale repo-level metadata for active pairs.
            stale = MavenMetadata.objects.filter(
                pk__in=new_version.content,
                version=None,
                filename__in=METADATA_FILENAMES,
            ).exclude(pk__in=new_pks)
            new_version.remove_content(stale)

            # Remove stale version-level SNAPSHOT metadata for active pairs.
            stale_version = MavenMetadata.objects.filter(
                pk__in=new_version.content,
                version__endswith="-SNAPSHOT",
                filename__in=METADATA_FILENAMES,
            ).exclude(pk__in=new_pks)
            new_version.remove_content(stale_version)

            already_present = set(
                new_version.content.filter(pk__in=new_pks).values_list("pk", flat=True)
            )
            pks_to_add = new_pks - already_present
            if pks_to_add:
                new_version.add_content(MavenMetadata.objects.filter(pk__in=pks_to_add))

            # --- prefixes.txt ---
            # Remove any existing prefixes.txt (may be stale or orphaned)
            stale_prefixes_pks = list(
                MavenMetadata.objects.filter(
                    pk__in=new_version.content,
                    filename=PREFIXES_TXT_FILENAME,
                ).values_list("pk", flat=True)
            )
            if stale_prefixes_pks:
                new_version.remove_content(MavenMetadata.objects.filter(pk__in=stale_prefixes_pks))

            # Rebuild from all group_ids in the repository.
            all_group_ids = {gid for gid, _ in all_pairs}
            all_prefixes = {_compute_prefix(gid) for gid in all_group_ids}
            if all_prefixes:
                prefixes_pks = _save_prefixes_txt(all_prefixes, repository.pulp_domain)
                already_present = set(
                    new_version.content.filter(pk__in=prefixes_pks).values_list("pk", flat=True)
                )
                pks_to_add = set(prefixes_pks) - already_present
                if pks_to_add:
                    new_version.add_content(MavenMetadata.objects.filter(pk__in=pks_to_add))
    finally:
        _pull_through_ctx.active = False

    log.info(
        "Repaired metadata: repository=%s, pairs=%d",
        repository.name,
        len(all_pairs),
    )


def repair_index_pages(repository_pk):
    """Generate (or regenerate) HTML index pages for every directory in the latest version.

    Scans every non-index ContentArtifact path in the latest repository version, derives
    the full set of ancestor directory paths, and creates a new repository version with
    fresh ``MavenIndexPage`` content units for all of them — replacing any stale pages.

    This is a one-time catch-up for repositories created before the pre-generation feature
    was deployed.  After this task completes every directory URL in the repository will be
    served by a pre-generated page rather than the on-demand fallback.

    Args:
        repository_pk (str): Primary key of the MavenRepository.
    """
    from pulp_maven.app.models import MavenIndexPage, _pull_through_ctx

    repository = MavenRepository.objects.get(pk=repository_pk)
    if not repository.versioned:
        # Unversioned repositories render directory pages dynamically from the path index and hold
        # no stored MavenIndexPage units; adding them is meaningless. The viewset rejects this
        # action, but guard here too so any other caller is protected.
        raise ValueError(
            "Index pages are rendered dynamically for unversioned repositories; "
            "there is nothing to repair."
        )
    latest_version = repository.latest_version()

    if not latest_version:
        return

    # Derive all ancestor directory paths from every non-index ContentArtifact.
    all_paths = set()
    for (relative_path,) in (
        ContentArtifact.objects.filter(
            content__in=latest_version.content,
        )
        .exclude(
            content__pulp_type="maven.index-page",
        )
        .values_list("relative_path")
    ):
        parts = relative_path.split("/")
        for i in range(len(parts)):
            all_paths.add("" if i == 0 else "/".join(parts[:i]) + "/")

    if not all_paths:
        log.info(
            "repair_index_pages: repository=%s has no content — nothing to do",
            repository.name,
        )
        return

    _pull_through_ctx.active = True
    try:
        with repository.new_version() as new_version:
            # Drop every existing index page so we start clean.
            stale = MavenIndexPage.objects.filter(pk__in=new_version.content)
            if stale.exists():
                new_version.remove_content(stale)

            # Regenerate pages for every directory using the shared implementation.
            repository._generate_index_pages(new_version, affected_paths=all_paths)
    finally:
        _pull_through_ctx.active = False

    log.info(
        "Repaired index pages: repository=%s, directories=%d",
        repository.name,
        len(all_paths),
    )


def _metadata_files(group_id, artifact_id, version, base_path, metadata_xml):
    """Yield (coordinates, filename, relative_path, bytes) for a metadata file and its checksums."""
    coordinates = (group_id, artifact_id, version)
    yield coordinates, "maven-metadata.xml", base_path, metadata_xml
    for algorithm in ("md5", "sha1", "sha256"):
        checksum = hashlib.new(algorithm, metadata_xml).hexdigest().encode("utf-8")
        yield coordinates, f"maven-metadata.xml.{algorithm}", f"{base_path}.{algorithm}", checksum


def _save_metadata_batch(entries, pulp_domain):
    """Save maven-metadata.xml files and their checksums as MavenMetadata content in bulk.

    Args:
        entries: iterable of (group_id, artifact_id, version, base_path, metadata_xml).
        pulp_domain: the Domain to create the content in.

    Returns:
        A list of MavenMetadata primary keys, existing units included.
    """
    files = [file for entry in entries for file in _metadata_files(*entry)]
    pks = []
    for start in range(0, len(files), 4000):
        chunk = files[start : start + 4000]
        artifacts = _save_artifacts_batch(((path, data) for _, _, path, data in chunk), pulp_domain)
        sha256s = list({artifact.sha256 for artifact in artifacts.values()})
        existing = {
            (group_id, artifact_id, version, filename, sha256): pk
            for group_id, artifact_id, version, filename, sha256, pk in MavenMetadata.objects.filter(
                _pulp_domain=pulp_domain, sha256__in=sha256s
            ).values_list("group_id", "artifact_id", "version", "filename", "sha256", "pk")
        }
        units = {}
        for (group_id, artifact_id, version), filename, path, _ in chunk:
            key = (group_id, artifact_id, version, filename, artifacts[path].sha256)
            if key not in existing and key not in units:
                units[key] = MavenMetadata(
                    group_id=group_id,
                    artifact_id=artifact_id,
                    version=version,
                    filename=filename,
                    sha256=key[-1],
                    _pulp_domain=pulp_domain,
                    pulp_domain=pulp_domain,
                )
        for key, unit in zip(units, bulk_create_content(units.values())):
            existing[key] = unit.pk

        content_artifacts = {}
        for (group_id, artifact_id, version), filename, path, _ in chunk:
            pk = existing[(group_id, artifact_id, version, filename, artifacts[path].sha256)]
            content_artifacts[(pk, path)] = ContentArtifact(
                artifact=artifacts[path], content_id=pk, relative_path=path
            )
            pks.append(pk)
        for content_id, path in ContentArtifact.objects.filter(
            content_id__in={pk for pk, _ in content_artifacts}
        ).values_list("content_id", "relative_path"):
            content_artifacts.pop((content_id, path), None)
        # A stable insert order avoids deadlocks with concurrent tasks. ContentArtifact.sort_key
        # would fetch each unit's content, so sort on the (content, path) key instead.
        ContentArtifact.objects.bulk_get_or_create(
            content_artifacts[key] for key in sorted(content_artifacts, key=str)
        )
    return pks


def _metadata_entry(group_id, artifact_id, versions):
    """Return the _save_metadata_batch entry for a repo-level maven-metadata.xml."""
    metadata_xml = _build_maven_metadata_xml(group_id, artifact_id, versions)
    base_path = f"{group_id.replace('.', '/')}/{artifact_id}/maven-metadata.xml"
    return group_id, artifact_id, None, base_path, metadata_xml


def _version_level_metadata_entry(group_id, artifact_id, version, filenames):
    """Return the _save_metadata_batch entry for a SNAPSHOT version's maven-metadata.xml."""
    metadata_xml = _build_version_level_metadata_xml(group_id, artifact_id, version, filenames)
    base_path = f"{group_id.replace('.', '/')}/{artifact_id}/{version}/maven-metadata.xml"
    return group_id, artifact_id, version, base_path, metadata_xml


def _build_maven_metadata_xml(group_id, artifact_id, versions):
    """Build a maven-metadata.xml listing all versions for an artifact."""
    root = Element("metadata")
    SubElement(root, "groupId").text = group_id
    SubElement(root, "artifactId").text = artifact_id

    versioning = SubElement(root, "versioning")
    latest = versions[-1] if versions else ""
    release = next((v for v in reversed(versions) if not v.endswith("-SNAPSHOT")), "")
    SubElement(versioning, "latest").text = latest
    SubElement(versioning, "release").text = release

    versions_elem = SubElement(versioning, "versions")
    for v in versions:
        SubElement(versions_elem, "version").text = v

    now = datetime.datetime.now(datetime.timezone.utc)
    SubElement(versioning, "lastUpdated").text = now.strftime("%Y%m%d%H%M%S")

    return (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        + tostring(root, encoding="unicode").encode("utf-8")
        + b"\n"
    )


def _parse_extension_and_classifier(filename, artifact_id, version):
    """Extract extension and optional classifier from a Maven filename."""
    prefix = f"{artifact_id}-{version}"
    if not filename.startswith(prefix):
        ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
        return ext, None
    remainder = filename[len(prefix) :]
    if remainder.startswith("-"):
        remainder = remainder[1:]
        if "." in remainder:
            classifier, extension = remainder.split(".", 1)
        else:
            classifier = remainder
            extension = ""
        return extension, classifier
    elif remainder.startswith("."):
        return remainder[1:], None
    else:
        ext = filename.rsplit(".", 1)[-1] if "." in filename else ""
        return ext, None


# Checksum sidecars are fetched next to the file they describe; Maven never lists them
# as snapshot versions of their own.
CHECKSUM_EXTENSIONS = (".md5", ".sha1", ".sha256", ".sha512")


def _snapshot_file_version(filename, artifact_id, version):
    """Split a SNAPSHOT file name into the version it carries and the rest of the name.

    Maven 3 and Gradle deploy SNAPSHOT files under a unique name, with the "SNAPSHOT"
    of the version replaced by a timestamp and a build number
    (``lib-1.0-20250801.082604-1.jar``); sbt and older Maven keep ``SNAPSHOT``
    (``lib-1.0-SNAPSHOT.jar``). Returns ``(file_version, timestamp, build_number)``,
    with timestamp and build number None for a non-unique name.
    """
    base = version[: -len("SNAPSHOT")]
    match = re.match(
        re.escape(f"{artifact_id}-{base}") + r"(\d{8}\.\d{6})-(\d+)(?=[-.]|$)", filename
    )
    if match:
        timestamp, build_number = match.group(1), int(match.group(2))
        return f"{base}{timestamp}-{build_number}", timestamp, build_number
    return version, None, None


def _build_version_level_metadata_xml(group_id, artifact_id, version, filenames):
    """Build a version-level maven-metadata.xml for a SNAPSHOT version.

    Each file is listed under the version its name carries, so a client resolving the
    SNAPSHOT asks for a file that exists: the timestamped name for a unique snapshot,
    the plain ``-SNAPSHOT`` name otherwise. When several builds of the same file are
    present, the newest one is listed.
    """
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S")

    newest = {}
    for fname in filenames:
        if fname.endswith(CHECKSUM_EXTENSIONS):
            continue
        file_version, timestamp, build_number = _snapshot_file_version(
            fname, artifact_id, version
        )
        extension, classifier = _parse_extension_and_classifier(fname, artifact_id, file_version)
        order = (timestamp or "", build_number or 0)
        key = (classifier or "", extension)
        if key not in newest or order > newest[key][0]:
            updated = timestamp.replace(".", "") if timestamp else now
            newest[key] = (order, classifier, extension, file_version, updated)

    root = Element("metadata")
    SubElement(root, "groupId").text = group_id
    SubElement(root, "artifactId").text = artifact_id
    SubElement(root, "version").text = version

    versioning = SubElement(root, "versioning")

    snapshot = SubElement(versioning, "snapshot")
    latest = max((entry[0] for entry in newest.values()), default=("", 0))
    if latest[0]:
        SubElement(snapshot, "timestamp").text = latest[0]
        SubElement(snapshot, "buildNumber").text = str(latest[1])
    else:
        SubElement(snapshot, "localCopy").text = "true"

    sv_list = SubElement(versioning, "snapshotVersions")
    for _, classifier, extension, file_version, updated in sorted(
        newest.values(), key=lambda entry: (entry[1] or "", entry[2])
    ):
        sv = SubElement(sv_list, "snapshotVersion")
        if classifier:
            SubElement(sv, "classifier").text = classifier
        SubElement(sv, "extension").text = extension
        SubElement(sv, "value").text = file_version
        SubElement(sv, "updated").text = updated

    last_updated = max((entry[4] for entry in newest.values()), default=now)
    SubElement(versioning, "lastUpdated").text = last_updated

    return (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        + tostring(root, encoding="unicode").encode("utf-8")
        + b"\n"
    )


def _generate_bloom_filter(repository, version):
    """
    Generate the Bloom filter for the repository if configured.

    The Bloom filter is stored in Redis and enabled by the label
        `pulp_maven.bloom : <est_num_items>,<false_positive_rate>`

    Rebuild the filter if it is missing, its configuration changed, or its capacity is exhausted.
    """
    parsed_config = parse_bloom_filter_config(repository)
    if parsed_config is None:
        return
    est_num_items, false_positive_rate = parsed_config
    normalized_config = f"{est_num_items},{false_positive_rate}"

    redis = get_redis_connection()
    if redis is None:
        log.warning(
            "Redis is not configured; Bloom filter for repository %s was not updated",
            repository.name,
        )
        return

    try:
        filter_matches_config = redis_bloom_filter_matches_config(
            redis, repository, normalized_config
        )
        if filter_matches_config:
            mark_bloom_filter_not_ready(redis, repository)
            num_content = ContentArtifact.objects.filter(content__in=version.content).count()
            if num_content < est_num_items:
                # Add the new content to the bloom filter
                paths = ContentArtifact.objects.filter(content__in=version.added()).values_list(
                    "relative_path", flat=True
                )
                add_paths_to_bloom_filter(redis, bloom_filter_key(repository), paths.iterator())
                redis.set(bloom_filter_config_key(repository), normalized_config)
                return

            # Grow by 50 percent so large repositories do not rebuild too frequently.
            est_num_items = grown_bloom_filter_capacity(num_content)

        if not filter_matches_config:
            num_content = ContentArtifact.objects.filter(content__in=version.content).count()
            if num_content >= est_num_items:
                est_num_items = grown_bloom_filter_capacity(num_content)

        mark_bloom_filter_not_ready(redis, repository)

        paths = ContentArtifact.objects.filter(content__in=version.content).values_list(
            "relative_path", flat=True
        )
        replace_bloom_filter(
            redis,
            repository,
            est_num_items,
            false_positive_rate,
            paths.iterator(),
        )
    except (RedisError, TypeError):
        log.warning("Unable to update Redis Bloom filter for repository %s", repository.name)
        return

    new_config = f"{est_num_items},{false_positive_rate}"
    if repository.pulp_labels[BLOOM_FILTER_CONFIG_LABEL] != new_config:
        repository.pulp_labels[BLOOM_FILTER_CONFIG_LABEL] = new_config
        repository.save(update_fields=["pulp_labels", "pulp_last_updated"], skip_hooks=True)


def generate_bloom_filter(repository_pk):
    """Task to generate the Bloom filter for a repository."""
    repository = MavenRepository.objects.get(pk=repository_pk)
    latest_version = repository.latest_version()
    if not latest_version:
        log.warning("No latest version found for repository %s", repository.name)
        return
    _generate_bloom_filter(repository, latest_version)


def repair_packages(repository_pk):
    """
    Reconcile MavenPackage membership for a repository's latest version.

    Opens a new version and calls ``MavenRepository._ensure_packages_full_scan``. Idempotent: when
    nothing changes the empty draft version is discarded, so no new version is created.
    """
    started = time.monotonic()
    repository = MavenRepository.objects.get(pk=repository_pk)
    latest_version = repository.latest_version()
    if not latest_version:
        log.info("repair_packages: repository %r has no version; nothing to do.", repository.name)
        return

    from pulp_maven.app.models import _pull_through_ctx

    # An unversioned repository's latest_version() is a RepositoryMembership with no number.
    version_before = getattr(latest_version, "number", None)
    pkgs_before = MavenPackage.objects.filter(pk__in=latest_version.content).count()

    # Skip finalize_new_version's auto steps so this version only touches package membership.
    _pull_through_ctx.active = True
    try:
        with repository.new_version() as new_version:
            repository._ensure_packages_full_scan(new_version)
    finally:
        _pull_through_ctx.active = False

    new_latest = repository.latest_version()
    pkgs_after = MavenPackage.objects.filter(pk__in=new_latest.content).count()
    log.info(
        "repair_packages: repository=%r version %s -> %s | MavenPackages %d -> %d (%.1fs)",
        repository.name,
        version_before,
        getattr(new_latest, "number", None),
        pkgs_before,
        pkgs_after,
        time.monotonic() - started,
    )
