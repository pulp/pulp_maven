# Unversioned Repositories

A Maven repository can be **unversioned**. Instead of creating a new immutable
`RepositoryVersion` every time content is added or removed, an unversioned
repository stores its content directly and serves its current state dynamically
from the pulpcore content path index. This avoids re-rendering and re-uploading
directory index pages and regenerating all metadata on every change — work that
otherwise grows with the total size of the repository rather than the size of
the change you just pushed.

Use an unversioned repository when you have a large, continuously-updated
repository (for example a shared deploy target that many clients push to) and you
do not need the history and rollback that repository versions provide.

## When to choose unversioned

| | Versioned (default) | Unversioned |
| --- | --- | --- |
| Repository versions | A new version per add/remove | None; content stored directly |
| Directory listings | Pre-generated HTML index pages | Rendered on demand from the path index |
| `maven-metadata.xml` | Refreshed on finalize | Generated on demand from live content |
| Concurrent `mvn deploy` to one repo | Serialized by an exclusive lock; losers get **HTTP 429** | Lock-free; all succeed (`201`) |
| History / rollback | Yes | No |
| Cost of a deploy | Scales with total repo size | Scales with the change |

## Create a new unversioned repository

`versioned` is a boolean field that defaults to `true` and can only be set when
the repository is created. It is immutable afterwards — attempting to change it
with an update returns `400`. To create an unversioned repository, POST with
`versioned: false`:

=== "run"

    ```bash
    http POST :/pulp/api/v3/repositories/maven/maven/ \
        name=maven-deploy versioned:=false
    ```

=== "output"

    ```json
    {
      "pulp_href": "/pulp/api/v3/repositories/maven/maven/0190e.../",
      "name": "maven-deploy",
      "versioned": false,
      "retain_repo_versions": null,
      "remote": null
    }
    ```

Create a distribution for it exactly as you would for a versioned repository
(see [Deploy a project to Pulp](deploy.md)):

```bash
pulp maven distribution create \
    --name maven-deploy --repository maven-deploy --base-path maven-deploy
```

Clients deploy to and resolve from an unversioned repository with no change to
their configuration or workflow — the `pom.xml` `distributionManagement` stanza
and `mvn deploy` are identical to the versioned case.

## Behavior differences to be aware of

- **No repository versions are created** on add/remove. The
  `latest_version_href` endpoint continues to reflect the repository's current
  live content, but you will not accumulate a numbered version per change.
- **Directory listings are rendered on demand** from the content path index.
  Unversioned repositories do not pre-generate `MavenIndexPage` HTML index pages
  or a bloom filter.
- **The artifact-level `maven-metadata.xml` is generated on demand** from the
  repository's live content when a client requests it, rather than being
  materialized as a stored content unit and re-rendered on every add/remove.
  Clients always see up-to-date version metadata with no per-change
  regeneration work. Because it is built at request time, the `<versions>`
  list, `<latest>`, and `<release>` follow the
  [Maven version-order specification](https://maven.apache.org/pom.html#version-order-specification)
  — for example `1.10.0` sorts after `1.9.0`, and a `-SNAPSHOT` or `-RC`
  pre-release sorts below the corresponding release — rather than a plain
  lexicographic sort. Its checksum sidecars (`maven-metadata.xml.md5`,
  `.sha1`, and `.sha256`) are generated from the same document, so they always
  match it.
- **Concurrent deploys do not return `429`.** On a versioned repository the
  deploy (`PUT`) API dispatches an immediate, exclusive-locked task; when a
  second deploy to the same repository cannot acquire the lock its task is
  canceled and the API returns `HTTP 429 (Throttled)`, requiring the client to
  retry. An unversioned repository's deploy path takes **no repository lock** and
  adds the content within the request — the content path index serializes writes
  per relative path (last writer wins). Concurrent `mvn deploy` PUTs to the same
  unversioned repository therefore all succeed with `201` and no throttling. Any
  client-side retry-on-429 logic for deploys becomes unnecessary after migrating.

## Migrate an existing versioned repository

An existing versioned repository can be converted in place with the
`convert_to_unversioned` action. The conversion dispatches a repository-locked
task that flips the repository to unversioned and seeds its current state (Maven
artifacts, packages, and metadata — but not HTML index pages) from the latest
version. Existing repository versions are left in place as history; unversioned
reads ignore them.

!!! warning "Remove the repository from its distributions first"

    The conversion task takes an exclusive lock on the repository, but that lock
    does **not** block Maven deploys — deploys take no repository lock. A deploy
    that overlaps the conversion can succeed and still have its content dropped
    by the seeding step. Before converting, remove the repository from any
    distribution that serves or accepts deploys to it, and add it back once the
    task finishes.

=== "run"

    ```bash
    # 1. Point the distribution away from the repository (stop deploys/serving).
    pulp maven distribution update --name maven-releases --repository ""

    # 2. Convert. REPO_HREF is the repository's pulp_href.
    http POST :${REPO_HREF}convert_to_unversioned/

    # 3. Wait for the dispatched task to finish, then re-attach the distribution.
    pulp maven distribution update \
        --name maven-releases --repository maven-releases
    ```

=== "output"

    ```json
    {
      "task": "/pulp/api/v3/tasks/0190e.../"
    }
    ```

Converting an already-unversioned repository returns `400`
("Repository is already unversioned.").

### Seeding from a specific version

When modifying an unversioned repository you can pass a `base_version` to copy
that version's current state into the repository — a convenient migration aid if
you want to seed from a version other than the latest. HTML index-page content
(`maven.index-page`) is excluded from the seeded content; the artifact-level
`maven-metadata.xml` is served dynamically rather than stored (as described
above), while version-level SNAPSHOT metadata is generated for the seeded
artifacts.

## Convert back to versioned

The conversion is reversible. The `convert_to_versioned` action flips an
unversioned repository back to versioned and reconstitutes its current live
content as a new repository version; pre-conversion versions remain as history.
The same distribution caveat applies — detach the repository from its
distributions before converting.

=== "run"

    ```bash
    http POST :${REPO_HREF}convert_to_versioned/
    ```

=== "output"

    ```json
    {
      "task": "/pulp/api/v3/tasks/0190e.../"
    }
    ```

Converting an already-versioned repository returns `400`
("Repository is already versioned.").
