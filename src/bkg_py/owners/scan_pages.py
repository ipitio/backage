"""Resumable owner package-listing page orchestration."""

import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from ..database.models import (
    OwnerScanPackage,
    OwnerScanPage,
    OwnerScanWorkSelection,
    RepositoryCursor,
)
from ..database.owner.scan_repository import OwnerScanRepository
from ..packages.discovery import (
    OwnerListingClient,
    PackageDiscoveryError,
    PackageListingRequest,
    fetch_package_listing_page,
)
from ..packages.inventory_probe import PackageInventoryProbe
from ..packages.repository_discovery import RepositoryDiscovery
from .package_updates import (
    OwnerPackageRefreshRequest,
    OwnerPackageRefreshResult,
    OwnerPackageRefreshService,
)

_MAX_PAGES_PER_RUN = 51

MessageSink = Callable[[str], None]
StopCheck = Callable[[], None]
Clock = Callable[[], int]


class OwnerScanPageError(RuntimeError):
    """An owner page scan request is invalid."""


@dataclass(frozen=True)
class OwnerScanPagesRequest:
    """Inputs for one bounded, resumable owner listing pass."""

    owner_type: str
    marker: str
    start_page: int
    mode: int
    package_refresh: OwnerPackageRefreshRequest
    max_pages: int = _MAX_PAGES_PER_RUN
    repository_cursor: RepositoryCursor | None = None

    def __post_init__(self) -> None:
        if self.start_page < 1:
            raise OwnerScanPageError("owner scan start page must be positive")
        if self.max_pages < 1:
            raise OwnerScanPageError("owner scan page limit must be positive")


@dataclass(frozen=True)
class OwnerScanPagesResult:
    """Durable cursor and owner state after one bounded page pass."""

    next_page: int
    pages_processed: int
    completed: bool = False
    owner_missing: bool = False
    first_page_empty: bool = False
    repository_pass: bool = False


@dataclass(frozen=True)
class OwnerScanPageExecution:
    """Runtime hooks shared by one owner page pass."""

    check_stop: StopCheck
    progress: MessageSink
    now: Clock = lambda: int(time.time())


class OwnerScanPageService:  # pylint: disable=too-few-public-methods
    """Fetch, stage, refresh, and advance owner pages with one HTTP client."""

    def __init__(
        self,
        repository: OwnerScanRepository,
        client: OwnerListingClient,
        package_refresh: OwnerPackageRefreshService,
        execution: OwnerScanPageExecution,
        *,
        inventory_probe: PackageInventoryProbe | None = None,
    ) -> None:
        self.repository = repository
        self.client = client
        self.package_refresh = package_refresh
        self.execution = execution
        self.inventory_probe = (
            inventory_probe
            if inventory_probe is not None
            else PackageInventoryProbe(check_stop=execution.check_stop)
        )

    def scan(self, request: OwnerScanPagesRequest) -> OwnerScanPagesResult:
        """Process listing pages until the listing or this pass is complete."""

        refresh_request = request.package_refresh
        owner_id = refresh_request.owner_id
        owner = refresh_request.owner
        page_number = request.start_page
        first_page_empty = False

        for page_offset in range(request.max_pages):
            self.execution.check_stop()
            self.execution.progress(f"Starting {owner} page {page_number}...")
            fetched = fetch_package_listing_page(
                self.client,
                PackageListingRequest(
                    request.owner_type,
                    owner,
                    page_number,
                    request.mode,
                ),
                verify_empty_with_api=refresh_request.policy.use_rest_api,
                inventory_probe=self.inventory_probe,
            )
            page = fetched.page
            self.execution.progress(f"Started {owner} page {page_number}")
            if fetched.owner_missing:
                return OwnerScanPagesResult(
                    page_number,
                    page_offset,
                    owner_missing=True,
                    first_page_empty=first_page_empty,
                )

            if fetched.listing_unavailable:
                if fetched.public_user_id and fetched.public_user_id == owner_id:
                    self.execution.progress(
                        f"{fetched.diagnostic}; checking public repos for {owner}"
                    )
                    return self._repositories(request)
                raise PackageDiscoveryError(fetched.diagnostic)
            if fetched.diagnostic:
                self.execution.progress(fetched.diagnostic)
            first_page_empty = first_page_empty or (
                page_number == 1 and not page.packages
            )

            self.repository.observe_owner_scan_page(
                OwnerScanPage(
                    owner_id,
                    request.marker,
                    page_number,
                    self.execution.now(),
                ),
                page.packages,
            )
            refreshed = self._refresh(refresh_request, page.packages)
            self.repository.exclude_owner_scan_packages(
                owner_id, request.marker, refreshed.opted_out
            )
            self.repository.advance_owner_scan_page(
                OwnerScanPage(
                    owner_id,
                    request.marker,
                    page_number,
                    self.execution.now(),
                )
            )
            page_number += 1
            if not page.has_more:
                return OwnerScanPagesResult(
                    page_number,
                    page_offset + 1,
                    completed=True,
                    first_page_empty=first_page_empty,
                )

        return OwnerScanPagesResult(
            page_number,
            request.max_pages,
            first_page_empty=first_page_empty,
        )

    def _refresh(
        self,
        request: OwnerPackageRefreshRequest,
        packages: tuple[OwnerScanPackage, ...],
    ) -> OwnerPackageRefreshResult:
        work = self.repository.owner_scan_packages_needing_refresh(
            OwnerScanWorkSelection(
                request.owner_id,
                request.owner,
                packages,
                request.since,
                request.batch_marker,
            )
        )
        selected = self.package_refresh.select_work(
            replace(request, packages=packages), work
        )
        return self.package_refresh.refresh(replace(request, packages=selected))

    def _repositories(self, request: OwnerScanPagesRequest) -> OwnerScanPagesResult:
        refresh = request.package_refresh
        owner = refresh.owner
        discovery = RepositoryDiscovery(
            self.client, owner, refresh.owner_id, self.execution.check_stop
        )
        cursor = request.repository_cursor or RepositoryCursor()
        page = OwnerScanPage(refresh.owner_id, request.marker, 1, self.execution.now())
        self.repository.checkpoint_repositories(page, cursor)
        # Known unlinked packages remain refreshable even without a profile listing.
        if refresh.packages:
            self._refresh(refresh, refresh.packages)
        public = replace(refresh, policy=replace(refresh.policy, require_metrics=True))
        count = 0
        for count, listing in enumerate(discovery.pages(cursor), start=1):
            if listing.packages:
                self.repository.checkpoint_repositories(
                    page, listing.current, listing.packages
                )
                result = self._refresh(public, listing.packages)
                if any(
                    item.result is None
                    or item.result.outcome not in {"refreshed", "opted_out"}
                    for item in result.items
                ):
                    raise PackageDiscoveryError(
                        "Unfinished public package refresh for "
                        f"{owner}/{listing.current.repository}"
                    )
            if listing.following is None:
                break
            self.repository.checkpoint_repositories(
                replace(page, updated_at=self.execution.now()), listing.following
            )
            if count >= request.max_pages:
                return OwnerScanPagesResult(1, count, repository_pass=True)
        self.execution.progress(
            f"Checked {count} public repository package page(s) for {owner}; "
            "owner inventory remains unverified"
        )
        return OwnerScanPagesResult(1, count, completed=True, repository_pass=True)
