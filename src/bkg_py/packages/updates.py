"""Package metadata refresh, persistence, and generated-file publication."""

import json
import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..database.models import (
    PackageRecord,
    PackageRef,
    VersionRecord,
)
from ..database.package.repository import PackageRepository
from ..database.support import DatabaseError
from ..github import GitHubError, GitHubNotFoundError
from ..publication import (
    PublicationError,
    PublicationLimits,
    PublicationResult,
    publish_json_file,
)
from ..publication.artifacts import (
    remove_legacy_package_sidecars,
    remove_package_artifacts,
)
from ..publication.rendering import (
    PackageRenderOptions,
    RenderingError,
    render_package_file,
)
from .enrichment import (
    METRIC_TEXT_REQUEST_POLICY,
    PACKAGE_METRIC_SCOPE,
    transient_request_error,
)
from .versions.ingestion import (
    VersionIngestionError,
    VersionListingUnavailable,
    VersionPageClient,
)
from .versions.metadata import (
    DownloadMetrics,
    VersionListingContext,
    extract_package_download_metrics,
    package_detail_html_url,
)
from .versions.selection import VersionSelectionSettings
from .versions.updates import (
    VersionRefreshError,
    VersionRefreshExecution,
    VersionRefreshPolicy,
    VersionRefreshRequest,
    VersionRefreshResult,
    VersionRefreshService,
)

DiagnosticSink = Callable[[str], None]
StopCheck = Callable[[], None]
_PRIVATE_CAPABLE_MODE = 3
_UNKNOWN_METRICS = DownloadMetrics(-1, -1, -1, -1)


def html_authentication_required(use_rest_api: bool, mode: int) -> bool:
    """Return whether HTML enrichment may need private package access."""

    return use_rest_api and mode >= _PRIVATE_CAPABLE_MODE


def hosted_size_fallback_allowed(mode: int) -> bool:
    """Return whether package identities may be sent to a hosted size service."""

    return mode < _PRIVATE_CAPABLE_MODE


class PackageRefreshError(RuntimeError):
    """One package could not be committed and published reliably."""


@dataclass(frozen=True)
class PackageRefreshPolicy:
    """Compatibility switches controlling one package refresh."""

    write_legacy: bool
    use_rest_api: bool
    mode: int
    require_metrics: bool = False

    @property
    def authenticate_html(self) -> bool:
        """Return whether HTML enrichment may need private package access."""

        return html_authentication_required(self.use_rest_api, self.mode)

    @property
    def allow_hosted_size_fallback(self) -> bool:
        """Return whether this public-only mode may use hosted container sizing."""

        return hosted_size_fallback_allowed(self.mode)

    @property
    def version_policy(self) -> VersionRefreshPolicy:
        """Return the version service's network-access policy."""

        return VersionRefreshPolicy(
            use_rest_api=self.use_rest_api,
            authenticate_html=self.authenticate_html,
            allow_hosted_size_fallback=self.allow_hosted_size_fallback,
        )


@dataclass(frozen=True)
class PackageRefreshRequest:
    """Identity, storage, and policy for one package refresh."""

    package_ref: PackageRef
    legacy_table: str
    since: str
    destination: Path
    policy: PackageRefreshPolicy
    batch_marker: str = ""


@dataclass(frozen=True)
class PackageRefreshExecution:
    """Shared runtime services used by one package refresh."""

    version: VersionRefreshExecution
    selection: VersionSelectionSettings
    publication_limits: PublicationLimits
    optout_file: Path
    check_stop: StopCheck


@dataclass(frozen=True)
class PackageRefreshResult:
    """Persistence and publication outcome for one package."""

    outcome: str
    package_written: bool = False
    version_refresh: VersionRefreshResult | None = None
    publication: PublicationResult | None = None

    def json_summary(self) -> str:
        """Return the compact shell-facing refresh summary."""

        return json.dumps(
            {
                "outcome": self.outcome,
                "package_written": self.package_written,
                "records_written": (
                    0
                    if self.version_refresh is None
                    else self.version_refresh.records_written
                ),
                "json_size": (
                    0 if self.publication is None else self.publication.json_size
                ),
                "xml_size": (
                    0 if self.publication is None else self.publication.xml_size
                ),
            },
            separators=(",", ":"),
        )


@dataclass(frozen=True)
class PackageOptOuts:
    """Literal and component-regex package exclusions from ``optout.txt``."""

    entries: tuple[str, ...]

    @classmethod
    def load(cls, path: Path) -> PackageOptOuts:
        """Read non-empty exclusions, treating an absent file as empty."""

        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return cls(())
        except (OSError, UnicodeError) as error:
            raise PackageRefreshError(f"failed to read {path}: {error}") from error
        return cls(tuple(line.strip() for line in lines if line.strip()))

    def matches(self, package: PackageRef) -> bool:
        """Return whether any owner, repository, or package exclusion matches."""

        return any(_optout_matches(entry, package) for entry in self.entries)


class PackageRefreshService:  # pylint: disable=too-few-public-methods
    """Refresh one package and publish files from its committed database state."""

    def __init__(
        self,
        repository: PackageRepository,
        client: VersionPageClient,
        execution: PackageRefreshExecution,
    ) -> None:
        self.repository = repository
        self.client = client
        self.execution = execution

    def refresh(self, request: PackageRefreshRequest) -> PackageRefreshResult:
        """Run package metadata, version, database, and publication work."""

        self.execution.check_stop()
        package = request.package_ref
        if PackageOptOuts.load(self.execution.optout_file).matches(package):
            self.repository.mark_package_publication_pending(
                package, self.execution.version.today()
            )
            remove_package_artifacts(request.destination)
            self.repository.retire_package(package)
            return PackageRefreshResult("opted_out")

        today = self.execution.version.today()
        already_updated = (
            self.repository.package_completed_in_batch(package, request.batch_marker)
            if request.batch_marker
            else self.repository.package_updated_since(package, request.since)
        )
        version_result: VersionRefreshResult | None = None
        advertised_metrics = _UNKNOWN_METRICS
        source_package_id = self.repository.package_source_id(package)
        if not already_updated:
            advertised_metrics = self._package_metrics(
                package,
                authenticated=request.policy.authenticate_html,
                source_package_id=source_package_id,
            )
            if advertised_metrics is None or (
                request.policy.require_metrics
                and advertised_metrics == _UNKNOWN_METRICS
            ):
                return PackageRefreshResult("metadata_unavailable")
            version_result = self._refresh_versions(
                request,
                today,
                force_refresh=bool(request.batch_marker),
            )
            if version_result is None and source_package_id:
                return PackageRefreshResult("versions_unavailable")

        source = self.repository.version_rows(
            package,
            since=request.since,
            legacy_table=request.legacy_table,
        )
        package_written = not already_updated
        if package_written:
            self.repository.write_package_pending_publication(
                _package_record(package, source.rows, advertised_metrics, today=today)
            )
        else:
            self.repository.mark_package_publication_pending(package, today)

        publication = self._publish(request, has_versions=bool(source.rows))
        self.repository.cleanup_legacy_package(
            package,
            request.legacy_table,
            since=request.since,
        )
        self.repository.clear_package_publication(package)
        self._verify_publication(request, publication, today)
        self.repository.mark_package_batch_completed(
            package,
            request.batch_marker,
            today,
        )
        return PackageRefreshResult(
            "refreshed",
            package_written=package_written,
            version_refresh=version_result,
            publication=publication,
        )

    def _package_metrics(
        self,
        package: PackageRef,
        *,
        authenticated: bool,
        source_package_id: str = "",
    ) -> DownloadMetrics | None:
        context = _listing_context(package, source_package_id=source_package_id)
        url = package_detail_html_url(context)
        enrichment = self.execution.version.metric_enrichment
        with enrichment.request(PACKAGE_METRIC_SCOPE) as lease:
            if not lease:
                return None
            try:
                html = self.client.get_text(
                    url,
                    authenticated=authenticated,
                    policy=METRIC_TEXT_REQUEST_POLICY,
                )
            except GitHubNotFoundError:
                lease.record_success()
                return None
            except GitHubError as error:
                cooldown = None
                if transient_request_error(error):
                    cooldown = lease.record_transient_failure()
                else:
                    lease.record_success()
                self.execution.version.diagnostic(
                    f"Package detail request failed for {url}: {error}"
                )
                if cooldown is not None:
                    self.execution.version.diagnostic(
                        "Pausing GitHub metric enrichment for "
                        f"{cooldown:g}s after repeated transient failures; "
                        "retrying affected packages later"
                    )
                return None if transient_request_error(error) else _UNKNOWN_METRICS
            lease.record_success()
        metrics = extract_package_download_metrics(html)
        if metrics == _UNKNOWN_METRICS:
            self.execution.version.diagnostic(
                f"Package detail page has no recognized download metrics for "
                f"{package.owner}/{package.package}"
            )
        return metrics

    def _refresh_versions(
        self,
        request: PackageRefreshRequest,
        today: str,
        *,
        force_refresh: bool,
    ) -> VersionRefreshResult | None:
        execution = self.execution.version
        try:
            return VersionRefreshService(
                self.repository,
                self.client,
                VersionRefreshExecution(
                    execution.worker_runner,
                    execution.size_resolver,
                    diagnostic=execution.diagnostic,
                    today=lambda: today,
                    metric_enrichment=execution.metric_enrichment,
                    listing_recovery=execution.listing_recovery,
                ),
            ).refresh(
                VersionRefreshRequest(
                    package_ref=request.package_ref,
                    legacy_table=request.legacy_table,
                    write_legacy=request.policy.write_legacy,
                    policy=request.policy.version_policy,
                    since=request.since,
                    mark_publication_pending=True,
                ),
                self.execution.selection,
                force_refresh=force_refresh,
            )
        except VersionListingUnavailable as error:
            if self.repository.package_source_id(request.package_ref):
                execution.diagnostic(str(error))
            return None
        except (
            DatabaseError,
            GitHubError,
            OSError,
            VersionIngestionError,
            VersionRefreshError,
        ) as error:
            package = request.package_ref
            execution.diagnostic(
                f"Version refresh failed for {package.owner}/{package.package}; "
                f"using available data: {error}"
            )
            return None

    def _publish(
        self,
        request: PackageRefreshRequest,
        *,
        has_versions: bool,
    ) -> PublicationResult:
        destination = request.destination
        destination.parent.mkdir(parents=True, exist_ok=True)
        remove_legacy_package_sidecars(destination)
        descriptor, staged_name = tempfile.mkstemp(
            dir=destination.parent,
            prefix=f".{destination.name}.",
        )
        os.close(descriptor)
        staged = Path(staged_name)
        staged.unlink()
        try:
            render_package_file(
                self.repository,
                request.package_ref,
                staged,
                PackageRenderOptions(
                    since=request.since,
                    version_limit=-1,
                    legacy_table=request.legacy_table,
                    previous_publication=destination,
                ),
                self.execution.check_stop,
            )
            if not has_versions:
                package = request.package_ref
                self.execution.version.diagnostic(
                    f"No version rows available for {package.owner}/{package.package}; "
                    "using package-level fallback data"
                )
            return publish_json_file(
                staged,
                self.execution.check_stop,
                self.execution.publication_limits,
                destination,
            )
        except (OSError, PublicationError, RenderingError) as error:
            raise PackageRefreshError(str(error)) from error
        finally:
            staged.unlink(missing_ok=True)

    def _verify_publication(
        self,
        request: PackageRefreshRequest,
        publication: PublicationResult,
        today: str,
    ) -> None:
        package = request.package_ref
        problems: list[str] = []
        if not self.repository.package_updated_since(package, request.since):
            problems.append("current package row missing")
        if self.repository.package_publication_pending(package):
            problems.append("publication marker still pending")

        expected_files = (
            (request.destination, publication.json_size),
            (request.destination.with_suffix(".xml"), publication.xml_size),
        )
        for path, expected_size in expected_files:
            try:
                actual_size = path.stat().st_size
            except FileNotFoundError:
                problems.append(f"missing {path.name}")
                continue
            if actual_size != expected_size:
                problems.append(
                    f"{path.name} size {actual_size} does not match {expected_size}"
                )

        if not problems:
            return
        self.repository.mark_package_publication_pending(package, today)
        identity = f"{package.owner}/{package.repo}/{package.package}"
        raise PackageRefreshError(
            f"package publication verification failed for {identity}: "
            f"{'; '.join(problems)}"
        )


def _package_record(
    package: PackageRef,
    versions: tuple[VersionRecord, ...],
    advertised: DownloadMetrics,
    *,
    today: str,
) -> PackageRecord:
    newest_sized = max(
        (version for version in versions if version.metrics.size >= 0),
        key=lambda version: (_numeric_version_id(version.version_id), version.date),
        default=None,
    )
    size = -1 if newest_sized is None else newest_sized.metrics.size
    return PackageRecord(
        package_ref=package,
        downloads=advertised.total,
        downloads_month=advertised.month,
        downloads_week=advertised.week,
        downloads_day=advertised.day,
        size=size,
        date=today,
    )


def _numeric_version_id(value: str) -> int:
    return int(value) if value.isdecimal() else 0


def _listing_context(
    package: PackageRef, *, source_package_id: str = ""
) -> VersionListingContext:
    return VersionListingContext(
        owner_type=package.owner_type,
        owner=package.owner,
        repo=package.repo,
        package_type=package.package_type,
        package=package.package,
        source_package_id=source_package_id,
    )


def _optout_matches(entry: str, package: PackageRef) -> bool:
    if entry.startswith("/"):
        components = re.sub(r"/(?=/)", "\n", entry).splitlines()
    else:
        components = entry.split("/", maxsplit=2)
    targets = (package.owner, package.repo, package.package)
    if not components or len(components) > len(targets):
        return False
    return all(
        _optout_component_matches(component, target)
        for component, target in zip(
            components,
            targets[: len(components)],
            strict=True,
        )
    )


def _optout_component_matches(component: str, target: str) -> bool:
    if not component.startswith("/"):
        return component == target
    try:
        return re.search(component.removeprefix("/"), target) is not None
    except re.error:
        return False
