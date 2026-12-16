from django.db import transaction
from django.db.models import Min, TextField
from django.db.models.functions import Cast
from django_filters import CharFilter
from django_filters.rest_framework import filters as drf_filters
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.serializers import (
    BooleanField,
    CharField,
    IntegerField,
    URLField,
    UUIDField,
    ValidationError,
)

from pulpcore.plugin.actions import ModifyRepositoryActionMixin
from pulpcore.plugin.models import RepositoryVersion
from pulpcore.plugin.serializers import AsyncOperationResponseSerializer
from pulpcore.plugin.tasking import dispatch
from pulpcore.plugin.viewsets import (
    ContentFilter,
    DistributionViewSet,
    OperationPostponedResponse,
    ReadOnlyContentViewSet,
    RemoteViewSet,
    RepositoryVersionViewSet,
    RepositoryViewSet,
    RolesMixin,
    SingleArtifactContentUploadViewSet,
)

from pulp_maven.app.catalog import (
    apply_package_prefix_filters,
    apply_package_search_filter,
    assemble_flat_packages,
    assemble_package_index,
    base_version_annotation,
    collapse_maven_builds,
    distinct_ga_qs,
    maven_packages_in_version,
    order_flat_packages,
    repository_metrics,
)
from pulp_maven.app.models import (
    MavenArtifact,
    MavenDistribution,
    MavenIndexPage,
    MavenMetadata,
    MavenPackage,
    MavenRemote,
    MavenRepository,
)
from pulp_maven.app.pagination import (
    MavenFlatPackageCursorPagination,
    MavenPackageCursorPagination,
    MavenRepositoryVersionCursorPagination,
)
from pulp_maven.app.serializers import (
    MavenArtifactSerializer,
    MavenArtifactUploadSerializer,
    MavenDistributionSerializer,
    MavenIndexPageSerializer,
    MavenMetadataSerializer,
    MavenMetadataUploadSerializer,
    MavenPackageSerializer,
    MavenRemoteSerializer,
    MavenRepositoryCopySerializer,
    MavenRepositoryFlatPackageSerializer,
    MavenRepositoryMetricsSerializer,
    MavenRepositoryPackageSerializer,
    MavenRepositorySerializer,
)
from pulp_maven.app.tasks import (
    repair_index_pages,
    repair_metadata,
    repair_packages,
)
from pulp_maven.app.versions import (
    BUILD_SUFFIX_PATTERN,
    normalize_package_index_ordering,
    strip_build_suffix,
)


class MavenArtifactFilter(ContentFilter):
    """
    FilterSet for MavenArtifact.
    """

    class Meta:
        model = MavenArtifact
        fields = ["group_id", "artifact_id", "version", "filename"]  # noqa: RUF012


class MavenArtifactViewSet(SingleArtifactContentUploadViewSet):
    """
    A ViewSet for MavenArtifact.
    """

    endpoint_name = "artifact"
    queryset = MavenArtifact.objects.all()
    serializer_class = MavenArtifactSerializer
    filterset_class = MavenArtifactFilter

    DEFAULT_ACCESS_POLICY = {  # noqa: RUF012
        "statements": [
            {
                "action": ["list", "retrieve"],
                "principal": "authenticated",
                "effect": "allow",
            },
            {
                "action": ["create"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_required_repo_perms_on_upload:maven.modify_mavenrepository",
                    "has_required_repo_perms_on_upload:maven.view_mavenrepository",
                    "has_upload_param_model_or_domain_or_obj_perms:core.change_upload",
                ],
            },
            {
                "action": ["upload"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_perms:maven.add_mavenartifact",
                ],
            },
            {
                "action": ["set_label", "unset_label"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_perms:core.manage_content_labels",
                ],
            },
        ],
        "queryset_scoping": {"function": "scope_queryset"},
    }

    @extend_schema(
        description="Synchronously upload a Maven artifact.",
        request=MavenArtifactUploadSerializer,
        responses={201: MavenArtifactSerializer},
        summary="Upload a Maven artifact synchronously.",
    )
    @action(detail=False, methods=["post"], serializer_class=MavenArtifactUploadSerializer)
    def upload(self, request, **kwargs):
        """Create a Maven artifact synchronously."""
        serializer = self.get_serializer(data=request.data)
        with transaction.atomic():
            serializer.is_valid(raise_exception=True)
            serializer.save()

        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)


class MavenMetadataFilter(ContentFilter):
    """
    FilterSet for MavenMetadata.
    """

    class Meta:
        model = MavenMetadata
        fields = ["group_id", "artifact_id", "version", "filename"]  # noqa: RUF012


class MavenMetadataViewSet(SingleArtifactContentUploadViewSet):
    """
    A ViewSet for MavenMetadata.
    """

    endpoint_name = "metadata"
    queryset = MavenMetadata.objects.all()
    serializer_class = MavenMetadataSerializer
    filterset_class = MavenMetadataFilter

    DEFAULT_ACCESS_POLICY = {  # noqa: RUF012
        "statements": [
            {
                "action": ["list", "retrieve"],
                "principal": "authenticated",
                "effect": "allow",
            },
            {
                "action": ["create"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_required_repo_perms_on_upload:maven.modify_mavenrepository",
                    "has_required_repo_perms_on_upload:maven.view_mavenrepository",
                    "has_upload_param_model_or_domain_or_obj_perms:core.change_upload",
                ],
            },
            {
                "action": ["upload"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_perms:maven.add_mavenmetadata",
                ],
            },
            {
                "action": ["set_label", "unset_label"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_perms:core.manage_content_labels",
                ],
            },
        ],
        "queryset_scoping": {"function": "scope_queryset"},
    }

    @extend_schema(
        description="Synchronously upload a Maven metadata file.",
        request=MavenMetadataUploadSerializer,
        responses={201: MavenMetadataSerializer},
        summary="Upload a Maven metadata file synchronously.",
    )
    @action(detail=False, methods=["post"], serializer_class=MavenMetadataUploadSerializer)
    def upload(self, request, **kwargs):
        """Create a Maven metadata content unit synchronously."""
        serializer = self.get_serializer(data=request.data)
        with transaction.atomic():
            serializer.is_valid(raise_exception=True)
            serializer.save()

        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)


class MavenPackageFilter(ContentFilter):
    """
    FilterSet for MavenPackage.
    """

    collapse_builds = drf_filters.BooleanFilter(
        method="filter_collapse_builds",
        help_text=(
            "When true, collapse rebuilds of the same logical version: strip a trailing "
            f"suffix matching {BUILD_SUFFIX_PATTERN} from version, then keep one MavenPackage "
            "per (group_id, artifact_id, base_version) with the latest pulp_created. "
            "Default false."
        ),
    )
    base_version = CharFilter(
        method="filter_base_version",
        help_text=(
            "Match units whose version strips to this logical version "
            f"(same suffix as collapse_builds: {BUILD_SUFFIX_PATTERN}). "
            "5.3.17 matches 5.3.17, 5.3.17.rhlw-00001, and 5.3.17.rhlw-00001-n0001, "
            "but not 5.3.170."
        ),
    )

    def filter_collapse_builds(self, qs, name, value):
        """Documented on the FilterSet; applied in the viewset after ordering.

        DISTINCT ON requires ORDER BY to start with the distinct columns. The
        viewset applies collapse after other filter backends so that ordering
        cannot break it.
        """
        return qs

    def filter_base_version(self, qs, name, value):
        if not value:
            return qs
        value = strip_build_suffix(value)
        return qs.annotate(_filter_base_version=base_version_annotation()).filter(
            _filter_base_version=value
        )

    class Meta:
        model = MavenPackage
        fields = {  # noqa: RUF012
            "group_id": ["exact"],
            "artifact_id": ["exact"],
            "version": ["exact", "startswith"],
            "name": ["exact"],
            "packaging": ["exact"],
        }


class MavenPackageViewSet(ReadOnlyContentViewSet):
    """
    A read-only ViewSet for MavenPackage.

    MavenPackage represents a logical Maven package at the GAV (groupId,
    artifactId, version) level. Packages are automatically created when
    artifacts are added to a repository.
    """

    endpoint_name = "package"
    queryset = MavenPackage.objects.all()
    serializer_class = MavenPackageSerializer
    filterset_class = MavenPackageFilter

    def filter_queryset(self, queryset):
        """Apply `collapse_builds` after other backends so DISTINCT ON stays valid."""
        queryset = super().filter_queryset(queryset)
        if getattr(self, "action", "") != "list":
            return queryset
        raw = self.request.query_params.get("collapse_builds")
        if raw is None or raw == "":
            return queryset
        if str(raw).lower() in ("true", "t", "yes", "y", "1"):
            return collapse_maven_builds(queryset)
        return queryset

    DEFAULT_ACCESS_POLICY = {  # noqa: RUF012
        "statements": [
            {
                "action": ["list", "retrieve"],
                "principal": "authenticated",
                "effect": "allow",
            },
        ],
        "queryset_scoping": {"function": "scope_queryset"},
    }


class MavenIndexPageViewSet(ReadOnlyContentViewSet):
    """
    A read-only ViewSet for MavenIndexPage.
    """

    endpoint_name = "maven/index-page"
    queryset = MavenIndexPage.objects.all()
    serializer_class = MavenIndexPageSerializer

    DEFAULT_ACCESS_POLICY = {
        "statements": [
            {
                "action": ["list", "retrieve"],
                "principal": "authenticated",
                "effect": "allow",
            },
        ],
        "queryset_scoping": {"function": "scope_queryset"},
    }


class MavenRemoteViewSet(RemoteViewSet, RolesMixin):
    """
    A ViewSet for MavenRemote.
    """

    endpoint_name = "maven"
    queryset = MavenRemote.objects.all()
    serializer_class = MavenRemoteSerializer

    queryset_filtering_required_permission = "maven.view_mavenremote"

    DEFAULT_ACCESS_POLICY = {  # noqa: RUF012
        "statements": [
            {
                "action": ["list", "my_permissions"],
                "principal": "authenticated",
                "effect": "allow",
            },
            {
                "action": ["create"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": "has_model_or_domain_perms:maven.add_mavenremote",
            },
            {
                "action": ["retrieve"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": "has_model_or_domain_or_obj_perms:maven.view_mavenremote",
            },
            {
                "action": ["update", "partial_update"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.change_mavenremote",
                    "has_model_or_domain_or_obj_perms:maven.view_mavenremote",
                ],
            },
            {
                "action": ["set_label", "unset_label"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.change_mavenremote",
                    "has_model_or_domain_or_obj_perms:maven.view_mavenremote",
                ],
            },
            {
                "action": ["destroy"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.delete_mavenremote",
                    "has_model_or_domain_or_obj_perms:maven.view_mavenremote",
                ],
            },
            {
                "action": ["list_roles", "add_role", "remove_role"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": ["has_model_or_domain_or_obj_perms:maven.manage_roles_mavenremote"],
            },
        ],
        "creation_hooks": [
            {
                "function": "add_roles_for_object_creator",
                "parameters": {"roles": "maven.mavenremote_owner"},
            },
        ],
        "queryset_scoping": {"function": "scope_queryset"},
    }
    LOCKED_ROLES = {  # noqa: RUF012
        "maven.mavenremote_creator": ["maven.add_mavenremote"],
        "maven.mavenremote_owner": [
            "maven.view_mavenremote",
            "maven.change_mavenremote",
            "maven.delete_mavenremote",
            "maven.manage_roles_mavenremote",
        ],
        "maven.mavenremote_viewer": ["maven.view_mavenremote"],
    }


class MavenRepositoryViewSet(RepositoryViewSet, ModifyRepositoryActionMixin, RolesMixin):
    """
    A ViewSet for MavenRepository.
    """

    endpoint_name = "maven"
    queryset = MavenRepository.objects.all()
    serializer_class = MavenRepositorySerializer

    queryset_filtering_required_permission = "maven.view_mavenrepository"

    ALLOW_NON_BLOCKING_UPDATE = False

    DEFAULT_ACCESS_POLICY = {  # noqa: RUF012
        "statements": [
            {
                "action": ["list", "my_permissions"],
                "principal": "authenticated",
                "effect": "allow",
            },
            {
                "action": ["create"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_perms:maven.add_mavenrepository",
                    "has_remote_param_model_or_domain_or_obj_perms:maven.view_mavenremote",
                ],
            },
            {
                "action": ["retrieve", "packages", "packages_flat", "metrics", "path_index_status"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": "has_model_or_domain_or_obj_perms:maven.view_mavenrepository",
            },
            {
                "action": ["update", "partial_update"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.change_mavenrepository",
                    "has_model_or_domain_or_obj_perms:maven.view_mavenrepository",
                    "has_remote_param_model_or_domain_or_obj_perms:maven.view_mavenremote",
                ],
            },
            {
                "action": ["set_label", "unset_label"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.change_mavenrepository",
                    "has_model_or_domain_or_obj_perms:maven.view_mavenrepository",
                ],
            },
            {
                "action": ["destroy"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.delete_mavenrepository",
                    "has_model_or_domain_or_obj_perms:maven.view_mavenrepository",
                ],
            },
            {
                "action": [
                    "repair_metadata",
                    "repair_index_pages",
                    "repair_packages",
                    "build_path_index",
                    "compact_path_index",
                ],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.repair_mavenrepository",
                    "has_model_or_domain_or_obj_perms:maven.view_mavenrepository",
                ],
            },
            {
                "action": ["modify", "convert_to_unversioned", "convert_to_versioned", "copy"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.modify_mavenrepository",
                    "has_model_or_domain_or_obj_perms:maven.view_mavenrepository",
                ],
            },
            {
                "action": ["list_roles", "add_role", "remove_role"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.manage_roles_mavenrepository"
                ],
            },
        ],
        "creation_hooks": [
            {
                "function": "add_roles_for_object_creator",
                "parameters": {"roles": "maven.mavenrepository_owner"},
            },
        ],
        "queryset_scoping": {"function": "scope_queryset"},
    }
    LOCKED_ROLES = {  # noqa: RUF012
        "maven.mavenrepository_creator": ["maven.add_mavenrepository"],
        "maven.mavenrepository_owner": [
            "maven.view_mavenrepository",
            "maven.change_mavenrepository",
            "maven.delete_mavenrepository",
            "maven.modify_mavenrepository",
            "maven.repair_mavenrepository",
            "maven.manage_roles_mavenrepository",
        ],
        "maven.mavenrepository_viewer": ["maven.view_mavenrepository"],
    }

    def filter_queryset(self, queryset):
        """Do not apply the repository FilterSet to package-index query params."""
        if getattr(self, "action", None) in ("packages", "packages_flat", "metrics"):
            return queryset
        return super().filter_queryset(queryset)

    @property
    def filter_backends(self):
        """Repository filters apply to the repository, not the flat package list.

        ``packages_flat`` is a detail GET that returns a list. Spectacular treats
        that as a list operation and would otherwise document repository filters.
        """
        if getattr(self, "action", None) == "packages_flat":
            return []
        return super().filter_backends

    def _repository_version_from_href(self, href):
        """Resolve a repository-version href or PRN without loading ``content_ids``.

        ``NamedModelViewSet.get_resource`` selects every column, including the
        version's content-id array.
        """
        from urllib.parse import urlparse

        from django.core.exceptions import FieldError
        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.urls import Resolver404, resolve

        from pulpcore.plugin.util import resolve_prn

        if href.startswith("prn:"):
            model, pk = resolve_prn(href)
            if model is not RepositoryVersion:
                raise ValidationError({"repository_version": "Must be a repository version."})
            lookup = {"pk": pk}
        else:
            try:
                found_kwargs = resolve(urlparse(href).path).kwargs
            except Resolver404:
                raise ValidationError({"repository_version": f"URI not valid: {href}"}) from None
            # Keep only the kwargs that identify the version. Others, such as the API root
            # and API version (``version``, renamed ``pulp_api_version`` in pulpcore 3.126.1),
            # are not RepositoryVersion fields.
            lookup = {}
            for key, value in found_kwargs.items():
                if key.endswith("_pk"):
                    lookup[f"{key[:-3]}__pk"] = value
                elif key in ("pk", "number"):
                    lookup[key] = value
                elif key == "pulp_domain":
                    # The domain lives on the repository. RepositoryVersion has no
                    # pulp_domain field, so a domain-prefixed href must not filter on it.
                    if hasattr(RepositoryVersion, "pulp_domain"):
                        lookup["pulp_domain__name"] = value

        try:
            return RepositoryVersion.objects.defer("content_ids").get(**lookup)
        except RepositoryVersion.DoesNotExist:
            raise ValidationError({"repository_version": f"URI {href} not found."}) from None
        except (RepositoryVersion.MultipleObjectsReturned, DjangoValidationError, FieldError):
            raise ValidationError(
                {"repository_version": f"URI {href} is not a valid repository version."}
            ) from None

    def _requested_repository_version(self, repository):
        """Resolve optional `repository_version` href/PRN, else latest complete version."""
        href = self.request.query_params.get("repository_version")
        if not href:
            if not repository.versioned:
                # An unversioned repository's current content is its live membership, not any
                # RepositoryVersion. A converted repository keeps its old versions as inert history,
                # so resolving to the latest of those would freeze the catalog at conversion time.
                return repository.latest_version()
            try:
                # content_ids is a UUID per content unit. The catalog never reads it.
                return repository.versions.complete().defer("content_ids").latest()
            except RepositoryVersion.DoesNotExist:
                return None
        repo_version = self._repository_version_from_href(href)
        if repo_version.repository_id != repository.pk:
            raise ValidationError({"repository_version": "Must be a version of this repository."})
        return repo_version

    def _paginate_package_index(self, names_qs, content_qs):
        """Paginate distinct packages.

        The count is ``COUNT(DISTINCT group_id, artifact_id)`` on the filtered
        packages. Counting the page queryset would rerun a ``last_updated``
        aggregate when that field is the sort key.
        """
        if self.request.query_params.get("pagination") == "cursor":
            if "ordering" in self.request.query_params:
                raise ValidationError(
                    {"ordering": "ordering cannot be used with cursor pagination"}
                )
            # Cursor ordering is fixed for this experiment. Future work could support
            # allowlisted orderings by making each ordering part of cursor state.
            names_qs = names_qs.annotate(
                _cursor_pk=Min(Cast("pk", output_field=TextField()))
            ).order_by("_cursor_pk")
            paginator = MavenPackageCursorPagination()
            self._cursor_package_paginator = paginator
        else:
            paginator = self.paginator
        if paginator is None:
            return None
        count_qs = content_qs.order_by().values("group_id", "artifact_id").distinct()
        if self.request.query_params.get("pagination") == "cursor":
            return paginator.paginate_queryset(names_qs, self.request, view=self)

        original_get_count = paginator.get_count

        def get_count(_queryset):
            return count_qs.count()

        paginator.get_count = get_count
        try:
            return paginator.paginate_queryset(names_qs, self.request, view=self)
        finally:
            paginator.get_count = original_get_count

    @extend_schema(
        summary="List packages",
        description=(
            "Return one row per distinct (group_id, artifact_id) in a repository version "
            "(latest complete version if repository_version is omitted). "
            "Pagination count is the number of distinct packages, not GAVs. "
            "Each row includes last_updated (newest membership among any rebuild), "
            "versions (logical version keys after rebuild-suffix strip, newest first), "
            "and latest_releases (newest rebuild per logical version, same order). "
            "set(versions) === set(latest_releases[].version)."
        ),
        parameters=[
            OpenApiParameter(
                name="repository_version",
                type=OpenApiTypes.URI,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "HREF or PRN of a version of this repository. "
                    "Defaults to the latest complete version."
                ),
            ),
            OpenApiParameter(
                name="group_id__istartswith",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Case-insensitive prefix on group_id.",
            ),
            OpenApiParameter(
                name="artifact_id__istartswith",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Case-insensitive prefix on artifact_id.",
            ),
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Case-insensitive package search. Without ':', group_id or artifact_id "
                    "contains the term (OR). With ':', group_id contains the left part AND "
                    "artifact_id contains the right part. A third ':' segment (version) is "
                    "ignored. Empty or ':' is a no-op. Combines with prefix filters using AND."
                ),
            ),
            OpenApiParameter(
                name="pagination",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=["cursor"],
                description="Set to cursor for count-free cursor pagination.",
            ),
            OpenApiParameter(
                name="ordering",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                many=True,
                description=(
                    "Order catalog rows. Allowed: group_id, artifact_id, last_updated. "
                    "Prefix with '-' for descending. Default is group_id, artifact_id. "
                    "Ordering by group_id without artifact_id also sorts by artifact_id."
                ),
            ),
            OpenApiParameter(
                name="limit",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="Number of results to return per page.",
            ),
            OpenApiParameter(
                name="offset",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                required=False,
                description="The initial index from which to return the results.",
            ),
        ],
        responses={
            200: inline_serializer(
                name="PaginatedMavenRepositoryPackageList",
                fields={
                    "count": IntegerField(),
                    "next": URLField(allow_null=True),
                    "previous": URLField(allow_null=True),
                    "results": MavenRepositoryPackageSerializer(many=True),
                },
            )
        },
    )
    @action(
        detail=True,
        methods=["get"],
        serializer_class=MavenRepositoryPackageSerializer,
    )
    def packages(self, request, pk, **kwargs):
        """List distinct packages in a repository version."""
        repository = self.get_object()
        repo_version = self._requested_repository_version(repository)
        content_qs = maven_packages_in_version(repo_version)
        content_qs = apply_package_prefix_filters(
            content_qs,
            group_id_prefix=request.query_params.get("group_id__istartswith"),
            artifact_id_prefix=request.query_params.get("artifact_id__istartswith"),
        )
        content_qs = apply_package_search_filter(content_qs, request.query_params.get("search"))
        try:
            ordering = normalize_package_index_ordering(request.query_params.getlist("ordering"))
        except ValueError as exc:
            raise ValidationError({"ordering": str(exc)}) from exc
        names_qs = distinct_ga_qs(content_qs, repo_version, ordering=ordering)
        page = self._paginate_package_index(names_qs, content_qs)
        rows = assemble_package_index(
            content_qs,
            page if page is not None else list(names_qs),
            repo_version,
        )
        serializer = self.get_serializer(rows, many=True)
        if page is not None:
            if getattr(self, "_cursor_package_paginator", None) is not None:
                return self._cursor_package_paginator.get_paginated_response(serializer.data)
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(
        summary="List packages (flat)",
        description=(
            "Return one MavenPackage row per stored GAV in a repository version "
            "(latest complete version if repository_version is omitted). "
            "version is the stored string, so rebuilds are separate rows. "
            "Pagination count is the number of GAVs. "
            "description is an empty string when the POM has none. "
            "licenses is an empty list when the POM has none. "
            "Ordered by group_id, artifact_id, version in byte order."
        ),
        parameters=[
            OpenApiParameter(
                name="repository_version",
                type=OpenApiTypes.URI,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "HREF or PRN of a version of this repository. "
                    "Defaults to the latest complete version."
                ),
            ),
            OpenApiParameter(
                name="pagination",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=["cursor"],
                description=(
                    "Set to cursor to opt into count-free cursor pagination. "
                    "Without this parameter, limit/offset pagination remains unchanged."
                ),
            ),
        ],
        responses={200: MavenRepositoryFlatPackageSerializer(many=True)},
    )
    @action(
        detail=True,
        methods=["get"],
        url_path="packages/flat",
        serializer_class=MavenRepositoryFlatPackageSerializer,
    )
    def packages_flat(self, request, pk, **kwargs):
        """List MavenPackage rows in a repository version."""
        repository = self.get_object()
        repo_version = self._requested_repository_version(repository)
        content_qs = order_flat_packages(maven_packages_in_version(repo_version))
        cursor_paginator = None
        if request.query_params.get("pagination") == "cursor":
            if "ordering" in request.query_params:
                raise ValidationError(
                    {"ordering": "ordering cannot be used with cursor pagination"}
                )
            # Cursor ordering is fixed for this experiment. Future work could support
            # allowlisted orderings by making each ordering part of cursor state.
            cursor_paginator = MavenFlatPackageCursorPagination()
            page = cursor_paginator.paginate_queryset(content_qs, request, view=self)
        else:
            page = self.paginate_queryset(content_qs)
        rows = assemble_flat_packages(
            page if page is not None else list(content_qs),
            repo_version,
        )
        serializer = self.get_serializer(rows, many=True)
        if cursor_paginator is not None:
            return cursor_paginator.get_paginated_response(serializer.data)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(
        summary="Repository metrics",
        description=(
            "Distinct counts for MavenPackage content in a repository version "
            "(latest complete version if repository_version is omitted). "
            "package_count is distinct (group_id, artifact_id). version_count is distinct "
            "(group_id, artifact_id, base_version) after rebuild-suffix strip. "
            "build_count is distinct (group_id, artifact_id, full version). "
            "Counts use MavenPackage (POM-backed GAV), not MavenArtifact files."
        ),
        parameters=[
            OpenApiParameter(
                name="repository_version",
                type=OpenApiTypes.URI,
                location=OpenApiParameter.QUERY,
                required=False,
                description=(
                    "HREF or PRN of a version of this repository. "
                    "Defaults to the latest complete version."
                ),
            ),
        ],
        responses={200: MavenRepositoryMetricsSerializer},
    )
    @action(
        detail=True,
        methods=["get"],
        serializer_class=MavenRepositoryMetricsSerializer,
    )
    def metrics(self, request, pk, **kwargs):
        """Return package / version / build counts for a repository version."""
        repository = self.get_object()
        repo_version = self._requested_repository_version(repository)
        counts = repository_metrics(maven_packages_in_version(repo_version))
        serializer = self.get_serializer(counts)
        return Response(serializer.data)

    @extend_schema(
        description=(
            "Trigger an asynchronous task to regenerate all maven-metadata.xml files "
            "and their checksums for every artifact in the repository."
        ),
        summary="Repair metadata",
        request=None,
        responses={202: AsyncOperationResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def repair_metadata(self, request, pk, **kwargs):
        """
        Regenerate maven-metadata.xml for all (group_id, artifact_id) pairs.
        """
        repository = self.get_object()
        result = dispatch(
            repair_metadata,
            exclusive_resources=[repository],
            kwargs={"repository_pk": str(repository.pk)},
        )
        return OperationPostponedResponse(result, request)

    @extend_schema(
        description=(
            "Trigger an asynchronous task to generate (or regenerate) HTML directory "
            "index pages for every directory in the latest repository version. "
            "This is a one-time catch-up for repositories created before the "
            "pre-generation feature was deployed. After the task completes every "
            "directory URL will be served by a pre-generated page rather than the "
            "on-demand fallback."
        ),
        summary="Repair index pages",
        request=None,
        responses={202: AsyncOperationResponseSerializer},
    )
    @action(detail=True, methods=["post"], url_path="repair_index_pages")
    def repair_index_pages(self, request, pk, **kwargs):
        """
        Generate HTML directory index pages for all directories in the repository.
        """
        repository = self.get_object()
        if not repository.versioned:
            raise ValidationError(
                "Index pages are rendered dynamically for unversioned repositories; "
                "there is nothing to repair."
            )
        result = dispatch(
            repair_index_pages,
            exclusive_resources=[repository],
            kwargs={"repository_pk": str(repository.pk)},
        )
        return OperationPostponedResponse(result, request)

    @extend_schema(
        description=(
            "Trigger an asynchronous task that reconciles MavenPackage membership for the "
            "latest repository version: associate missing packages and remove packages whose "
            "GAV no longer has a POM."
        ),
        summary="Repair packages",
        request=None,
        responses={202: AsyncOperationResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def repair_packages(self, request, pk, **kwargs):
        """Dispatch a task to reconcile MavenPackage membership for the latest version."""
        repository = self.get_object()
        result = dispatch(
            repair_packages,
            exclusive_resources=[repository],
            kwargs={"repository_pk": str(repository.pk)},
        )
        return OperationPostponedResponse(result, request)

    @extend_schema(
        responses={
            200: inline_serializer(
                name="MavenPathIndexStatus",
                fields={
                    "enabled": BooleanField(),
                    "ready": BooleanField(),
                    "latest_version": UUIDField(allow_null=True),
                    "manifest_digest": CharField(allow_null=True),
                    "error": CharField(),
                },
            )
        }
    )
    @action(detail=True, methods=["get"])
    def path_index_status(self, request, pk, **kwargs):
        """Inspect durable publication state without scanning repository content."""
        from pulp_maven.app.path_index.config import enabled
        from pulp_maven.app.path_index.format import InvalidIndex
        from pulp_maven.app.path_index.state import descriptor

        repository = self.get_object()
        if not repository.versioned:
            # Unversioned repositories serve directory listings dynamically and keep no path index;
            # any pre-conversion version left as history is not the current state.
            return Response(
                {
                    "enabled": False,
                    "ready": False,
                    "latest_version": None,
                    "manifest_digest": None,
                    "error": "",
                }
            )
        latest = (
            RepositoryVersion.objects.filter(repository=repository, complete=True)
            .only("pk", "info")
            .order_by("-number")
            .first()
        )
        value, error = None, ""
        if latest:
            try:
                value = descriptor(latest, repository)
            except InvalidIndex as exc:
                error = str(exc)
        return Response(
            {
                "enabled": enabled(repository),
                "ready": value is not None,
                "latest_version": latest.pk if latest else None,
                "manifest_digest": value["digest"] if value else None,
                "error": error,
            }
        )

    @extend_schema(
        request=None,
        responses={202: AsyncOperationResponseSerializer},
        parameters=[
            OpenApiParameter(
                name="repository_version",
                type=OpenApiTypes.URI,
                location=OpenApiParameter.QUERY,
                description="Optional pinned version HREF or PRN; otherwise resolve latest in task.",
            )
        ],
    )
    @action(detail=True, methods=["post"])
    def build_path_index(self, request, pk, **kwargs):
        """Build a consistent initial index while repository mutations queue."""
        from pulp_maven.app.tasks.path_index import build_path_index

        repository = self.get_object()
        if not repository.versioned:
            raise ValidationError(
                "Unversioned repositories serve directory listings dynamically and have no path "
                "index to build."
            )
        version = (
            self._requested_repository_version(repository)
            if request.query_params.get("repository_version")
            else None
        )
        result = dispatch(
            build_path_index,
            exclusive_resources=[repository],
            kwargs={
                "repository_pk": str(repository.pk),
                "version_pk": str(version.pk) if version else None,
            },
        )
        return OperationPostponedResponse(result, request)

    @extend_schema(request=None, responses={202: AsyncOperationResponseSerializer})
    @action(detail=True, methods=["post"])
    def compact_path_index(self, request, pk, **kwargs):
        """Rebase the latest completed index while repository mutations queue."""
        from pulp_maven.app.tasks.path_index import compact_path_index

        repository = self.get_object()
        if not repository.versioned:
            raise ValidationError(
                "Unversioned repositories serve directory listings dynamically and have no path "
                "index to compact."
            )
        result = dispatch(
            compact_path_index,
            exclusive_resources=[repository],
            kwargs={"repository_pk": str(repository.pk)},
        )
        return OperationPostponedResponse(result, request)

    @extend_schema(
        summary="Convert to unversioned",
        description=(
            "Convert this versioned repository into an unversioned repository. Dispatches a task "
            "that takes an exclusive lock on the repository, flips it to unversioned, and seeds "
            "its current state (maven artifacts, packages and metadata, but not HTML index pages) "
            "from the latest version. Existing repository versions are left in place as history. "
            "The repository must not be served or deployed to while the conversion runs: the "
            "exclusive task lock does not block Maven deploys, which take no repository lock, so a "
            "deploy overlapping the conversion can succeed and still lose its content. Remove the "
            "repository from its distributions first and add it back once the task finishes."
        ),
        request=None,
        responses={202: AsyncOperationResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def convert_to_unversioned(self, request, pk, **kwargs):
        """Convert a versioned repository into an unversioned one via a repository-locked task."""
        from pulp_maven.app.tasks import convert_to_unversioned

        repository = self.get_object()
        if not repository.versioned:
            raise ValidationError("Repository is already unversioned.")
        result = dispatch(
            convert_to_unversioned,
            exclusive_resources=[repository],
            kwargs={"repository_pk": str(repository.pk)},
        )
        return OperationPostponedResponse(result, request)

    @extend_schema(
        summary="Convert to versioned",
        description=(
            "Convert this unversioned repository back into a versioned repository. Dispatches a "
            "task that takes an exclusive lock on the repository, flips it to versioned, and "
            "reconstitutes its current live content as a new repository version. Existing (pre-"
            "conversion) versions remain as history. The repository must not be served or deployed "
            "to while the conversion runs: the exclusive task lock does not block Maven deploys, "
            "which take no repository lock, so a deploy overlapping the conversion can succeed and "
            "still lose its content. Remove the repository from its distributions first and add it "
            "back once the task finishes."
        ),
        request=None,
        responses={202: AsyncOperationResponseSerializer},
    )
    @action(detail=True, methods=["post"])
    def convert_to_versioned(self, request, pk, **kwargs):
        """Convert an unversioned repository back into a versioned one via a repository-locked task."""
        from pulp_maven.app.tasks import convert_to_versioned

        repository = self.get_object()
        if repository.versioned:
            raise ValidationError("Repository is already versioned.")
        result = dispatch(
            convert_to_versioned,
            exclusive_resources=[repository],
            kwargs={"repository_pk": str(repository.pk)},
        )
        return OperationPostponedResponse(result, request)

    @extend_schema(
        summary="Copy from a base version",
        description=(
            "Create a new repository version whose content is a verbatim copy of the given "
            "base_version, with no net add/remove. The base version's already-generated "
            "maven-metadata.xml, HTML index pages and package units are carried over and reused "
            "instead of being regenerated, so the copy's metadata is byte-identical to the source "
            "(including its lastUpdated). The Bloom filter and path index are built for the new "
            "repository/version. Use this to clone a repository (or one of its versions) cheaply; "
            "to copy and also add or remove content, use the modify endpoint with base_version."
        ),
        request=MavenRepositoryCopySerializer,
        responses={202: AsyncOperationResponseSerializer},
    )
    @action(detail=True, methods=["post"], serializer_class=MavenRepositoryCopySerializer)
    def copy(self, request, pk, **kwargs):
        """Create a new version from a base_version, reusing its carried content."""
        from pulp_maven.app.tasks import base_version_copy

        repository = self.get_object()
        if not repository.versioned:
            raise ValidationError(
                "Unversioned repositories do not support base_version copy; they serve their "
                "current state dynamically."
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        base_version = serializer.validated_data["base_version"]
        result = dispatch(
            base_version_copy,
            exclusive_resources=[repository],
            shared_resources=[base_version.repository],
            kwargs={
                "repository_pk": str(repository.pk),
                "base_version_pk": str(base_version.pk),
            },
        )
        return OperationPostponedResponse(result, request)


class MavenRepositoryVersionViewSet(RepositoryVersionViewSet):
    """
    MavenRepositoryVersion represents a single Maven repository version.

    Cursor pagination is a Maven-only pilot. If successful, this behavior should
    move to pulpcore so repository-version endpoints share one cursor contract
    across plugins.
    """

    parent_viewset = MavenRepositoryViewSet

    def filter_queryset(self, queryset):
        if self.request.query_params.get("pagination") != "cursor":
            return super().filter_queryset(queryset)
        query_params = self.request._request.GET
        filtered_params = query_params.copy()
        filtered_params.pop("pagination", None)
        filtered_params.pop("cursor", None)
        filtered_params.pop("page_size", None)
        filtered_params.pop("ordering", None)
        self.request._request.GET = filtered_params
        try:
            return super().filter_queryset(queryset)
        finally:
            self.request._request.GET = query_params

    def paginate_queryset(self, queryset):
        if self.request.query_params.get("pagination") != "cursor":
            return super().paginate_queryset(queryset)
        if "ordering" in self.request.query_params:
            raise ValidationError({"ordering": "ordering cannot be used with cursor pagination"})
        self._cursor_version_paginator = MavenRepositoryVersionCursorPagination()
        return self._cursor_version_paginator.paginate_queryset(queryset, self.request, view=self)

    def get_paginated_response(self, data):
        paginator = getattr(self, "_cursor_version_paginator", None)
        if paginator is not None:
            return paginator.get_paginated_response(data)
        return super().get_paginated_response(data)

    DEFAULT_ACCESS_POLICY = {  # noqa: RUF012
        "statements": [
            {
                "action": ["list", "retrieve"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": "has_repository_model_or_domain_or_obj_perms:maven.view_mavenrepository",
            },
            {
                "action": ["destroy"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_repository_model_or_domain_or_obj_perms:maven.delete_mavenrepository",
                    "has_repository_model_or_domain_or_obj_perms:maven.view_mavenrepository",
                ],
            },
            {
                "action": ["repair"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_repository_model_or_domain_or_obj_perms:maven.repair_mavenrepository",
                    "has_repository_model_or_domain_or_obj_perms:maven.view_mavenrepository",
                ],
            },
        ],
    }


class MavenDistributionViewSet(DistributionViewSet, RolesMixin):
    """
    ViewSet for Maven Distributions.
    """

    endpoint_name = "maven"
    queryset = MavenDistribution.objects.all()
    serializer_class = MavenDistributionSerializer

    queryset_filtering_required_permission = "maven.view_mavendistribution"

    DEFAULT_ACCESS_POLICY = {  # noqa: RUF012
        "statements": [
            {
                "action": ["list", "my_permissions"],
                "principal": "authenticated",
                "effect": "allow",
            },
            {
                "action": ["create"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_perms:maven.add_mavendistribution",
                    "has_repo_or_repo_ver_param_model_or_domain_or_obj_perms:maven.view_mavenrepository",
                ],
            },
            {
                "action": ["retrieve"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": "has_model_or_domain_or_obj_perms:maven.view_mavendistribution",
            },
            {
                "action": ["update", "partial_update"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.change_mavendistribution",
                    "has_model_or_domain_or_obj_perms:maven.view_mavendistribution",
                    "has_repo_or_repo_ver_param_model_or_domain_or_obj_perms:maven.view_mavenrepository",
                ],
            },
            {
                "action": ["set_label", "unset_label"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.change_mavendistribution",
                    "has_model_or_domain_or_obj_perms:maven.view_mavendistribution",
                ],
            },
            {
                "action": ["destroy"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.delete_mavendistribution",
                    "has_model_or_domain_or_obj_perms:maven.view_mavendistribution",
                ],
            },
            {
                "action": ["list_roles", "add_role", "remove_role"],
                "principal": "authenticated",
                "effect": "allow",
                "condition": [
                    "has_model_or_domain_or_obj_perms:maven.manage_roles_mavendistribution"
                ],
            },
        ],
        "creation_hooks": [
            {
                "function": "add_roles_for_object_creator",
                "parameters": {"roles": "maven.mavendistribution_owner"},
            },
        ],
        "queryset_scoping": {"function": "scope_queryset"},
    }
    LOCKED_ROLES = {  # noqa: RUF012
        "maven.mavendistribution_creator": ["maven.add_mavendistribution"],
        "maven.mavendistribution_owner": [
            "maven.view_mavendistribution",
            "maven.change_mavendistribution",
            "maven.delete_mavendistribution",
            "maven.manage_roles_mavendistribution",
        ],
        "maven.mavendistribution_viewer": ["maven.view_mavendistribution"],
    }
