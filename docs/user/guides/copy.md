# Copy a Maven Repository

Pulp Maven supports copying a repository (or one of its versions) into another repository with the
`copy` action. A copy creates a new repository version whose content is identical to the given
`base_version`, with no net add or remove.

Unlike a full re-publish, a copy **reuses** the base version's already-generated
`maven-metadata.xml`, HTML index pages and package units instead of regenerating them. The served
metadata on the copy is therefore byte-identical to the source — including its `<lastUpdated>`
timestamp — and the operation does not re-derive content, so it stays fast even for repositories
with millions of artifacts.

!!! note

    `copy` is for a pure clone. To copy a base version **and** add or remove content in the same
    operation, use the [`modify`](promote.md) endpoint with a `base_version` — that path
    regenerates metadata and index pages for the changed coordinates.

Copy is only supported for **versioned** repositories. Unversioned repositories serve their current
state dynamically and reject the action.

## Prerequisites

- A **source** repository with at least one complete version (the content to copy).
- A **target** versioned repository to copy into (it may be empty or already have versions; its new
  version will mirror the source exactly).

## 1. Find the source version to copy

=== "run"

    ```bash
    SOURCE_VERSION=$(pulp maven repository show --name source | jq -r '.latest_version_href')
    echo "$SOURCE_VERSION"
    ```

## 2. Copy it into the target repository

Call the `copy` action on the target repository, passing the source version as `base_version`:

=== "run"

    ```bash
    TARGET=$(pulp maven repository show --name target | jq -r '.pulp_href')

    curl -s -u "$USER:$PASS" -X POST \
        "https://<pulp-host>${TARGET}copy/" \
        -H "Content-Type: application/json" \
        -d "{\"base_version\": \"${SOURCE_VERSION}\"}"
    ```

=== "output"

    ```json
    {
      "task": "/api/pulp/<domain>/api/v3/tasks/0192abcd-.../"
    }
    ```

The action dispatches a task that locks the target repository exclusively and the source
repository's content shared. When the task finishes, the target has a new version whose content —
and served `maven-metadata.xml` — matches the source.

## 3. Verify

The new version's served metadata is byte-identical to the source's:

=== "run"

    ```bash
    curl -s "https://<pulp-host>/pulp/content/<domain>/<target-base-path>/<group/path>/maven-metadata.xml"
    ```
