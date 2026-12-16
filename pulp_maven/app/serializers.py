import json
from gettext import gettext as _

import defusedxml.ElementTree as ET
from django.db import DatabaseError, IntegrityError, transaction
from rest_framework import serializers

from pulpcore.plugin import serializers as platform
from pulpcore.plugin.models import Artifact
from pulpcore.plugin.util import get_domain_pk

from . import models
from .versions import BUILD_SUFFIX_PATTERN, strip_build_suffix


class MavenRepositorySerializer(platform.RepositorySerializer):
    """
    Serializer for Maven Repositories.
    """

    versioned = serializers.BooleanField(
        help_text=_(
            "Whether the repository keeps repository versions. Unversioned repositories store "
            "their content directly and serve their current state dynamically. "
            "Can only be set on creation."
        ),
        default=True,
        required=False,
    )

    def validate(self, data):
        """Validate the MavenRepository data."""
        data = super().validate(data)
        if self.instance and "versioned" in data and data["versioned"] != self.instance.versioned:
            raise serializers.ValidationError(
                {"versioned": _("Can only be set on repository creation.")}
            )
        return data

    class Meta:
        fields = platform.RepositorySerializer.Meta.fields + ("versioned",)
        model = models.MavenRepository


class MavenRepositoryCopySerializer(platform.ValidateFieldsMixin, serializers.Serializer):
    """Serializer for the repository ``copy`` action."""

    base_version = platform.RepositoryVersionRelatedField(
        required=True,
        help_text=_(
            "A repository version whose content will be copied verbatim into a new version of "
            "this repository. Its maven-metadata.xml, HTML index pages and package units are "
            "reused instead of being regenerated."
        ),
    )


class MavenArtifactSerializer(platform.SingleArtifactContentUploadSerializer):
    """
    A Serializer for MavenArtifact.
    """

    group_id = serializers.CharField(
        help_text=_("Group Id of the artifact's package."), read_only=True
    )
    artifact_id = serializers.CharField(
        help_text=_("Artifact Id of the artifact's package."), read_only=True
    )
    version = serializers.CharField(
        help_text=_("Version of the artifact's package."), read_only=True
    )
    filename = serializers.CharField(help_text=_("Filename of the artifact."), read_only=True)

    def retrieve(self, validated_data):
        return models.MavenArtifact.objects.filter(
            group_id=validated_data["group_id"],
            artifact_id=validated_data["artifact_id"],
            version=validated_data["version"],
            filename=validated_data["filename"],
            pulp_domain=get_domain_pk(),
        ).first()

    def create(self, validated_data):
        group_id, artifact_id, version, filename = (
            models.MavenArtifact.group_artifact_version_filename(validated_data["relative_path"])
        )
        validated_data["group_id"] = group_id
        validated_data["artifact_id"] = artifact_id
        validated_data["version"] = version
        validated_data["filename"] = filename
        artifact = validated_data.get("artifact")
        content = super().create(validated_data)

        if filename.endswith(".pom") and artifact:
            pkg, created = models.MavenPackage.objects.get_or_create(
                group_id=group_id,
                artifact_id=artifact_id,
                version=version,
                _pulp_domain_id=get_domain_pk(),
            )
            if created or version.endswith("-SNAPSHOT"):
                pkg.update_from_pom(artifact)
                pkg.save()

        return content

    class Meta:
        fields = platform.SingleArtifactContentUploadSerializer.Meta.fields + (
            "group_id",
            "artifact_id",
            "version",
            "filename",
        )
        model = models.MavenArtifact


class MavenArtifactUploadSerializer(MavenArtifactSerializer):
    """
    Serializer for synchronous Maven Artifact uploads.
    """

    def __init__(self, *args, **kwargs):
        if (
            "data" in kwargs
            and "pulp_labels" in kwargs["data"]
            and isinstance(kwargs["data"]["pulp_labels"], str)
        ):
            try:
                kwargs["data"]._mutable = True
                kwargs["data"]["pulp_labels"] = json.loads(kwargs["data"]["pulp_labels"])
                kwargs["data"]._mutable = False
            except (json.JSONDecodeError, AttributeError):
                pass
        super().__init__(*args, **kwargs)

    def validate(self, data):
        data = super().validate(data)
        if "file" in data:
            file = data.pop("file")
            sha256 = file.hashers["sha256"].hexdigest()
            try:
                artifact = Artifact.objects.get(sha256=sha256, pulp_domain=get_domain_pk())
                artifact.touch()
            except (Artifact.DoesNotExist, DatabaseError):
                artifact = Artifact.init_and_validate(file)
                try:
                    # A savepoint keeps the outer atomic() transaction usable if a
                    # concurrent upload of the same content wins the race to insert.
                    with transaction.atomic():
                        artifact.save()
                except IntegrityError:
                    # Another request created the identical Artifact concurrently;
                    # fetch and reuse it instead of surfacing a 500.
                    artifact = Artifact.objects.get(sha256=sha256, pulp_domain=get_domain_pk())
                    artifact.touch()
            data["artifact"] = artifact
        return data

    class Meta(MavenArtifactSerializer.Meta):
        ref_name = "MavenArtifactUploadSerializer"


class MavenMetadataSerializer(platform.SingleArtifactContentUploadSerializer):
    """
    A Serializer for MavenMetadata.
    """

    group_id = serializers.CharField(
        help_text=_("Group Id of the metadata's package."), read_only=True
    )
    artifact_id = serializers.CharField(
        help_text=_("Artifact Id of the metadata's package."), read_only=True
    )
    version = serializers.CharField(
        help_text=_("Version of the metadata's package."), read_only=True, allow_null=True
    )
    filename = serializers.CharField(help_text=_("Filename of the metadata."), read_only=True)
    sha256 = serializers.CharField(help_text=_("SHA256 digest of the metadata."), read_only=True)

    def retrieve(self, validated_data):
        return models.MavenMetadata.objects.filter(
            sha256=validated_data["sha256"],
            pulp_domain=get_domain_pk(),
        ).first()

    def create(self, validated_data):
        from pulpcore.plugin.models import ContentArtifact

        artifact = validated_data["artifact"]
        relative_path = validated_data["relative_path"]
        _, _, _, filename = models.MavenMetadata.group_artifact_version_filename(relative_path)

        if filename == "maven-metadata.xml":
            try:
                with artifact.file.open("rb") as f:
                    tree = ET.parse(f)
                    root = tree.getroot()
                    group_id = root.findtext("groupId", "")
                    artifact_id = root.findtext("artifactId", "")
                    version = root.findtext("version")
            except ET.ParseError:
                raise serializers.ValidationError(
                    {"relative_path": "maven-metadata.xml could not be parsed as valid XML."}
                )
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
            elif parent_path.rsplit("/", 1)[-1] == "maven-metadata.xml":
                # The parent maven-metadata.xml isn't ingested yet — derive
                # coordinates from the path structure so a digit-containing
                # artifactId isn't mistaken for a version (GH #503).
                group_id, artifact_id, version = (
                    models.MavenMetadata.metadata_coordinates_from_path(relative_path)
                )
            else:
                group_id, artifact_id, version, _ = (
                    models.MavenMetadata.group_artifact_version_filename(relative_path)
                )

        validated_data["group_id"] = group_id
        validated_data["artifact_id"] = artifact_id
        validated_data["version"] = version
        validated_data["filename"] = filename
        validated_data["sha256"] = artifact.sha256
        return super().create(validated_data)

    class Meta:
        fields = platform.SingleArtifactContentUploadSerializer.Meta.fields + (
            "group_id",
            "artifact_id",
            "version",
            "filename",
            "sha256",
        )
        model = models.MavenMetadata


class MavenMetadataUploadSerializer(MavenMetadataSerializer):
    """
    Serializer for synchronous Maven Metadata uploads.
    """

    def __init__(self, *args, **kwargs):
        if (
            "data" in kwargs
            and "pulp_labels" in kwargs["data"]
            and isinstance(kwargs["data"]["pulp_labels"], str)
        ):
            try:
                kwargs["data"]._mutable = True
                kwargs["data"]["pulp_labels"] = json.loads(kwargs["data"]["pulp_labels"])
                kwargs["data"]._mutable = False
            except (json.JSONDecodeError, AttributeError):
                pass
        super().__init__(*args, **kwargs)

    def validate(self, data):
        data = super().validate(data)
        if "file" in data:
            file = data.pop("file")
            sha256 = file.hashers["sha256"].hexdigest()
            try:
                artifact = Artifact.objects.get(sha256=sha256, pulp_domain=get_domain_pk())
                artifact.touch()
            except (Artifact.DoesNotExist, DatabaseError):
                artifact = Artifact.init_and_validate(file)
                try:
                    # A savepoint keeps the outer atomic() transaction usable if a
                    # concurrent upload of the same content wins the race to insert.
                    with transaction.atomic():
                        artifact.save()
                except IntegrityError:
                    # Another request created the identical Artifact concurrently;
                    # fetch and reuse it instead of surfacing a 500.
                    artifact = Artifact.objects.get(sha256=sha256, pulp_domain=get_domain_pk())
                    artifact.touch()
            data["artifact"] = artifact
        return data

    class Meta(MavenMetadataSerializer.Meta):
        ref_name = "MavenMetadataUploadSerializer"


class MavenPackageSerializer(platform.NoArtifactContentSerializer):
    """
    A read-only Serializer for MavenPackage.
    """

    group_id = serializers.CharField(help_text=_("Group Id of the package."), read_only=True)
    artifact_id = serializers.CharField(help_text=_("Artifact Id of the package."), read_only=True)
    version = serializers.CharField(help_text=_("Version of the package."), read_only=True)
    base_version = serializers.SerializerMethodField(
        help_text=_(
            "The package version with a trailing rebuild suffix stripped "
            "(matching %s). Equal to version when no suffix is present."
        )
        % BUILD_SUFFIX_PATTERN,
    )
    name = serializers.CharField(
        help_text=_("Human-readable name from the POM."), read_only=True, allow_null=True
    )
    description = serializers.CharField(
        help_text=_("Description from the POM."), read_only=True, allow_null=True
    )
    packaging = serializers.CharField(
        help_text=_("Packaging type (jar, war, pom, etc)."), read_only=True, allow_null=True
    )
    url = serializers.CharField(
        help_text=_("Project URL from the POM."), read_only=True, allow_null=True
    )
    licenses = serializers.JSONField(
        help_text=_("License information from the POM."), read_only=True
    )
    dependencies = serializers.JSONField(
        help_text=_("Dependency list from the POM."), read_only=True
    )
    scm_url = serializers.CharField(
        help_text=_("Source control URL from the POM."), read_only=True, allow_null=True
    )

    def get_base_version(self, obj):
        return strip_build_suffix(obj.version)

    class Meta:
        fields = platform.NoArtifactContentSerializer.Meta.fields + (
            "group_id",
            "artifact_id",
            "version",
            "base_version",
            "name",
            "description",
            "packaging",
            "url",
            "licenses",
            "dependencies",
            "scm_url",
        )
        model = models.MavenPackage


class MavenPackageReleaseSerializer(serializers.Serializer):
    """One logical version on the repository package index."""

    version = serializers.CharField(
        help_text=_("Logical version key (rebuild suffix stripped)."),
    )
    release = serializers.CharField(
        help_text=_(
            "Rebuild/release qualifier within the version line "
            "(e.g. rhlw-00001 or rhlw-00001-n0001). "
            "Empty when the selected unit has no rebuild suffix."
        ),
        allow_blank=True,
    )
    created_at = serializers.DateTimeField(
        help_text=_(
            "When this logical version entered the repository: RepositoryContent.pulp_created "
            "of the newest rebuild, falling back to the content unit's pulp_created."
        ),
    )


class MavenRepositoryPackageSerializer(serializers.Serializer):
    """One distinct (group_id, artifact_id) in a repository version."""

    group_id = serializers.CharField(help_text=_("Maven groupId. Index rows are unique on GA."))
    artifact_id = serializers.CharField(
        help_text=_("Maven artifactId. Index rows are unique on GA."),
    )
    last_updated = serializers.DateTimeField(
        help_text=_(
            "When this package was last updated in the repository: the latest "
            "RepositoryContent.pulp_created among all MavenPackage units for this "
            "GA (any rebuild), falling back to the content unit's pulp_created."
        ),
        allow_null=True,
    )
    versions = serializers.ListField(
        child=serializers.CharField(),
        help_text=_(
            "Distinct logical version keys after rebuild-suffix strip, newest first. "
            "The set of values matches latest_releases[].version."
        ),
    )
    latest_releases = MavenPackageReleaseSerializer(
        many=True,
        help_text=_(
            "Newest rebuild per logical version (latest pulp_created), newest version first. "
            "set(versions) === set(latest_releases[].version)."
        ),
    )


class MavenPackageLicenseSerializer(serializers.Serializer):
    """One license entry on the flat package list."""

    name = serializers.CharField(
        allow_blank=True,
        help_text=_("License name from the POM. Empty when the POM omitted it."),
    )
    url = serializers.CharField(
        allow_blank=True,
        help_text=_("License URL from the POM. Empty when the POM omitted it."),
    )


class MavenRepositoryFlatPackageSerializer(serializers.Serializer):
    """One MavenPackage in a repository version. ``version`` is stored unchanged."""

    group_id = serializers.CharField(help_text=_("Maven groupId."))
    artifact_id = serializers.CharField(help_text=_("Maven artifactId."))
    version = serializers.CharField(
        help_text=_("Version stored on the MavenPackage, including any rebuild suffix."),
    )
    last_updated = serializers.DateTimeField(
        help_text=_(
            "When this GAV entered the repository version: RepositoryContent.pulp_created, "
            "falling back to the content unit's pulp_created."
        ),
    )
    description = serializers.CharField(
        allow_blank=True,
        help_text=_("Description from the POM. Empty when the POM has none."),
    )
    licenses = MavenPackageLicenseSerializer(
        many=True,
        help_text=_("Licenses from the POM. Empty when the POM has none."),
    )


class MavenRepositoryMetricsSerializer(serializers.Serializer):
    """Distinct package / version / build counts for a repository version."""

    package_count = serializers.IntegerField(
        help_text=_("Distinct (group_id, artifact_id) pairs among MavenPackage units."),
    )
    version_count = serializers.IntegerField(
        help_text=_(
            "Distinct (group_id, artifact_id, base_version) triples after rebuild-suffix strip."
        ),
    )
    build_count = serializers.IntegerField(
        help_text=_(
            "Distinct (group_id, artifact_id, full version) GAVs among MavenPackage units."
        ),
    )


class MavenIndexPageSerializer(platform.NoArtifactContentSerializer):
    """
    A read-only Serializer for MavenIndexPage.
    """

    path = serializers.CharField(help_text=_("Directory path this page indexes."), read_only=True)
    sha256 = serializers.CharField(
        help_text=_("SHA256 digest of the HTML content."), read_only=True
    )

    class Meta:
        fields = platform.NoArtifactContentSerializer.Meta.fields + ("path", "sha256")
        model = models.MavenIndexPage


class MavenRemoteSerializer(platform.RemoteSerializer):
    """
    A Serializer for MavenRemote.

    Add any new fields if defined on MavenRemote.
    Similar to the example above, in MavenArtifactSerializer.
    Additional validators can be added to the parent validators list

    For example::

    metadata_cache_ttl = serializers.IntegerField(
        min_value=0,
        max_value=2147483647,
        required=False,
        help_text=_("Seconds to cache upstream Maven metadata and checksums. 0 disables caching."),
    )

    class Meta:
        validators = platform.RemoteSerializer.Meta.validators + [myValidator1, myValidator2]
    """

    class Meta:
        fields = platform.RemoteSerializer.Meta.fields + ("metadata_cache_ttl",)
        model = models.MavenRemote


class MavenDistributionSerializer(platform.DistributionSerializer):
    """
    Serializer for Maven Distributions.
    """

    remote = platform.DetailRelatedField(
        required=False,
        help_text=_("Remote that can be used to fetch content when using pull-through caching."),
        queryset=models.MavenRemote.objects.all(),
        view_name="remotes-maven/maven-detail",
        allow_null=True,
    )

    class Meta:
        fields = platform.DistributionSerializer.Meta.fields + ("remote",)
        model = models.MavenDistribution
