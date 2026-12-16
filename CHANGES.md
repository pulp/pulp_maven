# Changelog

[//]: # (You should *NOT* be adding new change log entries to this file, this)
[//]: # (file is managed by towncrier. You *may* edit previous change logs to)
[//]: # (fix problems like typo corrections or such.)
[//]: # (To add a new change log entry, please see the contributing docs.)
[//]: # (WARNING: Don't drop the towncrier directive!)

[//]: # (towncrier release notes start)

## 0.41.0 (2026-12-15) {: #0.41.0 }

#### Features {: #0.41.0-feature }

- Add a repository `copy` action that creates a new repository version from a base_version, reusing the carried maven-metadata.xml, HTML index pages and package units instead of regenerating them.
  [#611](https://github.com/pulp/pulp_maven/issues/611)

---

## 0.40.0 (2026-12-15) {: #0.40.0 }

#### Bugfixes {: #0.40.0-bugfix }

- Preserved package `last_updated`/`created_at` when converting a Maven repository between versioned and unversioned.
  [#607](https://github.com/pulp/pulp_maven/issues/607)
- Fixed `convert_to_versioned` for a repository created unversioned that never had a repository version: its live content now becomes version 1 on top of an empty version 0 instead of failing.
  [#609](https://github.com/pulp/pulp_maven/issues/609)

#### Improved Documentation {: #0.40.0-doc }

- Documented migrating a Maven repository to an unversioned repository.
  [#600](https://github.com/pulp/pulp_maven/issues/600)

#### Misc {: #0.40.0-misc }

- [#603](https://github.com/pulp/pulp_maven/issues/603)

---

## 0.39.0 (2026-12-10) {: #0.39.0 }

#### Features {: #0.39.0-feature }

- Added a convert_to_unversioned action on Maven repositories that dispatches a repository-locked task to convert a versioned repository into an unversioned one in place, seeding its current state (maven artifacts, packages, and metadata, but not HTML index pages) from the latest version. The experimental ``path_index`` label is removed during conversion so directory listings are served dynamically from the unversioned current state rather than from the frozen version-keyed path index.
- Added support for serving unversioned Maven repositories dynamically from the pulpcore path index, refreshing maven-metadata.xml as artifact versions are added or removed.

---

## 0.38.0 (2026-11-26) {: #0.38.0 }

#### Features {: #0.38.0-feature }

- Sped up creating repository versions in large repositories. Duplicate removal skips content types
  whose uniqueness already rules out duplicates, and package, maven-metadata.xml and prefixes.txt
  updates run a fixed number of set-based queries instead of one or more per affected artifact.

#### Bugfixes {: #0.38.0-bugfix }

- Made `InvalidIndex` a `PulpException` subclass so it no longer triggers a pulpcore deprecation warning when raised during task execution.
  [#535](https://github.com/pulp/pulp_maven/issues/535)
- Fixed a crash in multi-domain setups where `_save_prefixes_txt` and `_save_metadata_content` raised `MavenMetadata.DoesNotExist` when two domains produced metadata with identical content (same sha256). The global `unique=True` constraint on `MavenMetadata.sha256` has been replaced with a domain-scoped uniqueness via the existing `unique_together` constraint.
  [#557](https://github.com/pulp/pulp_maven/issues/557)
- Rebuild the process-global ``default_storage`` around each unit test so storage state mutated by one test (e.g. patching ``location`` on the default domain) cannot leak into later tests under pytest 9.2.
  [#566](https://github.com/pulp/pulp_maven/issues/566)
- Made incremental Maven index-page generation skip ancestor directories whose set of immediate children is unchanged, so adding content to a large repository no longer re-renders unrelated directory index pages.
  [#575](https://github.com/pulp/pulp_maven/issues/575)
- Fixed uploads to path-indexed repositories in domains with their own storage failing with "Generated directory coverage is incomplete" after the first upload. Existing index pages are now read from the repository domain's storage, and pages that cannot be read are rebuilt from repository content instead of being dropped.

---

## 0.37.2 (2026-11-05) {: #0.37.2 }

#### Bugfixes {: #0.37.2-bugfix }

- Fixed a crash in multi-domain setups where `_save_prefixes_txt` and `_save_metadata_content` raised `MavenMetadata.DoesNotExist` when two domains produced metadata with identical content (same sha256). The global `unique=True` constraint on `MavenMetadata.sha256` has been replaced with a domain-scoped uniqueness via the existing `unique_together` constraint.
  [#557](https://github.com/pulp/pulp_maven/issues/557)
- Fixed uploads to path-indexed repositories in domains with their own storage failing with "Generated directory coverage is incomplete" after the first upload. Existing index pages are now read from the repository domain's storage, and pages that cannot be read are rebuilt from repository content instead of being dropped.

---

## 0.37.1 (2026-11-04) {: #0.37.1 }

#### Bugfixes {: #0.37.1-bugfix }

- Made incremental Maven index-page generation skip ancestor directories whose set of immediate children is unchanged, so adding content to a large repository no longer re-renders unrelated directory index pages.
  [#575](https://github.com/pulp/pulp_maven/issues/575)

---

## 0.37.0 (2026-10-27) {: #0.37.0 }

No significant changes.

---

## 0.36.0 (2026-10-20) {: #0.36.0 }

#### Features {: #0.36.0-feature }

- LWLP-3265: Add opt-in cursor pagination for Maven package catalog and repository-version endpoints with `pagination=cursor`. Existing limit/offset pagination remains the default. Repository-version support is a Maven-only pilot that may move to pulpcore after validation.
  [#900](https://github.com/pulp/pulp_maven/issues/900)

#### Bugfixes {: #0.36.0-bugfix }

- Fixed the Maven deploy API allowing unauthenticated, unauthorized uploads.
  [#528](https://github.com/pulp/pulp_maven/issues/528)

---

## 0.35.0 (2026-10-12) {: #0.35.0 }

#### Features {: #0.35.0-feature }

- Added a ``repair_packages`` action to Maven repositories that reconciles ``MavenPackage`` membership for the latest version: it creates and associates packages for every POM-backed GAV (so previously stranded packages become listed by the ``packages/`` API) and removes packages whose GAV no longer has a POM. The task is idempotent and uses in-memory set diffing plus parallel POM parsing, so it scales to large repositories without hitting database parameter limits.
  [#508](https://github.com/pulp/pulp_maven/issues/508)

#### Bugfixes {: #0.35.0-bugfix }

- Fixed ``GET .../packages/flat/`` so the OpenAPI schema includes ``limit`` and ``offset``.
  [#514](https://github.com/pulp/pulp_maven/issues/514)
- Include the offending relative_path (and content_id) in the path-index InvalidIndex errors raised during repository version finalization, so operators can identify the problematic artifact.
  [#524](https://github.com/pulp/pulp_maven/issues/524)
- Increased the `Cache-Control` max-age header for path index responses from 0 to 86400 seconds (24 hours) to reduce unnecessary revalidation requests.
  [#532](https://github.com/pulp/pulp_maven/issues/532)

---

## 0.34.3 (2026-10-09) {: #0.34.3 }

#### Bugfixes {: #0.34.3-bugfix }

- Increased the `Cache-Control` max-age header for path index responses from 0 to 86400 seconds (24 hours) to reduce unnecessary revalidation requests.
  [#532](https://github.com/pulp/pulp_maven/issues/532)

---

## 0.34.2 (2026-10-09) {: #0.34.2 }

#### Bugfixes {: #0.34.2-bugfix }

- Fixed ``GET .../packages/flat/`` so the OpenAPI schema includes ``limit`` and ``offset``.
  [#514](https://github.com/pulp/pulp_maven/issues/514)

---

## 0.34.1 (2026-10-08) {: #0.34.1 }

#### Bugfixes {: #0.34.1-bugfix }

- Include the offending relative_path (and content_id) in the path-index InvalidIndex errors raised during repository version finalization, so operators can identify the problematic artifact.
  [#524](https://github.com/pulp/pulp_maven/issues/524)

---

## 0.34.0 (2026-10-07) {: #0.34.0 }

#### Features {: #0.34.0-feature }

- Added ``GET .../packages/flat/`` to list one MavenPackage per stored GAV, with the version string unchanged.
  [#514](https://github.com/pulp/pulp_maven/issues/514)

#### Bugfixes {: #0.34.0-bugfix }

- Fixed ingested `maven-metadata.xml` files and their checksums getting a bogus version when the artifactId contains a digit, which defeated deduplication and produced duplicate relative paths.
  [#503](https://github.com/pulp/pulp_maven/issues/503)
- Fixed the repository package catalog building a SQL ``IN`` list of every content id, so a paged package list no longer aggregates the whole repository before applying limit and offset.
  [#510](https://github.com/pulp/pulp_maven/issues/510)

#### Misc {: #0.34.0-misc }

- [#maven-index-page-performance](https://github.com/pulp/pulp_maven/issues/maven-index-page-performance)

---

## 0.33.2 (2026-09-29) {: #0.33.2 }

#### Bugfixes {: #0.33.2-bugfix }

- Fixed the repository package catalog building a SQL ``IN`` list of every content id, so a paged package list no longer aggregates the whole repository before applying limit and offset.
  [#510](https://github.com/pulp/pulp_maven/issues/510)

---

## 0.33.1 (2026-09-21) {: #0.33.1 }

#### Bugfixes {: #0.33.1-bugfix }

- Fixed ingested `maven-metadata.xml` files and their checksums getting a bogus version when the artifactId contains a digit, which defeated deduplication and produced duplicate relative paths.
  [#503](https://github.com/pulp/pulp_maven/issues/503)

---

## 0.33.0 (2026-09-18) {: #0.33.0 }

#### Features {: #0.33.0-feature }

- Add opt-in Maven path indexes published synchronously to S3 before repository version completion. Use committed manifest descriptors and a shared pod cache for eligible content requests; fail modify if publication fails. Serve HTML listings inline through the shared indexed artifact response with HTTP cache validators and no separate local page cache.
  Use the repository label as the only feature switch, inherit S3 configuration from the domain, and fix background view preparation at two threads per content process.
  [#498](https://github.com/pulp/pulp_maven/issues/498)

#### Bugfixes {: #0.33.0-bugfix }

- Fixed an HTTP 500 (IntegrityError) when the same Maven artifact or metadata file was uploaded concurrently; duplicate uploads are now handled idempotently.
  [#499](https://github.com/pulp/pulp_maven/issues/499)

#### Improved Documentation {: #0.33.0-doc }

- Document synchronous path-index publication, completed-version descriptors, failure recovery, and terminology.
  [#498](https://github.com/pulp/pulp_maven/issues/498)

#### Misc {: #0.33.0-misc }

- [#497](https://github.com/pulp/pulp_maven/issues/497), [#2423](https://github.com/pulp/pulp_maven/issues/2423)

---

## 0.32.0 (2026-09-16) {: #0.32.0 }

#### Bugfixes {: #0.32.0-bugfix }

- Store repository Bloom filters in Redis instead of serializing them into pulp labels, avoiding large database writes whenever repository content changes. Grow full filters by 50 percent to reduce rebuild frequency for large repositories.

---

## 0.31.0 (2026-09-16) {: #0.31.0 }

#### Features {: #0.31.0-feature }

- Added ETag and Cache-Control headers to Maven index page responses to enable CDN conditional revalidation.
  [#488](https://github.com/pulp/pulp_maven/issues/488)

#### Bugfixes {: #0.31.0-bugfix }

- Load a repository version's ContentArtifacts in a single query when generating index pages during finalize_new_version, instead of one scan per affected directory, to fix a large-repository performance regression.
  [#484](https://github.com/pulp/pulp_maven/issues/484)

---

## 0.30.1 (2026-09-16) {: #0.30.1 }

#### Bugfixes {: #0.30.1-bugfix }

- Load a repository version's ContentArtifacts in a single query when generating index pages during finalize_new_version, instead of one scan per affected directory, to fix a large-repository performance regression.
  [#484](https://github.com/pulp/pulp_maven/issues/484)

---

## 0.30.0 (2026-09-15) {: #0.30.0 }

#### Removals {: #0.30.0-removal }

- Removed the redundant ``add_cached_content`` action on Maven repositories. Content
  cached via pull-through is now added to the repository automatically when streamed
  from a remote, so the manual endpoint is no longer needed.
  [#1939](https://github.com/pulp/pulp_maven/issues/1939)

---

## 0.29.0 (2026-09-14) {: #0.29.0 }

#### Features {: #0.29.0-feature }

- Added ability to configure a bloom filter on repositories to speed up requests to non-existant content. Add the pulp-label 'pulp_maven.bloom: <est_num_items>,<false_postive_rate>' to a repository to generate its filter.

---

## 0.28.0 (2026-09-14) {: #0.28.0 }

#### Features {: #0.28.0-feature }

- Added ``search`` (contains on ``group_id``/``artifact_id``; ``group:artifact`` ANDs the two sides), ``last_updated``, and ``ordering`` on the repository package catalog. Catalog ``versions`` and ``latest_releases`` are newest-first. Creates the ``pg_trgm`` extension and GIN trigram indexes on ``group_id`` and ``artifact_id``. A trailing ``.letters-...`` last-segment version suffix is a rebuild qualifier, so ``5.3.17.rhlw-00001`` and ``5.3.17.rhlw-00001-n0001`` share base version ``5.3.17``.
  [#450](https://github.com/pulp/pulp_maven/issues/450)

#### Bugfixes {: #0.28.0-bugfix }

- Fixed O(N-directories) database query pattern in _generate_index_pages; all ContentArtifacts are now fetched in a single query and directory listings are computed in Python, reducing repair_index_pages runtime from hours to minutes for large repositories.
  [#458](https://github.com/pulp/pulp_maven/issues/458)
- Fixed [Errno 24] Too many open files crash in repair_index_pages by computing sha256 in memory before creating a temporary file, allowing existing artifacts to be returned immediately without opening any file descriptors.
  [#461](https://github.com/pulp/pulp_maven/issues/461)
- Fixed repair_index_pages storing artifacts in the default domain instead of the repository's domain when uploading in parallel, causing FileNotFoundError when the content app tried to serve the generated index pages.
  [#465](https://github.com/pulp/pulp_maven/issues/465)
- Fixed repair_index_pages crashing with "cannot enter context: already entered" when uploading artifacts in parallel. A shared contextvars.Context object cannot be entered concurrently by multiple ThreadPoolExecutor threads; replaced ctx.run() with set_domain() called at the start of each worker thread instead.
  [#468](https://github.com/pulp/pulp_maven/issues/468)
- Fixed finalize_new_version performance regression: the incremental _generate_index_pages path now fetches rc_dates only for encountered content IDs (not the entire version) and uploads HTML artifacts in parallel via _save_artifacts_batch instead of sequential S3 calls.
  [#473](https://github.com/pulp/pulp_maven/issues/473)

---

## 0.27.5 (2026-09-14) {: #0.27.5 }

#### Bugfixes {: #0.27.5-bugfix }

- Fixed finalize_new_version performance regression: the incremental _generate_index_pages path now fetches rc_dates only for encountered content IDs (not the entire version) and uploads HTML artifacts in parallel via _save_artifacts_batch instead of sequential S3 calls.
  [#473](https://github.com/pulp/pulp_maven/issues/473)

---

## 0.27.4 (2026-09-12) {: #0.27.4 }

#### Bugfixes {: #0.27.4-bugfix }

- Fixed repair_index_pages crashing with "cannot enter context: already entered" when uploading artifacts in parallel. A shared contextvars.Context object cannot be entered concurrently by multiple ThreadPoolExecutor threads; replaced ctx.run() with set_domain() called at the start of each worker thread instead.
  [#468](https://github.com/pulp/pulp_maven/issues/468)

---

## 0.27.3 (2026-09-12) {: #0.27.3 }

#### Bugfixes {: #0.27.3-bugfix }

- Fixed repair_index_pages storing artifacts in the default domain instead of the repository's domain when uploading in parallel, causing FileNotFoundError when the content app tried to serve the generated index pages.
  [#465](https://github.com/pulp/pulp_maven/issues/465)

---

## 0.27.2 (2026-09-12) {: #0.27.2 }

#### Bugfixes {: #0.27.2-bugfix }

- Fixed [Errno 24] Too many open files crash in repair_index_pages by computing sha256 in memory before creating a temporary file, allowing existing artifacts to be returned immediately without opening any file descriptors.
  [#461](https://github.com/pulp/pulp_maven/issues/461)

---

## 0.27.1 (2026-09-11) {: #0.27.1 }

#### Bugfixes {: #0.27.1-bugfix }

- Fixed O(N-directories) database query pattern in _generate_index_pages; all ContentArtifacts are now fetched in a single query and directory listings are computed in Python, reducing repair_index_pages runtime from hours to minutes for large repositories.
  [#458](https://github.com/pulp/pulp_maven/issues/458)

---

## 0.27.0 (2026-09-11) {: #0.27.0 }

#### Features {: #0.27.0-feature }

- Pre-generate HTML directory index pages during finalize_new_version so the content app serves them directly without the expensive on-demand list_directory() fallback.
  [#453](https://github.com/pulp/pulp_maven/issues/453)

---

## 0.26.0 (2026-09-02) {: #0.26.0 }

#### Features {: #0.26.0-feature }

- Added repository package catalog and metrics endpoints, plus ``collapse_builds``, ``base_version``, and ``version__startswith`` on the Maven package content API. Existing installs pick up access policy for the new actions on migrate unless the policy was customized.
  [#441](https://github.com/pulp/pulp_maven/issues/441)

---

## 0.25.1 (2026-07-28) {: #0.25.1 }

No significant changes.

---

## 0.25.0 (2026-07-28) {: #0.25.0 }

#### Features {: #0.25.0-feature }

- Added Role-Based Access Control (RBAC) to all Maven viewsets with granular
  permissions for repositories, remotes, distributions, and content.
  [#308](https://github.com/pulp/pulp_maven/issues/308)
- Added MavenPackage content type representing a logical Maven package at the
  GAV (groupId, artifactId, version) level. Packages are automatically created
  when artifacts are added to a repository and provide a searchable, read-only
  API endpoint at /pulp/api/v3/content/maven/package/.
  Note: the data migration backfills MavenPackage records from existing POM files
  and may take significant time on large instances with many artifacts.
  [#2072](https://github.com/pulp/pulp_maven/issues/2072)

---

## 0.24.1 (2026-07-23) {: #0.24.1 }

No significant changes.

---

## 0.24.0 (2026-07-15) {: #0.24.0 }

#### Features {: #0.24.0-feature }

- Added automatic generation of ``.meta/prefixes.txt`` for Maven repositories.
  The file lists the top-level group ID prefixes available in the repository,
  allowing Maven clients to efficiently determine which repositories to query.
  [#399](https://github.com/pulp/pulp_maven/issues/399)

---

## 0.23.0 (2026-07-14) {: #0.23.0 }

#### Bugfixes {: #0.23.0-bugfix }

- Materialized stale metadata querysets before passing them to ``remove_content`` to prevent
  ``content_ids``/``RepositoryContent`` mismatch on repositories with >= 65,535 content items.
  [#405](https://github.com/pulp/pulp_maven/issues/405)

#### Improved Documentation {: #0.23.0-doc }

- Added metadata management guide documenting automatic maven-metadata.xml generation,
  the simplified workflow without publications, and the repair_metadata endpoint.
  [#387](https://github.com/pulp/pulp_maven/issues/387)

#### Removals {: #0.23.0-removal }

- Removed MavenPublication model, publish task, and autopublish field from MavenRepository. Metadata is now generated incrementally during repository version creation via finalize_new_version, making the separate publish step unnecessary.

  **Action required:** Before upgrading, all MavenDistributions must be switched from pointing at a publication to pointing at a repository directly. Distributions still referencing a publication after the upgrade will stop serving content.
  [#387](https://github.com/pulp/pulp_maven/issues/387)

---

## 0.22.1 (2026-07-09) {: #0.22.1 }

#### Bugfixes {: #0.22.1-bugfix }

- Materialized stale metadata querysets before passing them to ``remove_content`` to prevent
  ``content_ids``/``RepositoryContent`` mismatch on repositories with >= 65,535 content items.
  [#405](https://github.com/pulp/pulp_maven/issues/405)

---

## 0.22.0 (2026-07-08) {: #0.22.0 }

#### Features {: #0.22.0-feature }

- Generate version-level maven-metadata.xml for SNAPSHOT versions in finalize_new_version and repair_metadata.
  [#401](https://github.com/pulp/pulp_maven/issues/401)

#### Bugfixes {: #0.22.0-bugfix }

- Fixed ``repair_metadata`` not removing orphaned metadata for ``(group_id, artifact_id)``
  pairs that no longer have any corresponding ``MavenArtifact`` in the repository. Previously
  it returned early when no artifacts existed and only cleaned up ``version=None`` metadata,
  leaving version-level metadata behind.
  [#394](https://github.com/pulp/pulp_maven/issues/394)
- Fixed ``repair_metadata`` failing with ``AssertionError`` in pulpcore's ``_compute_counts()``
  due to ``finalize_new_version`` redundantly running ``_generate_metadata`` after
  ``repair_metadata`` had already managed all metadata content in the repository version.
  [#395](https://github.com/pulp/pulp_maven/issues/395)

---

## 0.21.2 (2026-07-07) {: #0.21.2 }

#### Bugfixes {: #0.21.2-bugfix }

- Fixed ``repair_metadata`` not removing orphaned metadata for ``(group_id, artifact_id)``
  pairs that no longer have any corresponding ``MavenArtifact`` in the repository. Previously
  it returned early when no artifacts existed and only cleaned up ``version=None`` metadata,
  leaving version-level metadata behind.
  [#394](https://github.com/pulp/pulp_maven/issues/394)
- Fixed ``repair_metadata`` failing with ``AssertionError`` in pulpcore's ``_compute_counts()``
  due to ``finalize_new_version`` redundantly running ``_generate_metadata`` after
  ``repair_metadata`` had already managed all metadata content in the repository version.
  [#395](https://github.com/pulp/pulp_maven/issues/395)

---

## 0.21.1 (2026-07-07) {: #0.21.1 }

No significant changes.

---

## 0.21.0 (2026-07-03) {: #0.21.0 }

#### Features {: #0.21.0-feature }

- Add repair_metadata API endpoint to regenerate all maven-metadata.xml and checksum files for a Maven repository.
  [#387.1](https://github.com/pulp/pulp_maven/issues/387.1)
- Auto-generate maven-metadata.xml and checksum files (.md5, .sha1, .sha256) in finalize_new_version when artifacts are added or removed from a repository version.
  [#387](https://github.com/pulp/pulp_maven/issues/387)

#### Bugfixes {: #0.21.0-bugfix }

- Pull-through cache no longer saves maven-metadata.xml and its checksum sidecar files as persistent content. These files are now streamed directly from the remote so clients always get fresh metadata.
  [#374](https://github.com/pulp/pulp_maven/issues/374)

---

## 0.20.0 (2026-06-30) {: #0.20.0 }

#### Features {: #0.20.0-feature }

- Added MavenPublication model that auto-generates maven-metadata.xml and its checksum files (.md5, .sha1, .sha256) for all artifacts in a repository version. Added autopublish option to MavenRepository.
  [#369](https://github.com/pulp/pulp_maven/issues/369)

---

## 0.19.0 (2026-06-28) {: #0.19.0 }

#### Features {: #0.19.0-feature }

- Added repo_key_fields to MavenArtifact and MavenMetadata so that duplicate content is
  automatically replaced when new content with the same GAV and filename is added to a repository.
  [#375](https://github.com/pulp/pulp_maven/issues/375)

#### Bugfixes {: #0.19.0-bugfix }

- Fixed checksum sidecar files for maven-metadata.xml failing XML parsing. Checksum files
  now inherit GAV fields from their parent maven-metadata.xml content unit.
  [#371](https://github.com/pulp/pulp_maven/issues/371)
- Uploading invalid XML as maven-metadata.xml now returns a 400 Bad Request
  instead of a 500 Internal Server Error.
  [#379](https://github.com/pulp/pulp_maven/issues/379)

---

## 0.18.0 (2026-06-28) {: #0.18.0 }

#### Features {: #0.18.0-feature }

- Pull-through cached content is now automatically added to the repository when streamed from a
  remote, aligning with the behavior of other Pulp plugins (Python, RPM).
  [#344](https://github.com/pulp/pulp_maven/issues/344)

#### Bugfixes {: #0.18.0-bugfix }

- Fixed MavenMetadata GAV parsing to read groupId and artifactId from the XML content
  instead of the ambiguous relative path.
  [#367](https://github.com/pulp/pulp_maven/issues/367)

---

## 0.17.0 (2026-06-27) {: #0.17.0 }

#### Bugfixes {: #0.17.0-bugfix }

- Fixed a crash when uploading a file with labels via the synchronous upload endpoint.

---

## 0.16.1 (2026-06-26) {: #0.16.1 }

#### Bugfixes {: #0.16.1-bugfix }

- Fixed a crash when uploading a file with labels via the synchronous upload endpoint.

---

## 0.16.0 (2026-06-26) {: #0.16.0 }

#### Features {: #0.16.0-feature }

- Added an async upload API for Maven artifacts that supports file uploads, labels, and
  optionally adding content to a repository in a single request.

---

## 0.15.0 (2026-06-26) {: #0.15.0 }

#### Features {: #0.15.0-feature }

- The Maven Artifact create API now accepts file uploads in addition to artifact hrefs.
  [#348](https://github.com/pulp/pulp_maven/issues/348)

---

## 0.14.0 (2026-06-25) {: #0.14.0 }

#### Features {: #0.14.0-feature }

- Added ``ModifyRepositoryActionMixin`` to ``MavenRepositoryViewSet``, enabling the standard
  ``/modify/`` endpoint for adding and removing content units between Maven repositories.

---

## 0.13.0 (2026-06-12) {: #0.13.0 }

No significant changes.

---

## 0.12.0 (2026-01-08) {: #0.12.0 }

#### Features {: #0.12.0-feature }

- Bump pulpcore upperbound to <3.115.

---

## 0.11.0 (2025-08-14) {: #0.11.0 }

#### Bugfixes {: #0.11.0-bugfix }

- Fixed bug related to multi-gateway deployments.
  [#268](https://github.com/pulp/pulp_maven/issues/268)

#### Removals {: #0.11.0-removal }

- This release drops support for Python<3.11.

---

## 0.10.1 (2025-04-24) {: #0.10.1 }

#### Bugfixes {: #0.10.1-bugfix }

- Fixed bug related to multi-gateway deployments.
  [#268](https://github.com/pulp/pulp_maven/issues/268)

---

## 0.10.0 (2025-03-31) {: #0.10.0 }

#### Features {: #0.10.0-feature }

- Added domain support to the `mvn deploy` API.
  [#258](https://github.com/pulp/pulp_maven/issues/258)

---

## 0.9.0 (2025-02-27) {: #0.9.0 }

#### Features {: #0.9.0-feature }

- Adds domain support for the Pulp API. No support for maven deploy (yet).
  [#244](https://github.com/pulp/pulp_maven/issues/244)

#### Misc {: #0.9.0-misc }

- [#234](https://github.com/pulp/pulp_maven/issues/234), [#239](https://github.com/pulp/pulp_maven/issues/239)

---

## 0.8.3 (2025-02-25) {: #0.8.3 }

No significant changes.

---

## 0.8.2 (2025-02-06) {: #0.8.2 }

No significant changes.

---

## 0.8.1 (2024-06-20) {: #0.8.1 }


No significant changes.

---

## 0.8.0 (2023-12-20) {: #0.8.0 }

### Features

-   Changed the deploy api to use non blocking immediate tasks.

---

## 0.7.0 (2023-11-02) {: #0.7.0 }

### Features

-   Made plugin compatible with pulpcore 3.40+.
    [#172](https://pulp.plan.io/issues/172)

---

## 0.6.0 (2023-05-17) {: #0.6.0 }

### Features

-   Added ability to add cached content to a repository.
    [#136](https://pulp.plan.io/issues/136)
-   Updated pulpcore compatibility to >=3.25.0,<3.40.
    [#153](https://pulp.plan.io/issues/153)

---

## 0.5.0 (2023-03-17) {: #0.5.0 }

### Features

-   Added ability to add cached content to a repository.
    [#136](https://pulp.plan.io/issues/136)

---

## 0.4.0 (2023-03-15) {: #0.4.0 }

### Features

-   Added ability to upload projects to repositories using the Maven Deploy Plugin.
    [#115](https://pulp.plan.io/issues/115)

### Misc

-   [#111](https://pulp.plan.io/issues/111)

---

## 0.3.3 (2022-06-22) {: #0.3.3 }

No significant changes.

---

## 0.3.2 (2021-12-16) {: #0.3.2 }

### Bugfixes

-   Added view_name to DetailRelatedField to prevent a warning.
    [#8678](https://pulp.plan.io/issues/8678)

---

0.3.1 (2021-06-28)
Misc
---

-   [#8979](https://pulp.plan.io/issues/8979)

---

## 0.3.0 (2021-05-26) {: #0.3.0 }

### Misc

-   [#8745](https://pulp.plan.io/issues/8745)

---

## YANKED 0.2.0 (2021-02-03) {: #0.2.0 }

Yank reason: lax dependencies

-   Added compatibility with pulpcore 3.10.

---

## YANKED 0.1.0 (2020-02-11) {: #0.1.0 }

Yank reason: lax dependencies

### Improved Documentation

-   Change the prefix of Pulp services from pulp-* to pulpcore-*
    [#4554](https://pulp.plan.io/issues/4554)

### Deprecations and Removals

-   Change _id, _created, _last_updated, _href to pulp_id, pulp_created, pulp_last_updated, pulp_href
    [#5457](https://pulp.plan.io/issues/5457)

-   Sync is no longer available at the {remote_href}/sync/ repository={repo_href} endpoint. Instead, use POST {repo_href}/sync/ remote={remote_href}.

    Creating / listing / editing / deleting file repositories is now performed on /pulp/api/v3/maven/maven/ instead of /pulp/api/v3/repositories/. Only Maven content can be present in a Maven repository, and only a Maven repository can hold Maven content.
    [#5625](https://pulp.plan.io/issues/5625)

### Misc

-   [#5580](https://pulp.plan.io/issues/5580), [#5625](https://pulp.plan.io/issues/5625), [#5701](https://pulp.plan.io/issues/5701)

---

## 0.1.0b3 (2019-09-11)

### Bugfixes

-   Updates serializers and tests to make plugin compatible with pulpcore-plugin 0.1.0rc4.
    [#5217](https://pulp.plan.io/issues/5217)

### Misc

-   [#4681](https://pulp.plan.io/issues/4681)
