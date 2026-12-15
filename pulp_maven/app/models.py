import re
import threading
from collections import defaultdict, namedtuple
from gettext import gettext as _
from logging import getLogger
from os import path

from django.contrib.postgres.indexes import GinIndex
from django.db import IntegrityError, connection, models, transaction
from django.db.models import Exists, Max, OuterRef, Q
from django_lifecycle import AFTER_CREATE, AFTER_DELETE, AFTER_UPDATE, hook

from pulpcore.plugin.models import (
    AutoAddObjPermsMixin,
    Content,
    Distribution,
    Remote,
    Repository,
)
from pulpcore.plugin.util import get_domain_pk

from pulp_maven.app.bloom import (
    BLOOM_FILTER_CONFIG_LABEL,
    bloom_filter_might_contain,
    delete_bloom_filter,
)
from pulp_maven.app.version_utils import (
    bulk_create_content,
    changed_in,
    pk_queryset,
    present_in,
    remove_duplicates,
)

logger = getLogger(__name__)

# Thread-local used to skip metadata generation during pull-through caching.
# Pull-through tasks run asynchronously from the content app; any extra work in
# finalize_new_version delays version creation and races with subsequent reads.
_pull_through_ctx = threading.local()

# Thread-local used to skip packages/metadata regeneration while converting an unversioned
# repository back to versioned. The live content (including its maven-metadata.xml and packages) is
# carried over verbatim from the membership, so regenerating them is redundant and would mint
# duplicate units; only index pages still need regenerating, for the directories changed while
# unversioned (finalize auto-scopes those).
_conversion_ctx = threading.local()


class MavenContentMixin:
    @staticmethod
    def group_artifact_version_filename(relative_path):
        """
        Converts a relative path into a tuple of group_id, artifact_id, and version.

        Args:
            relative_path (str): Relative path for the artifact in the repository.

        Returns:
            Tuple (group_id, artifact_id, version, filename)

        """
        sub_path, filename = path.split(relative_path)
        sub_path, version = path.split(sub_path)
        pattern = re.compile(r"(?=.*\d)[a-zA-Z0-9]+([.-][a-zA-Z0-9]+)*")
        if pattern.match(version) is None:
            artifact_id = version
            version = None
            group_id = sub_path.replace("/", ".")
        else:
            sub_path, artifact_id = path.split(sub_path)
            group_id = sub_path.replace("/", ".")

        return group_id, artifact_id, version, filename

    @staticmethod
    def metadata_coordinates_from_path(relative_path):
        """
        Parse (group_id, artifact_id, version) for a ``maven-metadata.xml`` path.

        ``maven-metadata.xml`` is published at two levels: the artifact level
        (``<group>/<artifactId>/maven-metadata.xml``), which has no version, and the
        version level (``<group>/<artifactId>/<version>/maven-metadata.xml``), which
        only exists for SNAPSHOT versions. The directory segment directly above the
        file is therefore the artifactId unless it is a SNAPSHOT version. Relying on
        the directory structure — rather than the digit heuristic used for regular
        artifacts — avoids mis-reading a digit-containing artifactId (e.g. ``pop3``)
        as a version, which broke deduplication of ingested metadata (GH #503).

        Any trailing checksum extension (``.md5``/``.sha1``/``.sha256``/``.sha512``)
        is ignored so a checksum sibling resolves to the same coordinates as the
        ``maven-metadata.xml`` it describes.

        Args:
            relative_path (str): Relative path of a ``maven-metadata.xml`` file or
                one of its checksum siblings.

        Returns:
            Tuple (group_id, artifact_id, version)

        """
        base_path = relative_path
        for ext in (".md5", ".sha1", ".sha256", ".sha512"):
            if base_path.endswith(ext):
                base_path = base_path[: -len(ext)]
                break

        sub_path, _ = path.split(base_path)
        parent_dir, last_segment = path.split(sub_path)
        if last_segment.endswith("-SNAPSHOT"):
            group_path, artifact_id = path.split(parent_dir)
            version = last_segment
        else:
            group_path = parent_dir
            artifact_id = last_segment
            version = None
        return group_path.replace("/", "."), artifact_id, version


class MavenArtifact(MavenContentMixin, Content):
    """
    The Maven artifact content type.

    This content type represents a single file in a Maven repository.
    """

    TYPE = "artifact"
    repo_key_fields = ("group_id", "artifact_id", "version", "filename")

    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)
    group_id = models.CharField(max_length=255, null=False)
    artifact_id = models.CharField(max_length=255, null=False)
    version = models.CharField(max_length=255, null=False)
    filename = models.CharField(max_length=255, null=False)

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = ("group_id", "artifact_id", "version", "filename", "_pulp_domain")

    @staticmethod
    def init_from_artifact_and_relative_path(artifact, relative_path):
        """
        Returns an instance of MavenArtifact for this artifact.

        Args:
            artifact (:class:`~pulpcore.plugin.models.Artifact`): An instance of an Artifact
            relative_path (str): Relative path for the artifact in the Project

        """
        if path.isabs(relative_path):
            raise ValueError(_("Relative path can't start with '/'."))

        group_id, artifact_id, version, f_name = MavenArtifact.group_artifact_version_filename(
            relative_path
        )

        return MavenArtifact(
            group_id=group_id, artifact_id=artifact_id, version=version, filename=f_name
        )


class MavenMetadata(MavenContentMixin, Content):
    """
    The Maven Metadata content type.

    This content type represents a pom file or a pom.<checksum_type> file in a Maven repository.
    """

    TYPE = "metadata"
    repo_key_fields = ("group_id", "artifact_id", "version", "filename")

    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)
    group_id = models.CharField(max_length=255, null=False)
    artifact_id = models.CharField(max_length=255, null=False)
    version = models.CharField(max_length=255, null=True)
    filename = models.CharField(max_length=255, null=False)
    sha256 = models.CharField(max_length=64, null=False, db_index=True)

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = (
            "group_id",
            "artifact_id",
            "version",
            "filename",
            "sha256",
            "_pulp_domain",
        )

    @staticmethod
    def init_from_artifact_and_relative_path(artifact, relative_path):
        """
        Returns an instance of MavenMetadata for this artifact.

        Args:
            artifact (:class:`~pulpcore.plugin.models.Artifact`): An instance of an Artifact
            relative_path (str): Relative path for the artifact in the Project

        """
        import defusedxml.ElementTree as ET

        from pulpcore.plugin.models import ContentArtifact

        if path.isabs(relative_path):
            raise ValueError(_("Relative path can't start with '/'."))

        f_name = MavenMetadata.group_artifact_version_filename(relative_path)[3]

        if f_name == "maven-metadata.xml":
            try:
                with artifact.file.open("rb") as f:
                    tree = ET.parse(f)
                    root = tree.getroot()
                    group_id = root.findtext("groupId", "")
                    artifact_id = root.findtext("artifactId", "")
                    version = root.findtext("version")
            except ET.ParseError:
                raise ValueError("maven-metadata.xml could not be parsed as valid XML.")
        else:
            parent_path = relative_path.rsplit(".", 1)[0]
            parent_ca = ContentArtifact.objects.filter(
                relative_path=parent_path,
                content__pulp_domain=get_domain_pk(),
            ).first()
            if parent_ca:
                parent = parent_ca.content.cast()
                group_id = parent.group_id
                artifact_id = parent.artifact_id
                version = parent.version
            elif path.basename(parent_path) == "maven-metadata.xml":
                # The parent maven-metadata.xml isn't ingested yet — derive
                # coordinates from the path structure so a digit-containing
                # artifactId isn't mistaken for a version (GH #503).
                group_id, artifact_id, version = MavenMetadata.metadata_coordinates_from_path(
                    relative_path
                )
            else:
                group_id, artifact_id, version = MavenMetadata.group_artifact_version_filename(
                    relative_path
                )[:3]

        return MavenMetadata(
            group_id=group_id,
            artifact_id=artifact_id,
            version=version,
            filename=f_name,
            sha256=artifact.sha256,
        )


class MavenPackage(Content):
    """
    A logical Maven package at the GAV (groupId, artifactId, version) level.

    Groups MavenArtifact files that share the same GAV coordinates.
    Created when a `.pom` file is saved (deploy API, REST upload).
    `finalize_new_version` creates missing packages as a fallback when a POM is available.
    SNAPSHOT versions are mutable — metadata is refreshed on each POM upload.
    """

    TYPE = "package"
    repo_key_fields = ("group_id", "artifact_id", "version")

    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)
    group_id = models.CharField(max_length=255, null=False)
    artifact_id = models.CharField(max_length=255, null=False)
    version = models.CharField(max_length=255, null=False)

    name = models.TextField(null=True)
    description = models.TextField(null=True)
    packaging = models.CharField(max_length=64, null=True)
    url = models.CharField(max_length=2048, null=True)
    licenses = models.JSONField(null=True)
    dependencies = models.JSONField(null=True)
    scm_url = models.CharField(max_length=2048, null=True)

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = ("group_id", "artifact_id", "version", "_pulp_domain")
        indexes = [  # noqa: RUF012
            GinIndex(
                fields=["group_id"],
                name="maven_pkg_group_id_trgm",
                opclasses=["gin_trgm_ops"],
            ),
            GinIndex(
                fields=["artifact_id"],
                name="maven_pkg_artifact_id_trgm",
                opclasses=["gin_trgm_ops"],
            ),
        ]

    # Fields copied from a parsed POM.
    POM_META_FIELDS = (
        "name",
        "description",
        "packaging",
        "url",
        "licenses",
        "dependencies",
        "scm_url",
    )

    def _apply_pom_meta(self, meta):
        """Copy parsed POM metadata onto this package in memory (does not save)."""
        for field in self.POM_META_FIELDS:
            setattr(self, field, meta[field])

    def update_from_pom(self, artifact):
        """Parse POM XML from an artifact file and populate metadata fields."""
        from pulp_maven.app.pom import parse_pom_metadata

        try:
            with artifact.file.open("rb") as f:
                meta = parse_pom_metadata(f)
        except Exception:
            logger.warning("Failed to parse POM metadata from %s", artifact.file.name)
            return

        if meta is None:
            return

        self._apply_pom_meta(meta)


class MavenIndexPage(Content):
    """
    A pre-generated HTML directory index page.

    One per directory path. The associated ContentArtifact uses
    `relative_path = f"{path}index.html"`, which is exactly what the
    pulpcore handler looks up when a client requests a directory URL.
    Keyed on `path` so there is at most one live index page per directory.
    """

    TYPE = "index-page"
    repo_key_fields = ("path",)

    _pulp_domain = models.ForeignKey("core.Domain", default=get_domain_pk, on_delete=models.PROTECT)
    path = models.CharField(max_length=1024, null=False)
    sha256 = models.CharField(max_length=64, null=False, db_index=True)

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        unique_together = ("path", "sha256", "_pulp_domain")


GAV_FIELDS = ("group_id", "artifact_id", "version")
GA_FIELDS = ("group_id", "artifact_id")


def _same_coordinates(fields, artifacts):
    """Filter for rows sharing ``fields`` with a row of the ``artifacts`` queryset.

    A correlated subquery keeps the coordinates in the database; an ``OR`` of one term per
    coordinate tuple makes PostgreSQL test every candidate row against every term. Pass a single
    queryset: PostgreSQL can only turn an ``EXISTS`` into a join when it isn't ``OR``-ed with
    another one.
    """
    return Exists(artifacts.filter(**{field: OuterRef(field) for field in fields}))


def _live_coordinate_rows(
    model,
    match_fields,
    coord_tuples,
    domain_pk,
    select_columns,
    *,
    repo_pk=None,
    distinct=False,
    extra_where="",
    extra_params=(),
):
    """Rows of ``select_columns`` from ``model`` whose ``match_fields`` match one of ``coord_tuples``.

    One statement returning the columns each caller consumes rather than primary keys: drive from an
    explicit ``unnest`` of the coordinate arrays (one ``text[]`` per match field) JOINed to the
    model's coordinate columns, so PostgreSQL uses the ``(group_id, artifact_id[, version])`` index.
    The unversioned alternative — ``_same_coordinates`` over ``pk_queryset`` — hands the planner an
    ``unnest`` of a pk array it estimates at 200 rows and then seq-scans the whole table. Returning
    the columns directly also avoids the round trip of fetching primary keys into Python and sending
    them back as a ``pk__in`` array; when ``repo_pk`` is given the live ``EXISTS``
    (``version_added IS NULL``) already covers what a ``present`` re-check would, so callers drop it.
    When ``repo_pk`` is ``None`` every domain row at the coordinates matches.

    ``select_columns`` are ``model`` field names, with ``"pk"`` for the primary key. ``extra_where``
    is extra SQL referencing the joined table alias ``m`` (e.g. ``"m.version IS NULL"``); its ``%s``
    placeholders bind ``extra_params``. ``model`` must be a Maven detail model with
    ``group_id``/``artifact_id``[/``version``] columns and a ``_pulp_domain`` field; ``match_fields``
    is :data:`GA_FIELDS` or :data:`GAV_FIELDS`.
    """
    coord_tuples = list(coord_tuples)
    if not coord_tuples:
        return []
    columns = list(zip(*coord_tuples))  # one list of values per match field
    quote = connection.ops.quote_name
    pk_col = model._meta.pk.column

    def column_of(name):
        return pk_col if name == "pk" else model._meta.get_field(name).column

    domain_col = model._meta.get_field("_pulp_domain").column
    unnest_args = ", ".join(["%s::text[]"] * len(match_fields))
    coord_cols = ", ".join(f"c{i}" for i in range(len(match_fields)))
    join_on = " AND ".join(
        f"m.{quote(column_of(field))} = p.c{i}" for i, field in enumerate(match_fields)
    )
    select_sql = ", ".join(f"m.{quote(column_of(name))}" for name in select_columns)
    sql = (
        f"SELECT {'DISTINCT ' if distinct else ''}{select_sql} "
        f"FROM unnest({unnest_args}) AS p({coord_cols}) "
        f"JOIN {quote(model._meta.db_table)} m ON {join_on} "
        f"WHERE m.{quote(domain_col)} = %s"
    )
    params = [list(column) for column in columns] + [domain_pk]
    if repo_pk is not None:
        sql += (
            " AND EXISTS (SELECT 1 FROM core_repositorycontent rc "
            f"WHERE rc.content_id = m.{quote(pk_col)} "
            "AND rc.repository_id = %s AND rc.version_added_id IS NULL)"
        )
        params.append(repo_pk)
    if extra_where:
        sql += f" AND ({extra_where})"
        params.extend(extra_params)
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


def _parse_poms(content_artifacts):
    """Parse POM files concurrently; map each key of ``content_artifacts`` to metadata or None."""
    from concurrent.futures import ThreadPoolExecutor

    from pulpcore.plugin.util import get_domain, set_domain

    from pulp_maven.app.pom import parse_pom_metadata

    if not content_artifacts:
        return {}
    # The domain (and with it the storage backend) is a ContextVar that worker threads don't
    # inherit.
    domain = get_domain()

    def parse(ca):
        set_domain(domain)
        try:
            with ca.artifact.file.open("rb") as pom:
                return parse_pom_metadata(pom)
        except Exception:
            logger.warning("Failed to parse POM metadata from %s", ca.artifact.file.name)
            return None

    keys = list(content_artifacts)
    with ThreadPoolExecutor(max_workers=10) as pool:
        return dict(zip(keys, pool.map(parse, (content_artifacts[key] for key in keys))))


def _read_prefixes_txt(pks):
    """Return the prefixes listed in the version's single prefixes.txt, or None if unavailable."""
    from pulpcore.plugin.models import ContentArtifact

    if len(pks) != 1:
        return None
    ca = ContentArtifact.objects.filter(content_id=pks[0]).select_related("artifact").first()
    if ca is None or ca.artifact is None:
        return None
    try:
        with ca.artifact.file.open("rb") as prefixes_txt:
            lines = prefixes_txt.read().decode("utf-8").splitlines()
    except Exception:
        logger.warning("Failed to read %s", ca.artifact.file.name)
        return None
    return {line for line in lines if line and not line.startswith("#")}


def _prefix_in_version(prefix, present):
    """Whether any artifact matching ``present`` has a group_id with the given prefix."""
    head = prefix.lstrip("/")
    if "/" not in head:  # A one-segment prefix only comes from that exact group_id.
        return MavenArtifact.objects.filter(present, group_id=head).exists()
    # A two-segment prefix "/a/b" matches exactly the group "a.b" and its dotted descendants
    # ("a.b.c"), but not a lexical neighbour like "a.bc". The equality is sargable on the group_id
    # index; the startswith compiles to LIKE 'a.b.%', which is not sargable on a btree under a
    # non-C collation (e.g. en_US.UTF-8), so OR-ed with the equality the whole condition plans as a
    # sequential scan. .exists() keeps that cheap anyway -- the scan stops at the first match
    # (~2ms when the prefix is still present) and is bounded (~80ms over ~1.5M rows when it is gone)
    # -- and still replaces streaming and re-checking a LIKE superset in Python.
    group = head.replace("/", ".")
    return MavenArtifact.objects.filter(
        present, Q(group_id=group) | Q(group_id__startswith=f"{group}.")
    ).exists()


def _bulk_get_or_create_index_pages(dir_to_artifact, pulp_domain):
    """Return index page primary keys after creating missing pages in bulk."""
    page_pks = {}
    digests = list({artifact.sha256 for artifact in dir_to_artifact.values()})
    for offset in range(0, len(digests), 1000):
        existing_pages = MavenIndexPage.objects.filter(
            sha256__in=digests[offset : offset + 1000],
            _pulp_domain=pulp_domain,
        ).values_list("path", "sha256", "pk")
        page_pks.update({(path, sha256): pk for path, sha256, pk in existing_pages})

    missing_pages = [
        (path, artifact.sha256)
        for path, artifact in dir_to_artifact.items()
        if (path, artifact.sha256) not in page_pks
    ]
    if missing_pages:
        # Django does not support bulk_create() for multi-table inherited models.
        # Create the Content parents through the ORM, then insert the child-table
        # fields in true multi-row statements under the same transaction.
        parent_rows = []
        child_rows = []
        for page_path, sha256 in missing_pages:
            parent = Content(
                pulp_type=MavenIndexPage.get_pulp_type(),
                pulp_domain=pulp_domain,
            )
            parent_rows.append(parent)
            child_rows.append((parent.pk, page_path, sha256, pulp_domain.pk))

        table = connection.ops.quote_name(MavenIndexPage._meta.db_table)
        columns = (
            MavenIndexPage._meta.pk.column,
            MavenIndexPage._meta.get_field("path").column,
            MavenIndexPage._meta.get_field("sha256").column,
            MavenIndexPage._meta.get_field("_pulp_domain").column,
        )
        quoted_columns = ", ".join(connection.ops.quote_name(column) for column in columns)
        row_placeholders = f"({', '.join(['%s'] * len(columns))})"
        insert_prefix = f"INSERT INTO {table} ({quoted_columns}) VALUES "

        try:
            with transaction.atomic():
                Content.objects.bulk_create(parent_rows, batch_size=500)
                with connection.cursor() as cursor:
                    for offset in range(0, len(child_rows), 1000):
                        batch = child_rows[offset : offset + 1000]
                        values_sql = ", ".join([row_placeholders] * len(batch))
                        params = [value for row in batch for value in row]
                        cursor.execute(f"{insert_prefix}{values_sql}", params)
        except IntegrityError:
            # Another task can create a matching page after the initial lookup. The
            # batch transaction has rolled back, so resolve only this rare race with
            # the regular collision-safe save path.
            for page_path, sha256 in missing_pages:
                page = MavenIndexPage(
                    path=page_path,
                    sha256=sha256,
                    _pulp_domain=pulp_domain,
                )
                try:
                    with transaction.atomic():
                        page.save()
                except IntegrityError:
                    page = MavenIndexPage.objects.get(
                        path=page_path,
                        sha256=sha256,
                        _pulp_domain=pulp_domain,
                    )
                page_pks[(page_path, sha256)] = page.pk
        else:
            page_pks.update(
                {
                    (path, sha256): parent.pk
                    for (path, sha256), parent in zip(
                        missing_pages,
                        parent_rows,
                        strict=True,
                    )
                }
            )

    return {path: page_pks[(path, artifact.sha256)] for path, artifact in dir_to_artifact.items()}


class MavenRemote(Remote, AutoAddObjPermsMixin):
    """
    A Remote for MavenArtifact.

    Define any additional fields for your new importer if needed.
    """

    TYPE = "maven"

    @staticmethod
    def get_remote_artifact_content_type(relative_path=None):
        """
        Returns content type that is found at the relative_path.

        Returns None for maven-metadata.xml, its checksum sidecar files, and
        .meta/prefixes.txt so the pull-through handler streams them from the
        remote without saving locally.
        """
        if relative_path and (
            relative_path.endswith(
                (
                    "/maven-metadata.xml",
                    ".xml.md5",
                    ".xml.sha1",
                    ".xml.sha224",
                    ".xml.sha256",
                    ".xml.sha384",
                    ".xml.sha512",
                )
            )
            or relative_path == ".meta/prefixes.txt"
        ):
            return None
        return MavenArtifact

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [  # noqa: RUF012
            ("manage_roles_mavenremote", "Can manage roles on Maven remote"),
        ]


# Checksum sidecars served alongside a dynamically generated maven-metadata.xml.
_METADATA_CHECKSUM_EXTS = {".md5": "md5", ".sha1": "sha1", ".sha256": "sha256"}


def _is_artifact_metadata_request(path):
    """True when ``path`` targets a maven-metadata.xml or one of its checksum sidecars."""
    last_segment = path.rsplit("/", 1)[-1]
    if last_segment == "maven-metadata.xml":
        return True
    return any(last_segment == "maven-metadata.xml" + ext for ext in _METADATA_CHECKSUM_EXTS)


def _unversioned_metadata_response(repository, path):
    """Build the artifact-level maven-metadata.xml (or a checksum sidecar) from live content.

    Returns an aiohttp ``Response``, or ``None`` when this is not an artifact-level request
    (version-level SNAPSHOT metadata is still materialized and served by the default handler)
    or the coordinates have no live versions (let the default handler answer, e.g. with a 404).
    """
    import email.utils
    import hashlib

    from aiohttp.web import Response

    from pulpcore.plugin.models import RepositoryContent

    from pulp_maven.app.tasks import _build_maven_metadata_xml
    from pulp_maven.app.versions import maven_version_key

    last_segment = path.rsplit("/", 1)[-1]
    checksum_algorithm = next(
        (alg for ext, alg in _METADATA_CHECKSUM_EXTS.items() if last_segment.endswith(ext)),
        None,
    )

    group_id, artifact_id, version = MavenMetadata.metadata_coordinates_from_path(path)
    if version is not None:
        return None

    live = RepositoryContent.objects.filter(
        repository_id=repository.pk,
        content_id=OuterRef("pk"),
        **repository._live_membership_filter(),
    )
    live_artifacts = MavenArtifact.objects.filter(
        Exists(live),
        group_id=group_id,
        artifact_id=artifact_id,
    )
    versions = list(live_artifacts.values_list("version", flat=True).distinct())
    if not versions:
        return None

    # Derive <lastUpdated> from the live content (the newest artifact's immutable creation time)
    # rather than the wall clock, so repeated generations of unchanged content -- in particular a
    # client's separately fetched document and checksum sidecar -- are byte-identical.
    last_updated = live_artifacts.aggregate(latest=Max("pulp_created"))["latest"]
    metadata_xml = _build_maven_metadata_xml(
        group_id,
        artifact_id,
        sorted(versions, key=maven_version_key),
        last_updated=last_updated,
    )
    if checksum_algorithm is not None:
        body = hashlib.new(checksum_algorithm, metadata_xml).hexdigest().encode("utf-8")
        content_type = "text/plain"
    else:
        body = metadata_xml
        content_type = "application/xml"
    # Serve caching validators so the CDN and pulp's content cache can revalidate unchanged
    # metadata rather than regenerate and re-send it on every request. This document is built per
    # request, so it carries the validators a stored file response would: an ETag over the exact
    # bytes served and a Last-Modified from the newest live artifact's (immutable) creation time --
    # both deterministic for unchanged content, so repeated generations revalidate cleanly. The
    # ``must-revalidate`` directive keeps live content fresh: a new upload is never masked by a
    # cached copy. This mirrors the index-page response above.
    headers = {
        "ETag": f'"{hashlib.sha256(body).hexdigest()}"',
        "Cache-Control": "public, max-age=0, must-revalidate",
    }
    if last_updated is not None:
        headers["Last-Modified"] = email.utils.formatdate(last_updated.timestamp(), usegmt=True)
    return Response(body=body, content_type=content_type, charset="utf-8", headers=headers)


class MavenDistribution(Distribution, AutoAddObjPermsMixin):
    """
    Distribution for 'maven' content.
    """

    TYPE = "maven"

    def content_handler(self, path):
        """Serve pre-generated HTML index pages inline, bypassing redirect-to-object-storage.

        When a client requests a directory URL, pulpcore's default path calls
        `_serve_content_artifact` which issues a 302 redirect to S3/Azure/GCS for the
        index.html artifact. That redirect changes the Content-Type to
        ``attachment`` and breaks browser rendering.

        Instead, read the small HTML bytes here and return an inline response so that
        directory listings are always served directly, regardless of storage backend.
        """
        from os.path import join

        from aiohttp.web import HTTPMovedPermanently, HTTPNotFound, Response

        from pulpcore.plugin.models import ContentArtifact

        from pulp_maven.app.path_index.content import indexed_response

        response = indexed_response(self, path)
        if response is not None:
            return response

        # Unversioned repositories serve the artifact-level maven-metadata.xml (and its checksum
        # sidecars) dynamically from their live content rather than materializing it as a stored
        # MavenMetadata unit (pulp/pulp_maven#601). The cheap filename check gates the repository
        # lookup so only maven-metadata.xml requests pay for it.
        if (
            self.repository_id
            and self.remote_id is None
            and path
            and _is_artifact_metadata_request(path)
        ):
            # self.repository is the master Repository; cast to MavenRepository for
            # _live_membership_filter(). `versioned` is a base field, so gate on it first to
            # skip the cast for versioned repositories.
            if not self.repository.versioned:
                repository = self.repository.cast()
                metadata_response = _unversioned_metadata_response(repository, path)
                if metadata_response is not None:
                    return metadata_response

        # Resolve the live repository version for this distribution.
        if self.repository_version_id:
            version = self.repository_version
        elif self.repository_id:
            version = self.repository.latest_version()
        else:
            return None

        if version is None:
            return None

        if self.repository_id and self.remote_id is None:
            # Check the bloom filter for the repository if configured
            if not bloom_filter_might_contain(self.repository, path, join(path, "index.html")):
                # Cache the 404 response for the bloom filtered path
                class BloomFiltered(HTTPNotFound):
                    cacheable = True

                raise BloomFiltered(headers={"X-Pulp-Bloom-Filtered": "True"})
        # For paths WITHOUT a trailing slash, check whether a pre-generated index page
        # exists.  If so issue a redirect to the trailing-slash form; the next request
        # will be served inline by the branch below.  The normal fallback (line ~851 in
        # handler.py) only does this redirect when using on-demand list_directory(), not
        # when an index.html ContentArtifact is found, so we handle it here instead.
        if path and not path.endswith("/"):
            # Skip the DB lookup for obvious file requests (any path whose last segment
            # contains a dot — .jar, .pom, .sha1, .xml, etc.).  content_handler is called
            # for every request, so this avoids a wasted ContentArtifact query per download.
            last_segment = path.rsplit("/", 1)[-1] if "/" in path else path
            if "." in last_segment:
                return None

            has_index = ContentArtifact.objects.filter(
                Exists(version._content_relationships().filter(content_id=OuterRef("content_id"))),
                content__pulp_type="maven.index-page",
                relative_path=f"{path}/index.html",
            ).exists()
            if has_index:
                raise HTTPMovedPermanently(f"{last_segment}/")
            return None

        # For paths WITH a trailing slash (or the distribution root ""), serve the
        # pre-generated index page inline as text/html, bypassing _serve_content_artifact
        # which would issue a 302 redirect to object storage.
        index_rel_path = f"{path}index.html"
        ca = (
            ContentArtifact.objects.filter(
                Exists(version._content_relationships().filter(content_id=OuterRef("content_id"))),
                content__pulp_type="maven.index-page",
                relative_path=index_rel_path,
            )
            .select_related("artifact")
            .first()
        )

        if ca is None or ca.artifact is None:
            return None

        with ca.artifact.file.open("rb") as fh:
            html_bytes = fh.read()

        return Response(
            body=html_bytes,
            content_type="text/html",
            charset="utf-8",
            headers={
                "ETag": f'"{ca.artifact.sha256}"',
                "Cache-Control": "public, max-age=0, must-revalidate",
            },
        )

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [  # noqa: RUF012
            ("manage_roles_mavendistribution", "Can manage roles on Maven distribution"),
        ]


class MavenRepository(Repository, AutoAddObjPermsMixin):
    """
    Repository for "maven" content.
    """

    TYPE = "maven"
    CONTENT_TYPES = [MavenArtifact, MavenMetadata, MavenPackage, MavenIndexPage]  # noqa: RUF012
    REMOTE_TYPES = [MavenRemote]  # noqa: RUF012
    PULL_THROUGH_SUPPORTED = True

    def new_version(self, base_version=None):
        """Allow seeding an unversioned repository from a ``base_version``.

        pulpcore forbids ``base_version`` for unversioned repositories (there are no versions
        to base on). Maven permits it as a one-way migration aid: modifying an unversioned
        repository and supplying the version of some (typically versioned) repository copies
        that version's content into the unversioned repository's current state, so a user can
        switch an existing repository's content over to an unversioned repository.

        Only the real maven content is carried over -- the pre-generated ``MavenIndexPage``
        HTML listings are deliberately excluded, because an unversioned repository renders its
        directory listings dynamically from pulpcore's ``RepositoryContentArtifact`` path index
        rather than from stored index pages. ``finalize_new_version`` then regenerates
        maven-metadata.xml for the seeded artifacts.
        """
        if not self.versioned and base_version is not None:
            # base_version=None here returns an empty membership without pulpcore raising;
            # we seed it ourselves, excluding the pre-generated HTML index pages.
            membership = super().new_version(base_version=None)
            membership.set_content(
                base_version.content.exclude(pulp_type=MavenIndexPage.get_pulp_type())
            )
            return membership
        return super().new_version(base_version=base_version)

    def _live_membership_filter(self):
        """Filter kwarg selecting the rows that make up this repository's current content.

        For a versioned repository the live rows are those not yet removed
        (``version_removed__isnull=True``). An unversioned repository tracks membership on
        ``version_added`` (NULL means present), and converting from versioned leaves the old
        ``version_added``-set/``version_removed``-NULL rows behind as inert history — so the
        versioned filter would match content that is no longer live.
        """
        if self.versioned:
            return {"version_removed__isnull": True}
        return {"version_added__isnull": True}

    def pull_through_add_content(self, content_artifact):
        """Use a task that skips metadata generation for pull-through content."""
        from pulpcore.plugin.models import RepositoryContent

        cpk = content_artifact.content_id
        already_present = RepositoryContent.objects.filter(
            content__pk=cpk, repository=self, **self._live_membership_filter()
        )
        if not cpk or already_present.exists():
            return None

        from pulpcore.plugin.tasking import dispatch

        from pulp_maven.app.tasks import pull_through_aadd_and_remove

        body = {
            "repository_pk": self.pk,
            "add_content_units": [cpk],
            "remove_content_units": [],
        }
        return dispatch(
            pull_through_aadd_and_remove,
            kwargs=body,
            exclusive_resources=[self],
            immediate=True,
        )

    async def async_pull_through_add_content(self, content_artifact):
        """Use a task that skips metadata generation for pull-through content."""
        from pulpcore.plugin.models import RepositoryContent

        cpk = content_artifact.content_id
        already_present = RepositoryContent.objects.filter(
            content__pk=cpk, repository=self, **self._live_membership_filter()
        )
        if not cpk or await already_present.aexists():
            return None

        from pulpcore.plugin.tasking import adispatch

        from pulp_maven.app.tasks import pull_through_aadd_and_remove

        body = {
            "repository_pk": self.pk,
            "add_content_units": [cpk],
            "remove_content_units": [],
        }
        return await adispatch(
            pull_through_aadd_and_remove,
            kwargs=body,
            exclusive_resources=[self],
            immediate=True,
        )

    def finalize_new_version(self, new_version):
        """Remove duplicates, ensure packages, and generate metadata and index pages."""
        if not self.versioned:
            # Unversioned repositories serve their current state dynamically from pulpcore's
            # RepositoryContentArtifact path index (pulp/pulpcore PULP-2550): directory listings
            # and files are rendered on demand, and one-live-unit-per-path is enforced by the slot
            # index -- so the content-based remove_duplicates (racy without a lock, and redundant
            # with the slot index), the pre-generated HTML index pages, the bloom filter and the
            # version-keyed immutable path index are all skipped. Maven metadata still has to be
            # refreshed whenever an artifact version is added or removed, so packages and
            # maven-metadata.xml are regenerated below as they are for versioned repositories --
            # except during conversion (_conversion_ctx), where the content (including the
            # maven-metadata.xml and package units) is carried over from the versioned latest version
            # verbatim, so regenerating it is redundant and, at millions of artifacts, would dominate
            # the conversion.
            if not getattr(_pull_through_ctx, "active", False) and not getattr(
                _conversion_ctx, "active", False
            ):
                self._ensure_packages(new_version)
                self._generate_metadata(new_version)
            return
        remove_duplicates(new_version)
        if not getattr(_pull_through_ctx, "active", False):
            # Converting back to versioned carries the live content over verbatim: packages are
            # already present, so skip regenerating them. Index pages still need regenerating for the
            # directories whose listings changed while unversioned -- _generate_index_pages
            # auto-scopes to the added/removed content, and rebuilds from the carried-forward pages.
            if not getattr(_conversion_ctx, "active", False):
                self._ensure_packages(new_version)
                self._generate_metadata(new_version)
            else:
                # Unversioned repositories no longer materialize the artifact-level
                # maven-metadata.xml (pulp/pulp_maven#601); a versioned repository serves it from
                # stored content, so (re)generate it for the GAs changed while unversioned.
                # _generate_metadata is delta-scoped (changed_in), so this scales with the
                # conversion delta rather than the repository size.
                self._generate_metadata(new_version)
            self._generate_index_pages(new_version)
            self._generate_bloom_filter(new_version)

        from pulp_maven.app.path_index.publish import finalize

        finalize(self, new_version)

    @hook(AFTER_CREATE)
    @hook(AFTER_UPDATE, when="pulp_labels", has_changed=True)
    def update_bloom_filter(self):
        """Update the Bloom filter for the repository if configured."""
        from pulp_maven.app.tasks import generate_bloom_filter

        if self.pulp_labels.get(BLOOM_FILTER_CONFIG_LABEL):
            generate_bloom_filter(self.pk)
        else:
            delete_bloom_filter(self)

    @hook(AFTER_DELETE)
    def delete_redis_bloom_filter(self):
        """Remove the repository's Bloom filter from Redis."""
        delete_bloom_filter(self)

    def _changed_rows(
        self,
        model,
        match_fields,
        coords,
        versioned_qs,
        select_columns,
        *,
        present=None,
        live=True,
        distinct=False,
        extra_q=None,
        extra_where="",
        extra_params=(),
    ):
        """Rows of ``select_columns`` for ``model`` at the changed ``coords`` (``match_fields`` tuples).

        Versioned repositories filter the model with the correlated-coordinate ``EXISTS``
        (:func:`_same_coordinates` over ``versioned_qs``), plus ``present`` and ``extra_q`` when
        given. Unversioned repositories join the explicit coordinate arrays on the indexed
        coordinate columns and return the columns directly (:func:`_live_coordinate_rows`), with
        ``extra_where``/``extra_params`` as the SQL equivalent of ``extra_q`` and ``live`` scoping to
        the repository's live rows (``live=False`` matches every row at the coordinates in the
        domain). The live ``EXISTS`` already covers ``present``, so the unversioned path omits it.
        Both return an iterable of ``select_columns`` value tuples.
        """
        if self.versioned:
            qs = model.objects.filter(_same_coordinates(match_fields, versioned_qs))
            if present is not None:
                qs = qs.filter(present)
            if extra_q is not None:
                qs = qs.filter(extra_q)
            rows = qs.values_list(*select_columns)
            return rows.distinct() if distinct else rows
        return _live_coordinate_rows(
            model,
            match_fields,
            coords,
            self.pulp_domain_id,
            select_columns,
            repo_pk=self.pk if live else None,
            distinct=distinct,
            extra_where=extra_where,
            extra_params=extra_params,
        )

    def _ensure_packages(self, new_version):
        """Manage MavenPackage version membership. Creates missing packages when a POM is available."""
        from django.db.models import F, Value
        from django.db.models.functions import Concat

        from pulpcore.plugin.models import ContentArtifact

        removed_artifacts = changed_in(new_version, MavenArtifact, added=False)
        added_gavs = set(
            changed_in(new_version, MavenArtifact, removed=False)
            .values_list(*GAV_FIELDS)
            .distinct()
        )
        removed_gavs = set(removed_artifacts.values_list(*GAV_FIELDS).distinct()) - added_gavs
        if not added_gavs and not removed_gavs:
            return

        present = present_in(new_version)
        changed_gavs = added_gavs | removed_gavs
        changed_artifacts = changed_in(new_version, MavenArtifact)
        # Added files are in the version, so their GAVs are live. A GAV whose files were removed
        # stays live while any of its files remain.
        live_gavs = set(added_gavs)
        if removed_gavs:
            live_gavs.update(
                self._changed_rows(
                    MavenArtifact,
                    GAV_FIELDS,
                    removed_gavs,
                    removed_artifacts,
                    GAV_FIELDS,
                    present=present,
                    distinct=True,
                )
            )

        existing_pkgs = {
            (group_id, artifact_id, version): pk
            for group_id, artifact_id, version, pk in self._changed_rows(
                MavenPackage,
                GAV_FIELDS,
                changed_gavs,
                changed_artifacts,
                (*GAV_FIELDS, "pk"),
                live=False,
                extra_q=Q(_pulp_domain=self.pulp_domain),
            )
        }
        gavs_needing_pom = {
            gav for gav in live_gavs if gav not in existing_pkgs or gav[2].endswith("-SNAPSHOT")
        }

        pom_cas = {}
        if gavs_needing_pom:
            pom_pk_to_gav = {}
            for pk, *gav in self._changed_rows(
                MavenArtifact,
                GAV_FIELDS,
                changed_gavs,
                changed_artifacts,
                ("pk", *GAV_FIELDS),
                present=present,
                extra_q=Q(
                    filename=Concat(F("artifact_id"), Value("-"), F("version"), Value(".pom"))
                ),
                extra_where="m.filename = m.artifact_id || '-' || m.version || '.pom'",
            ):
                if tuple(gav) in gavs_needing_pom:
                    pom_pk_to_gav[pk] = tuple(gav)
            for ca in ContentArtifact.objects.filter(
                content_id__in=pk_queryset(Content, pom_pk_to_gav).values("pk"),
                artifact__isnull=False,
            ).select_related("artifact"):
                pom_cas[pom_pk_to_gav[ca.content_id]] = ca
        pom_meta = _parse_poms(pom_cas)

        new_pkgs = []
        refreshed_pkgs = []
        for gav, ca in pom_cas.items():
            meta = pom_meta.get(gav)
            if gav not in existing_pkgs:
                pkg = MavenPackage(
                    group_id=gav[0],
                    artifact_id=gav[1],
                    version=gav[2],
                    _pulp_domain=self.pulp_domain,
                    pulp_domain=self.pulp_domain,
                )
                if meta:
                    pkg._apply_pom_meta(meta)
                new_pkgs.append(pkg)
            elif meta:  # A SNAPSHOT POM may have changed.
                pkg = MavenPackage(
                    pk=existing_pkgs[gav],
                    _pulp_domain=self.pulp_domain,
                    pulp_domain=self.pulp_domain,
                )
                pkg._apply_pom_meta(meta)
                refreshed_pkgs.append(pkg)
        new_pkgs.sort(key=lambda pkg: (pkg.group_id, pkg.artifact_id, pkg.version))
        for pkg in bulk_create_content(new_pkgs):
            existing_pkgs[(pkg.group_id, pkg.artifact_id, pkg.version)] = pkg.pk
        if refreshed_pkgs:
            MavenPackage.objects.bulk_update(
                refreshed_pkgs, MavenPackage.POM_META_FIELDS, batch_size=500
            )

        package_pks = [existing_pkgs[gav] for gav in live_gavs if gav in existing_pkgs]
        if package_pks:
            new_version.add_content(pk_queryset(MavenPackage, package_pks))

        dead_gavs = removed_gavs - live_gavs
        if dead_gavs:
            dead_pks = [
                pk
                for pk, *gav in self._changed_rows(
                    MavenPackage,
                    GAV_FIELDS,
                    removed_gavs,
                    removed_artifacts,
                    ("pk", *GAV_FIELDS),
                    present=present,
                )
                if tuple(gav) in dead_gavs
            ]
            if dead_pks:
                new_version.remove_content(pk_queryset(MavenPackage, dead_pks))

    def _ensure_packages_full_scan(self, new_version):
        """Reconcile MavenPackage membership across the whole version.

        Diffs in-memory sets rather than building per-GAV ``OR`` filters, which would exceed
        PostgreSQL's bound-parameter limit on large repositories. POM parsing is parallelized.
        Associates every POM-backed GAV's package (creating missing ones) and removes packages
        whose GAV no longer has a POM.
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed

        from pulpcore.plugin.models import ContentArtifact

        from pulp_maven.app.pom import parse_pom_metadata

        def _chunked(seq, size=1000):
            seq = list(seq)
            for i in range(0, len(seq), size):
                yield seq[i : i + size]

        # 1. POM-backed GAVs in the version, with each POM artifact's content pk.
        pom_content_pk_by_gav = {}
        for row in (
            MavenArtifact.objects.filter(pk__in=new_version.content, filename__endswith=".pom")
            .values("pk", "group_id", "artifact_id", "version", "filename")
            .iterator()
        ):
            gav = (row["group_id"], row["artifact_id"], row["version"])
            if row["filename"] == f"{gav[1]}-{gav[2]}.pom":
                pom_content_pk_by_gav[gav] = row["pk"]
        pom_gavs = set(pom_content_pk_by_gav)

        # 2. MavenPackages already associated with this version (GAV -> pk).
        pkg_pk_in_version = {
            (g, a, v): pk
            for g, a, v, pk in MavenPackage.objects.filter(pk__in=new_version.content)
            .values_list("group_id", "artifact_id", "version", "pk")
            .iterator()
        }

        # 3. Every MavenPackage in the domain (GAV -> pk): reuse existing rows, spot GAVs to create.
        domain_pkg_pk_by_gav = {
            (g, a, v): pk
            for g, a, v, pk in MavenPackage.objects.filter(_pulp_domain=self.pulp_domain)
            .values_list("group_id", "artifact_id", "version", "pk")
            .iterator()
        }

        # 4. POM GAVs that need a POM read: no package yet, or SNAPSHOT (refresh metadata).
        gavs_needing_pom = {
            gav
            for gav in pom_gavs
            if gav not in domain_pkg_pk_by_gav or gav[2].endswith("-SNAPSHOT")
        }

        # 5. Load those POM artifacts (chunked to bound query size) and parse them in parallel.
        parsed_meta = {}
        ca_by_gav = {}
        if gavs_needing_pom:
            pk_to_gav = {pom_content_pk_by_gav[g]: g for g in gavs_needing_pom}
            for chunk in _chunked(pk_to_gav.keys()):
                for ca in (
                    ContentArtifact.objects.filter(content_id__in=chunk)
                    .select_related("artifact")
                    .iterator()
                ):
                    gav = pk_to_gav.get(ca.content_id)
                    if gav and ca.artifact:
                        ca_by_gav[gav] = ca

            # Threads only read files and return dicts; all DB writes stay on the main thread.
            def _parse(ca):
                try:
                    with ca.artifact.file.open("rb") as fh:
                        return parse_pom_metadata(fh)
                except Exception:
                    logger.warning("repair_packages: failed to parse POM %s", ca.artifact.file.name)
                    return None

            with ThreadPoolExecutor(max_workers=10) as pool:
                futures = {pool.submit(_parse, ca): gav for gav, ca in ca_by_gav.items()}
                for fut in as_completed(futures):
                    parsed_meta[futures[fut]] = fut.result()

        # 6. Create missing packages and apply parsed metadata.
        pkg_pk_by_gav = dict(domain_pkg_pk_by_gav)
        to_update = []
        created = 0
        skipped_unreadable = 0
        for gav in gavs_needing_pom:
            # A brand-new package can't be created without a readable POM.
            if gav not in domain_pkg_pk_by_gav and gav not in ca_by_gav:
                skipped_unreadable += 1
                continue
            pkg, was_created = MavenPackage.objects.get_or_create(
                group_id=gav[0], artifact_id=gav[1], version=gav[2], _pulp_domain=self.pulp_domain
            )
            pkg_pk_by_gav[gav] = pkg.pk
            created += int(was_created)
            meta = parsed_meta.get(gav)
            if meta:
                pkg._apply_pom_meta(meta)
                to_update.append(pkg)
        if to_update:
            MavenPackage.objects.bulk_update(
                to_update, MavenPackage.POM_META_FIELDS, batch_size=500
            )

        # 7. Associate every POM GAV's package not already present (chunked to bound query size).
        want_pks = {pkg_pk_by_gav[g] for g in pom_gavs if g in pkg_pk_by_gav}
        add_pks = want_pks - set(pkg_pk_in_version.values())
        for chunk in _chunked(add_pks, 10000):
            new_version.add_content(MavenPackage.objects.filter(pk__in=chunk))

        # 8. Dead reconcile: drop version packages whose GAV no longer has a POM.
        dead_pks = [pk for gav, pk in pkg_pk_in_version.items() if gav not in pom_gavs]
        for chunk in _chunked(dead_pks, 10000):
            new_version.remove_content(MavenPackage.objects.filter(pk__in=chunk))

        logger.info(
            "repair_packages: full-scan reconcile pom_gavs=%d created=%d associated=%d removed=%d "
            "skipped_unreadable=%d",
            len(pom_gavs),
            created,
            len(add_pks),
            len(dead_pks),
            skipped_unreadable,
        )

    def _metadata_lock_key(self):
        """Advisory-lock key serializing metadata/prefixes.txt writes for this repository.

        A single per-repository key, not one per (group_id, artifact_id): every unversioned
        finalize must also update the repository's one prefixes.txt, so all metadata generation in
        a repository already serialized on that single resource -- per-GA locks bought no real
        parallelism. They were also unbounded (one advisory lock per changed GA): a large add, or a
        conversion that counts every GA as added, could take tens of thousands of advisory locks in
        one transaction and exhaust PostgreSQL's shared lock table (``out of shared memory``),
        failing the operation and affecting unrelated sessions. One lock per transaction removes
        that failure mode.
        """
        return f"pulp_maven:meta:{self.pk}"

    @staticmethod
    def _advisory_xact_lock(key_text):
        """Take a transaction-scoped PostgreSQL advisory lock keyed on an arbitrary string."""
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [key_text])

    def _acquire_metadata_lock(self):
        """Take the single per-repository metadata lock (see _metadata_lock_key)."""
        self._advisory_xact_lock(self._metadata_lock_key())

    def _generate_metadata(self, new_version):
        """Generate maven-metadata.xml and checksums for affected (group_id, artifact_id) pairs.

        Unversioned repositories deploy in-request without a repository lock, so the read of a
        GA's current versions and the write of its maven-metadata.xml (and the repository's shared
        prefixes.txt) must not interleave with a concurrent deploy to the same repository. A single
        transaction-scoped per-repository advisory lock serializes concurrent unversioned deploys to
        the same repository. Versioned repositories already hold the repository lock.
        """
        changed_artifacts = changed_in(new_version, MavenArtifact)
        added_gavs = set(
            changed_in(new_version, MavenArtifact, removed=False)
            .values_list(*GAV_FIELDS)
            .distinct()
        )
        removed_gavs = set(
            changed_in(new_version, MavenArtifact, added=False).values_list(*GAV_FIELDS).distinct()
        )
        if not added_gavs and not removed_gavs:
            return
        if not self.versioned:
            # When finalize runs inside an outer transaction this atomic() is a savepoint, so the
            # transaction-scoped advisory lock binds to the outer transaction and is held until it
            # commits -- past this block. That is strictly more conservative (correct, slightly less
            # parallel), never a missed lock.
            with transaction.atomic():
                self._acquire_metadata_lock()
                self._generate_metadata_body(
                    new_version, changed_artifacts, added_gavs, removed_gavs
                )
        else:
            self._generate_metadata_body(new_version, changed_artifacts, added_gavs, removed_gavs)

    def _generate_metadata_body(self, new_version, changed_artifacts, added_gavs, removed_gavs):
        """Compute and persist maven-metadata.xml, checksums and prefixes.txt for the changed GAs."""
        from pulp_maven.app.tasks import (
            METADATA_FILENAMES,
            _metadata_entry,
            _save_metadata_batch,
            _version_level_metadata_entry,
        )

        present = present_in(new_version)
        changed_ga_coords = {
            (group_id, artifact_id) for group_id, artifact_id, _ in added_gavs | removed_gavs
        }
        stale_pks = {
            pk
            for (pk,) in self._changed_rows(
                MavenMetadata,
                GA_FIELDS,
                changed_ga_coords,
                changed_artifacts,
                ("pk",),
                present=present,
                extra_q=Q(version=None, filename__in=METADATA_FILENAMES),
                extra_where="m.version IS NULL AND m.filename = ANY(%s)",
                extra_params=(list(METADATA_FILENAMES),),
            )
        }
        if self.versioned:
            versions_by_pair = defaultdict(set)
            for group_id, artifact_id, version in self._changed_rows(
                MavenArtifact,
                GA_FIELDS,
                changed_ga_coords,
                changed_artifacts,
                GAV_FIELDS,
                present=present,
                distinct=True,
            ):
                versions_by_pair[(group_id, artifact_id)].add(version)
            entries = [
                _metadata_entry(group_id, artifact_id, sorted(versions))
                for (group_id, artifact_id), versions in versions_by_pair.items()
            ]
        else:
            # Unversioned repositories serve the artifact-level maven-metadata.xml dynamically
            # from live content in the content handler (pulp/pulp_maven#601), so it is not
            # materialized here. Any previously stored artifact-level metadata is still collected
            # in ``stale_pks`` above and removed below. Version-level SNAPSHOT metadata is still
            # generated (appended below).
            entries = []

        changed_gav_coords = added_gavs | removed_gavs
        if any(version.endswith("-SNAPSHOT") for _, _, version in changed_gav_coords):
            stale_pks.update(
                pk
                for (pk,) in self._changed_rows(
                    MavenMetadata,
                    GAV_FIELDS,
                    changed_gav_coords,
                    changed_artifacts,
                    ("pk",),
                    present=present,
                    extra_q=Q(version__endswith="-SNAPSHOT", filename__in=METADATA_FILENAMES),
                    extra_where="m.version LIKE %s AND m.filename = ANY(%s)",
                    extra_params=("%-SNAPSHOT", list(METADATA_FILENAMES)),
                )
            )
            snapshot_filenames = defaultdict(list)
            for group_id, artifact_id, version, filename in self._changed_rows(
                MavenArtifact,
                GAV_FIELDS,
                changed_gav_coords,
                changed_artifacts,
                (*GAV_FIELDS, "filename"),
                present=present,
                extra_q=Q(version__endswith="-SNAPSHOT"),
                extra_where="m.version LIKE %s",
                extra_params=("%-SNAPSHOT",),
            ):
                snapshot_filenames[(group_id, artifact_id, version)].append(filename)
            entries.extend(
                _version_level_metadata_entry(*gav, filenames)
                for gav, filenames in snapshot_filenames.items()
            )

        new_pks = _save_metadata_batch(entries, self.pulp_domain)
        old_prefixes_pks, new_prefixes_pks = self._update_prefixes_txt(
            new_version, added_gavs, removed_gavs
        )
        # One removal and one addition: each rewrites the version's whole content list.
        to_remove = (stale_pks | set(old_prefixes_pks)) - set(new_pks)
        if to_remove:
            new_version.remove_content(pk_queryset(MavenMetadata, to_remove))
        to_add = new_pks + new_prefixes_pks
        if to_add:
            new_version.add_content(pk_queryset(MavenMetadata, to_add))

    def _update_prefixes_txt(self, new_version, added_gavs, removed_gavs):
        """Decide whether .meta/prefixes.txt changes; return (pks to remove, pks to add).

        Prefixes of added artifacts are checked against the current file, and only prefixes of
        removed artifacts are looked up in the version, so the full scan of every group_id in the
        version only runs when the prefix set actually changes (or there is no file yet).
        """
        from pulp_maven.app.tasks import (
            PREFIXES_TXT_FILENAME,
            _compute_prefix,
            _save_prefixes_txt,
        )

        present = present_in(new_version)
        old_pks = list(
            MavenMetadata.objects.filter(present, filename=PREFIXES_TXT_FILENAME).values_list(
                "pk", flat=True
            )
        )
        old_prefixes = _read_prefixes_txt(old_pks)
        added_prefixes = {_compute_prefix(group_id) for group_id, _, _ in added_gavs}
        removed_prefixes = {_compute_prefix(group_id) for group_id, _, _ in removed_gavs}
        if old_prefixes is not None:
            if added_prefixes <= old_prefixes and all(
                _prefix_in_version(prefix, present)
                for prefix in (removed_prefixes - added_prefixes) & old_prefixes
            ):
                return [], []

        current_prefixes = {
            _compute_prefix(group_id)
            for group_id in MavenArtifact.objects.filter(present)
            .values_list("group_id", flat=True)
            .distinct()
            .iterator()
        }
        if current_prefixes == old_prefixes:
            return [], []
        new_pks = _save_prefixes_txt(current_prefixes, self.pulp_domain) if current_prefixes else []
        return old_pks, new_pks

    def _generate_index_pages(self, new_version, affected_paths=None):
        """Generate HTML index pages for directory paths touched by this version.

        Args:
            new_version: The repository version being finalised.
            affected_paths: Optional set of directory path strings (each ending in ``/``
                or the empty string ``""`` for the root). When *None* (the default),
                the set is computed from ``new_version.added()`` and
                ``new_version.removed()`` — used during normal ``finalize_new_version``.
                Pass an explicit set (e.g. from ``repair_index_pages``) to regenerate a
                specific or complete collection of directories regardless of the diff.
        """

        from pulpcore.plugin.content import Handler
        from pulpcore.plugin.models import (
            Artifact,
            ContentArtifact,
            RemoteArtifact,
            RepositoryContent,
        )

        from pulp_maven.app.tasks import _parse_index_pages, _save_artifacts_batch

        def file_or_directory_name(directory_path, relative_path):
            result = re.match(r"({})([^\/]*)(\/*)".format(re.escape(directory_path)), relative_path)
            return "{}{}".format(result.groups()[1], result.groups()[2])

        def ancestor_directory_paths(directory_path):
            yield ""
            parts = directory_path.rstrip("/").split("/") if directory_path else []
            for index in range(1, len(parts) + 1):
                yield "/".join(parts[:index]) + "/"

        # Track whether the caller passed an explicit path set (the repair case).
        # The two strategies below are chosen based on this flag.
        bulk_mode = affected_paths is not None
        MARTIFACT_TYPE = MavenArtifact.get_pulp_type()
        METADATA_TYPE = MavenMetadata.get_pulp_type()

        AddPath = namedtuple("AddPath", ["relative_path", "artifact_size"])
        RemovePath = namedtuple("RemovePath", ["relative_path", "artifact_size"])

        if affected_paths is None:
            # Compute all ancestor directory paths for added/removed non-index content.
            pulp_type_q = Q(content__pulp_type__in=[MARTIFACT_TYPE, METADATA_TYPE])
            added_pks = RepositoryContent.objects.filter(
                pulp_type_q,
                repository=self,
                version_added=new_version,
            ).values_list("content_id", flat=True)
            removed_pks = RepositoryContent.objects.filter(
                pulp_type_q,
                repository=self,
                version_removed=new_version,
            ).values_list("content_id", flat=True)

            all_content_pks = added_pks | removed_pks
            if not all_content_pks.exists():
                return
            affected_paths = defaultdict(list)
            for pks, path_type in ((added_pks, AddPath), (removed_pks, RemovePath)):
                changed_paths = (
                    ContentArtifact.objects.filter(content_id__in=pks)
                    .values_list("relative_path", "artifact__size")
                    .iterator()
                )
                for relative_path, artifact_size in changed_paths:
                    parts = relative_path.split("/")
                    for i in range(len(parts)):
                        directory_path = "" if i == 0 else "/".join(parts[:i]) + "/"
                        affected_paths[directory_path].append(
                            path_type(relative_path, artifact_size)
                        )

        if not affected_paths:
            return

        # Pre-fetch all existing index pages so we can remove stale ones without
        # issuing one EXISTS query per directory.
        existing_indexes_qs = MavenIndexPage.objects.filter(pk__in=new_version.content).only(
            "path", "pk", "sha256", "pulp_type"
        )
        if not bulk_mode:
            existing_indexes_qs = existing_indexes_qs.filter(path__in=affected_paths)
        existing_indexes = {
            index_page.path: index_page for index_page in existing_indexes_qs.iterator()
        }

        if bulk_mode:
            # Bulk mode: load rc_dates for all content in the version upfront.
            # Acceptable here because repair already touches the full version.
            rc_dates = {
                rc.content_id: rc.pulp_created
                for rc in new_version._content_relationships().only("content_id", "pulp_created")
            }
            # Repair / full-repository path: fetch ALL ContentArtifacts in one query,
            # build all directory listings in Python, batch-save artifacts, then
            # batch-write DB rows.
            all_cas = list(
                ContentArtifact.objects.select_related("artifact")
                .filter(content__in=new_version.content)
                .exclude(content__pulp_type="maven.index-page")
            )

            # Resolve on-demand sizes (RemoteArtifact) in one query.
            ca_pks_without_artifact = [ca.pk for ca in all_cas if not ca.artifact]
            remote_sizes: dict = {}
            if ca_pks_without_artifact:
                for ra_ca_id, size in RemoteArtifact.objects.filter(
                    content_artifact__in=ca_pks_without_artifact, size__isnull=False
                ).values_list("content_artifact_id", "size"):
                    remote_sizes[ra_ca_id] = size

            # Build per-directory data in one pass (pure CPU, no I/O).
            dir_entries: dict = {dp: {} for dp in affected_paths}

            for ca in all_cas:
                parts = ca.relative_path.split("/")
                ca_size = ca.artifact.size if ca.artifact else remote_sizes.get(ca.pk)
                ca_date = rc_dates.get(ca.content_id, ca.pulp_created)

                for i in range(len(parts)):
                    dir_path = "" if i == 0 else "/".join(parts[:i]) + "/"
                    if dir_path not in dir_entries:
                        continue
                    name = (parts[i] + "/") if i + 1 < len(parts) else parts[i]
                    if not name:
                        continue
                    dir_entries[dir_path].setdefault(name, {"size": ca_size, "date": ca_date})
                    if ca_date > dir_entries[dir_path][name]["date"]:
                        dir_entries[dir_path][name]["date"] = ca_date

            # Render HTML for every directory (CPU-only).
            pages_to_save: list = []
            pages_to_remove: set = set()
            for dir_path, entries in dir_entries.items():
                if dir_path in existing_indexes:
                    pages_to_remove.add(existing_indexes[dir_path].pk)
                directory_list = set(entries.keys())
                if not directory_list:
                    continue
                dates = {name: e["date"] for name, e in entries.items()}
                sizes = {
                    name: e["size"]
                    for name, e in entries.items()
                    if e["size"] is not None and not name.endswith("/")
                }
                html_bytes = Handler.render_html(
                    directory_list, path=dir_path, dates=dates, sizes=sizes
                ).encode("utf-8")
                pages_to_save.append((dir_path, html_bytes))

            # Batch-save artifacts: one IN query per 1 000 sha256s to find existing
            # artifacts, then temp-file + upload only for genuinely new content.
            # Follows the same pattern as pulpcore's sync pipeline ArtifactSaver stage.
            dir_to_artifact = _save_artifacts_batch(pages_to_save, self.pulp_domain)

            # Batch DB writes: Content parents, MavenIndexPage children,
            # ContentArtifacts, and one add_content call for the entire set.
            dir_to_page_pk = _bulk_get_or_create_index_pages(
                dir_to_artifact,
                self.pulp_domain,
            )
            new_page_pks = list(dir_to_page_pk.values())
            cas_to_create = [
                ContentArtifact(
                    artifact=artifact,
                    content_id=dir_to_page_pk[dir_path],
                    relative_path=f"{dir_path}index.html",
                )
                for dir_path, artifact in dir_to_artifact.items()
            ]

            ContentArtifact.objects.bulk_create(cas_to_create, ignore_conflicts=True)
            if pages_to_remove:
                new_version.remove_content(MavenIndexPage.objects.filter(pk__in=pages_to_remove))
            if new_page_pks:
                new_version.add_content(MavenIndexPage.objects.filter(pk__in=new_page_pks))
            return

        else:
            # Incremental path (finalize_new_version): determine the existing pages that will be
            # modified and the new pages that will be created. For existing pages, parse the current
            # HTML, then rebuild the HTML with the modified paths. If the rebuilt page would be empty,
            # add it to the list of pages to remove. After new pages and modified pages are built,
            # batch-save the artifacts and create the MavenIndexPage records.

            # Prune ancestor directories whose set of immediate children does not change.
            # ``affected_paths`` contains every ancestor directory of every changed path, so a
            # single deep add marks the root and every shared prefix as affected. Re-parsing and
            # re-rendering those pages is O(directory fan-out) per directory and dominates
            # finalize time on large repositories (issue #575). But adding content below an
            # already-listed child directory does not alter the ancestor's listing — only a
            # descendant's timestamp — so the ancestor's (potentially huge) index page does not
            # need to be touched. A directory only needs regeneration when a direct file child is
            # added/replaced, a brand-new immediate child directory appears, or a removal occurs
            # (which may empty a child). "Brand-new child directory" is detected without any extra
            # query or HTML parse: a pre-existing directory has a carried-forward index page and is
            # therefore present in ``existing_indexes`` (every candidate child is itself an affected
            # ancestor path, so the affected-paths filter that builds ``existing_indexes`` covers it).
            def _directory_listing_changes(directory_path, changes):
                for change in changes:
                    if isinstance(change, RemovePath):
                        # A removal may delete a direct file or empty a child directory.
                        return True
                    name = file_or_directory_name(directory_path, change.relative_path)
                    if not name.endswith("/"):
                        # A direct file child is added or replaced in this directory.
                        return True
                    if f"{directory_path}{name}" not in existing_indexes:
                        # A brand-new immediate child directory appears in this listing.
                        return True
                return False

            affected_paths = {
                directory_path: changes
                for directory_path, changes in affected_paths.items()
                if _directory_listing_changes(directory_path, changes)
            }
            if not affected_paths:
                return

            modified_index_paths = affected_paths.keys() & existing_indexes.keys()

            # Fetch all backing artifacts directly through their domain-scoped digests.
            digest_to_paths = defaultdict(list)
            for index_path in modified_index_paths:
                page = existing_indexes[index_path]
                digest_to_paths[page.sha256].append(index_path)

            artifacts_by_digest = {}
            digests = list(digest_to_paths)
            for offset in range(0, len(digests), 1000):
                artifacts = (
                    Artifact.objects.filter(
                        sha256__in=digests[offset : offset + 1000],
                        pulp_domain=self.pulp_domain,
                    )
                    .only("pk", "sha256", "file", "pulp_domain")
                    .iterator()
                )
                artifacts_by_digest.update({artifact.sha256: artifact for artifact in artifacts})

            # Missing and unreadable pages cannot be updated incrementally. Skip them
            # (and their affected ancestors) here and rebuild those directories from
            # the version's content below, rather than failing repository creation or
            # dropping pages that the authoritative path index requires.
            missing = digest_to_paths.keys() - artifacts_by_digest.keys()
            for digest in missing:
                logger.warning(
                    "Skipping Maven index pages with missing Artifact sha256=%s paths=%s",
                    digest,
                    digest_to_paths[digest],
                )

            # Parse the existing index pages from their artifacts
            page_sources = [
                (digest, artifacts_by_digest[digest])
                for digest in digest_to_paths
                if digest in artifacts_by_digest
            ]
            parsed_pages_by_digest, parse_failures = _parse_index_pages(page_sources)
            for digest, exc in parse_failures.items():
                logger.warning(
                    "Skipping unreadable Maven index pages sha256=%s paths=%s: %s",
                    digest,
                    digest_to_paths[digest],
                    exc,
                )

            unavailable_paths = {
                directory_path
                for digest in missing | parse_failures.keys()
                for directory_path in digest_to_paths[digest]
            }
            skipped_paths = {
                ancestor
                for directory_path in unavailable_paths
                for ancestor in ancestor_directory_paths(directory_path)
                if ancestor in affected_paths
            }

            # Start with parsed state for existing pages and empty state for new pages.
            page_states = {
                directory_path: {}
                for directory_path in affected_paths
                if directory_path not in skipped_paths
            }
            for digest, parsed_entries in parsed_pages_by_digest.items():
                parsed_state = {
                    entry.name: {"date": entry.modified, "size": entry.size}
                    for entry in parsed_entries
                }
                for directory_path in digest_to_paths[digest]:
                    if directory_path not in page_states:
                        continue
                    page_states[directory_path] = {
                        name: values.copy() for name, values in parsed_state.items()
                    }

            # Remove direct files first. Directory removals are determined bottom-up,
            # after checking whether their child page actually became empty.
            for directory_path, changes in affected_paths.items():
                if directory_path not in page_states:
                    continue
                entries = page_states[directory_path]
                for changed_path in changes:
                    if not isinstance(changed_path, RemovePath):
                        continue
                    name = file_or_directory_name(directory_path, changed_path.relative_path)
                    if not name.endswith("/"):
                        entries.pop(name, None)

                # Apply additions after removals so replacing content at the same path
                # leaves the path present with the new size and timestamp.
                for changed_path in changes:
                    if not isinstance(changed_path, AddPath):
                        continue
                    name = file_or_directory_name(directory_path, changed_path.relative_path)
                    entry = entries.setdefault(name, {"date": None, "size": None})
                    entry["date"] = new_version.pulp_created
                    if not name.endswith("/"):
                        entry["size"] = changed_path.artifact_size

            # Remove empty child directories from their parents, deepest first.
            for directory_path in sorted(
                page_states,
                key=lambda value: value.count("/"),
                reverse=True,
            ):
                if not directory_path:
                    continue
                child_path = directory_path.rstrip("/")
                parent_prefix, _, child_name = child_path.rpartition("/")
                parent_path = f"{parent_prefix}/" if parent_prefix else ""
                if parent_path not in page_states:
                    continue
                child_entry_name = f"{child_name}/"
                child_entries = page_states[directory_path]
                if not child_entries:
                    page_states[parent_path].pop(child_entry_name, None)
                    continue

                child_dates = [
                    entry["date"] for entry in child_entries.values() if entry["date"] is not None
                ]
                child_date = (
                    max(child_dates, key=lambda value: value.replace(tzinfo=None))
                    if child_dates
                    else None
                )
                page_states[parent_path][child_entry_name] = {
                    "date": child_date,
                    "size": None,
                }

            # Skipped directories keep their current page until the full rebuild below
            # replaces it; removing it here would leave the directory uncovered.
            pages_to_remove = {
                existing_indexes[directory_path].pk
                for directory_path in affected_paths
                if directory_path in existing_indexes and directory_path not in skipped_paths
            }
            pages_to_save = []
            for directory_path, entries in page_states.items():
                if not entries:
                    continue
                directory_list = set(entries)
                dates = {name: entry["date"] for name, entry in entries.items()}
                sizes = {
                    name: entry["size"]
                    for name, entry in entries.items()
                    if entry["size"] is not None and not name.endswith("/")
                }
                html_bytes = Handler.render_html(
                    directory_list,
                    path=directory_path,
                    dates=dates,
                    sizes=sizes,
                ).encode("utf-8")
                pages_to_save.append((directory_path, html_bytes))

            # Pass 3: batch-save page artifacts (same path as repair_index_pages).
            dir_to_artifact = _save_artifacts_batch(pages_to_save, self.pulp_domain)

            # Pass 4: write DB records.
            dir_to_page_pk = _bulk_get_or_create_index_pages(
                dir_to_artifact,
                self.pulp_domain,
            )
            new_page_pks = list(dir_to_page_pk.values())
            cas_to_create = [
                ContentArtifact(
                    artifact=artifact,
                    content_id=dir_to_page_pk[dir_path],
                    relative_path=f"{dir_path}index.html",
                )
                for dir_path, artifact in dir_to_artifact.items()
            ]
            ContentArtifact.objects.bulk_create(cas_to_create, ignore_conflicts=True)
            if pages_to_remove:
                new_version.remove_content(MavenIndexPage.objects.filter(pk__in=pages_to_remove))
            if new_page_pks:
                new_version.add_content(MavenIndexPage.objects.filter(pk__in=new_page_pks))

            if skipped_paths:
                # Rebuild the skipped directories from the database (no page reads).
                # Rare and logged above; costs one scan of the version's content.
                logger.warning(
                    "Rebuilding %d Maven index pages from repository content: %s",
                    len(skipped_paths),
                    sorted(skipped_paths),
                )
                self._generate_index_pages(new_version, affected_paths=skipped_paths)

    def _generate_bloom_filter(self, new_version):
        """Generate the Bloom filter for the repository if configured."""
        from pulp_maven.app.tasks import _generate_bloom_filter

        _generate_bloom_filter(self, new_version)

    class Meta:
        default_related_name = "%(app_label)s_%(model_name)s"
        permissions = [  # noqa: RUF012
            ("modify_mavenrepository", "Can modify content in Maven repository"),
            ("manage_roles_mavenrepository", "Can manage roles on Maven repository"),
            ("repair_mavenrepository", "Can repair Maven repository metadata"),
        ]
