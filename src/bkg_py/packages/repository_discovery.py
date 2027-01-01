"""Read public, repository-linked packages when GitHub hides a user's Packages tab."""

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import cast
from urllib.parse import quote

from ..database.models import OwnerScanPackage, RepositoryCursor
from .discovery import (
    OwnerListingClient,
    PackageDiscoveryError,
    PackageListingRequest,
    PackageListingService,
)

_REPOSITORIES_PER_PAGE = 100
_REPOSITORY_NAME = re.compile(r"(?!\.{1,2}$)[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class RepositoryListing:
    """One validated repository page and its position in a public-only pass."""

    current: RepositoryCursor
    packages: tuple[OwnerScanPackage, ...]
    following: RepositoryCursor | None


def _repository_name(value: object, owner: str, owner_id: str) -> str:
    if isinstance(value, Mapping):
        entry = cast(Mapping[str, object], value)
        name = entry.get("name")
        identity = entry.get("owner")
        if (
            isinstance(name, str)
            and _REPOSITORY_NAME.fullmatch(name)
            and entry.get("private") is False
            and entry.get("visibility") == "public"
            and isinstance(identity, Mapping)
        ):
            user = cast(Mapping[str, object], identity)
            if (
                str(user.get("id")) == owner_id
                and str(user.get("login")).casefold() == owner.casefold()
            ):
                return name
    raise PackageDiscoveryError(f"Unexpected public repository identity for {owner}")


@dataclass(frozen=True)
class RepositoryDiscovery:  # pylint: disable=too-few-public-methods
    """Iterate public forks and original repositories in stable name order."""

    client: OwnerListingClient
    owner: str
    owner_id: str
    check_stop: Callable[[], None]

    def pages(self, cursor: RepositoryCursor) -> Iterator[RepositoryListing]:
        """Follow repository and package pagination without mixing their cursors."""

        listings = PackageListingService(self.client)
        while True:
            self.check_stop()
            number, index = divmod(cursor.offset, _REPOSITORIES_PER_PAGE)
            names, more = self._repositories(number + 1)
            if index >= len(names):
                return
            for position, name in enumerate(names[index:], start=index):
                # A rename or insertion can move a repository between requests.
                if cursor.repository != name:
                    cursor = RepositoryCursor(cursor.offset, 1, name)
                while True:
                    self.check_stop()
                    page = listings.fetch(
                        PackageListingRequest("users", self.owner, cursor.page, 0, name)
                    )
                    if page.has_more:
                        following = RepositoryCursor(
                            cursor.offset, cursor.page + 1, name
                        )
                    elif more or position + 1 < len(names):
                        following = RepositoryCursor(cursor.offset + 1)
                    else:
                        following = None
                    yield RepositoryListing(cursor, page.packages, following)
                    if following is None:
                        return
                    cursor = following
                    if not page.has_more:
                        break

    def _repositories(self, number: int) -> tuple[tuple[str, ...], bool]:
        response = self.client.rest_json_optional(
            f"users/{quote(self.owner, safe='')}/repos?type=owner&sort=full_name"
            f"&direction=asc&per_page={_REPOSITORIES_PER_PAGE}&page={number}"
        )
        values: object = response.value if response is not None else None
        if response is None or not isinstance(values, list):
            raise PackageDiscoveryError(
                f"Public repositories unavailable for {self.owner}"
            )
        names = tuple(
            _repository_name(row, self.owner, self.owner_id)
            for row in cast(list[object], values)
        )
        more = response.next_url is not None
        if len(names) > _REPOSITORIES_PER_PAGE or (
            more and len(names) != _REPOSITORIES_PER_PAGE
        ):
            raise PackageDiscoveryError(
                f"Invalid repository pagination for {self.owner}"
            )
        return names, more
