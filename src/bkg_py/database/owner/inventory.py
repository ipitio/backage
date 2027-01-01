"""Staged inventory reads and terminal exclusions for active owner scans."""

import sqlite3
from collections.abc import Sequence

from ..models import OwnerScanPackage, OwnerScanPage, RepositoryCursor
from ..support import transaction
from .scans import observe_routes, require_active


def checkpoint_repositories(
    connection: sqlite3.Connection,
    page: OwnerScanPage,
    cursor: RepositoryCursor | None,
    packages: Sequence[OwnerScanPackage],
) -> None:
    """Checkpoint additive work or finish it without reconciling owner inventory."""

    with transaction(connection):
        require_active(connection, page.owner_id, page.marker)
        if cursor is None:
            connection.execute(
                """
                update bkg_owner_scans set status = 'partial', updated_at = ?,
                    repository_offset = null, repository_page = 1, repository_name = '',
                    failure_count = 0, retry_after = 0, last_error = ''
                where owner_id = ?
                """,
                (page.updated_at, page.owner_id),
            )
        else:
            observe_routes(connection, page.owner_id, packages)
            connection.execute(
                """
                update bkg_owner_scans set updated_at = ?, repository_offset = ?,
                    repository_page = ?, repository_name = ?
                where owner_id = ?
                """,
                (
                    page.updated_at,
                    cursor.offset,
                    cursor.page,
                    cursor.repository,
                    page.owner_id,
                ),
            )


def observed(
    connection: sqlite3.Connection,
    owner_id: str,
    marker: str,
) -> tuple[OwnerScanPackage, ...]:
    """Return identities staged across every page of one active scan."""

    require_active(connection, owner_id, marker)
    rows = connection.execute(
        """
        select owner_type, package_type, repo, package
        from bkg_owner_scan_packages
        where owner_id = ? and marker = ?
        order by owner_type, package_type, repo, package
        """,
        (owner_id, marker),
    ).fetchall()
    return tuple(OwnerScanPackage(*(str(value) for value in row)) for row in rows)


def exclude(
    connection: sqlite3.Connection,
    owner_id: str,
    marker: str,
    packages: Sequence[OwnerScanPackage],
) -> None:
    """Remove successfully retired exclusions from the active scan inventory."""

    with transaction(connection):
        require_active(connection, owner_id, marker)
        connection.executemany(
            """
            delete from bkg_owner_scan_packages
            where owner_id = ? and marker = ? and owner_type = ?
              and package_type = ? and repo = ? and package = ?
            """,
            (
                (
                    owner_id,
                    marker,
                    package.owner_type,
                    package.package_type,
                    package.repo,
                    package.package,
                )
                for package in packages
            ),
        )
