"""Exercise additive repository discovery through the normal owner update path."""

import json
import sqlite3
from pathlib import Path
from typing import cast

import pytest

from bkg_py.application import ApplicationContext
from bkg_py.concurrency import ConcurrencySettings
from bkg_py.database.models import PackageRecord, PackageRef, RepositoryCursor
from bkg_py.discovery import OwnerIdentityResolver
from bkg_py.github import GitHubClient, GitHubNotFoundError, GitHubResponseError
from bkg_py.owners.lifecycle import OwnerLifecycleResult
from bkg_py.owners.operations import OwnerOperationExecution, OwnerUpdateRequest
from bkg_py.packages.discovery import PackageListingRequest, fetch_package_listing_page
from bkg_py.run.planning import PackageWorkPlanService
from bkg_py.runtime import GracefulStop

from ..github.fake import FakeGitHubClient, UnexpectedPackageRegistryClient

_DATE = "2026-12-31"
_PROFILE = PackageListingRequest("users", "Example", 1, 0).url()
_REPOS = (
    "users/Example/repos?type=owner&sort=full_name&direction=asc&per_page=100&page=1"
)
_IDENTITY = {"login": "Example", "id": 42, "type": "User"}
_FIRST = (
    "https://github.com/Example/Alpha/packages?visibility=public&per_page=100&page=1"
)
_SECOND = (
    "https://github.com/Example/Beta/packages?visibility=public&per_page=100&page=1"
)
_DETAIL = "https://github.com/users/Example/packages/container/package/"


def _application(root: Path) -> ApplicationContext:
    return ApplicationContext.from_mapping(
        {
            "BKG_ROOT": str(root),
            "BKG_INDEX_DB": str(root / "index.db"),
            "BKG_INDEX_DIR": str(root / "index"),
            "BKG_ENV": str(root / "state.env"),
            "BKG_TAG_CACHE_PAGES": "0",
            "GITHUB_TOKEN": "ghs_example",
        }
    )


def _row(repo: str, package: str) -> str:
    return (
        '<li class="Box-row">'
        f'<a href="/users/Example/packages/container/package/{package}">package</a>'
        f'<a href="/Example/{repo}">repo</a></li>'
    )


def _listing(repo: str, package: str) -> str:
    return f'<div id="repo-packages"><h3>1 package</h3>{_row(repo, package)}</div>'


def _repository(name: str) -> dict[str, object]:
    return {
        "owner": _IDENTITY,
        "name": name,
        "private": False,
        "visibility": "public",
        "fork": True,
    }


@pytest.fixture(name="github")
def hidden_profile(monkeypatch: pytest.MonkeyPatch) -> FakeGitHubClient:
    """Model a live user with two public forks and an unavailable packages API."""

    def user(_resolver: OwnerIdentityResolver, _login: str) -> str:
        return "User"

    monkeypatch.setattr(OwnerIdentityResolver, "owner_type", user)
    client = FakeGitHubClient(
        rest_values={
            "users/Example": _IDENTITY,
            "users/Example/packages?package_type=container&per_page=1&page=1"
            "&visibility=public": GitHubResponseError(
                "Invalid argument", status_code=400
            ),
            _REPOS: [_repository("Alpha"), _repository("Beta")],
        },
        text_values={
            _PROFILE: GitHubNotFoundError("hidden listing"),
            _FIRST: _listing("Alpha", "one"),
            _SECOND: _listing("Beta", "two"),
        },
    )
    for name in ("one", "two", "unlinked"):
        client.text_values[_DETAIL + name] = (
            "<span>Total downloads</span><span>23</span>"
        )
        path = f"users/Example/packages/container/{name}/versions"
        client.rest_values[f"{path}?per_page=30&page=1"] = []
        client.text_values[f"https://github.com/{path}?page=1"] = "<div></div>"
    return client


def _update(
    root: Path, github: FakeGitHubClient, batch: str = "a"
) -> OwnerLifecycleResult:
    messages: list[str] = []
    return (
        _application(root)
        .owner_update_operation(
            cast(GitHubClient, github),
            UnexpectedPackageRegistryClient(),
            OwnerOperationExecution(
                ConcurrencySettings(max_workers=1), messages.append, messages.append
            ),
        )
        .update(OwnerUpdateRequest("42", "Example", _DATE, batch, _DATE))
    )


def test_public_forks_publish_without_reconciling_unlinked_packages(
    tmp_path: Path, github: FakeGitHubClient
) -> None:
    """Known packages keep updating even when repository discovery misses them."""

    db = _application(tmp_path).database
    known = PackageRef("42", "users", "container", "Example", "unlinked", "unlinked")
    db.packages.write_package(PackageRecord(known, 10, 1, 1, 1, 1, "2026-12-01"))
    result = _update(tmp_path, github)

    assert result.outcome == "updated", result.error
    assert result.scan
    assert result.scan.pages.repository_pass
    assert result.scan.reconciliation is None
    assert result.publication
    assert result.publication.package_count == 3
    assert not any(github.text_authentication)
    directory = tmp_path / "index" / "Example"
    for repo, name in (("Alpha", "one"), ("Beta", "two"), ("unlinked", "unlinked")):
        endpoint = directory / repo / f"{name}.json"
        assert json.loads(endpoint.read_bytes())["raw_downloads"] == 23
        assert (
            "<raw_downloads>23</raw_downloads>"
            in endpoint.with_suffix(".xml").read_text()
        )
        assert (endpoint.parent / ".xml").is_file()
    assert len(json.loads((directory / ".json").read_bytes())) == 3
    assert not db.packages.package_work_plan(_DATE).pending_discovery
    assert not db.owner_queue.deferred_owners(0)

    github.text_values[_PROFILE] = (
        '<div id="user-packages-list"><h3>3 packages</h3>'
        + "".join(
            _row(repo, name)
            for repo, name in (
                ("Alpha", "one"),
                ("Beta", "two"),
                ("unlinked", "unlinked"),
            )
        )
        + "</div>"
    )
    next_run = _update(tmp_path, github, "b")
    assert next_run.scan
    assert next_run.scan.reconciliation
    assert github.rest_requests.count(_REPOS) == 1
    assert (
        db.owners.owner_refresh_plan("42", "Example", _DATE).repository_cursor is None
    )


def test_repository_failure_retries_even_when_first_package_is_current(
    tmp_path: Path, github: FakeGitHubClient
) -> None:
    """A failed later detail stays queued across a fresh process and batch."""

    github.text_values[_DETAIL + "two"] = "<html>Unavailable</html>"
    result = _update(tmp_path, github)
    assert result.outcome == "deferred"
    assert result.retry_after > 0
    db = _application(tmp_path).database
    plan = db.owners.owner_refresh_plan("42", "Example", _DATE)
    assert plan.repository_cursor == RepositoryCursor(1, 1, "Beta")
    assert plan.has_current_data
    PackageWorkPlanService(db.packages).prepare(_DATE, tmp_path)
    assert not (tmp_path / "all_owners_in_db").read_text()
    assert (tmp_path / "owners_partially_updated").read_text() == "Example\n"
    assert not (tmp_path / "index/Example/Beta/two.json").exists()

    github.text_values[_DETAIL + "two"] = "<span>Total downloads</span><span>27</span>"
    assert _update(tmp_path, github, "b").outcome == "updated"
    assert github.text_requests.count(_FIRST) == 1
    assert github.text_requests.count(_SECOND) == 2
    assert (tmp_path / "index/Example/Beta/two.xml").is_file()


def test_interruption_resumes_the_next_package_page_and_keeps_optouts(
    tmp_path: Path, github: FakeGitHubClient
) -> None:
    """The profile cursor stays on page one while a repository resumes page two."""

    (tmp_path / "optout.txt").write_text("Example/Beta/two\n")
    github.text_values[_FIRST] = (
        _listing("Alpha", "one") + '<a rel="next" href="?page=2">'
    )
    second_page = _FIRST.removesuffix("1") + "2"
    github.text_values[second_page] = GracefulStop("timeout")
    with pytest.raises(GracefulStop, match="timeout"):
        _update(tmp_path, github)
    github.text_values[second_page] = (
        '<div id="repo-packages"><h3>0 packages</h3><div class="blankslate">'
        "<h3>No results matched your search.</h3></div></div>"
    )
    result = _update(tmp_path, github)
    assert result.outcome == "updated", result.error
    assert github.text_requests.count(_FIRST) == 1
    assert github.text_requests.count(second_page) == 2
    assert _DETAIL + "two" not in github.text_requests
    assert result.publication
    assert result.publication.package_count == 1


@pytest.mark.parametrize(
    "repositories",
    [
        [],
        [{**_repository("Alpha"), "private": True}],
        [{**_repository("Alpha"), "owner": {**_IDENTITY, "id": 77}}],
        [_repository("..")],
    ],
)
def test_unknown_or_empty_repositories_never_certify_an_empty_user(
    tmp_path: Path, github: FakeGitHubClient, repositories: list[dict[str, object]]
) -> None:
    """An inconclusive scan cannot publish or consume a manual owner."""

    github.rest_values[_REPOS] = repositories
    result = _update(tmp_path, github)
    assert result.outcome == "deferred"
    assert not result.publication
    assert github.text_requests == [_PROFILE]
    with sqlite3.connect(tmp_path / "index.db") as connection:
        assert connection.execute("select count(*) from owners").fetchone() == (0,)


@pytest.mark.parametrize(
    ("owner_type", "page", "mode"),
    [("users", 1, n) for n in (2, 3, 4, 5)] + [("users", 2, 0), ("orgs", 1, 0)],
)
def test_public_repository_fallback_is_limited_to_initial_public_user_pages(
    owner_type: str, page: int, mode: int
) -> None:
    """A later listing or a private-capable request must never switch sources."""

    request = PackageListingRequest(owner_type, "Example", page, mode)
    client = FakeGitHubClient(
        rest_values={f"{owner_type}/Example": _IDENTITY},
        text_values={request.url(): GitHubNotFoundError("missing")},
    )
    result = fetch_package_listing_page(client, request)
    assert result.listing_unavailable
    assert not result.public_user_id


def test_repository_walk_yields_after_one_listing_budget(
    tmp_path: Path, github: FakeGitHubClient
) -> None:
    """An unfinished walk keeps its next repository even across batch resets."""

    repos = [_repository(f"empty-{i}") for i in range(51)]
    github.rest_values[_REPOS] = [*repos, _repository("Beta")]
    for item in repos:
        url = PackageListingRequest("users", "Example", 1, 0, str(item["name"])).url()
        github.text_values[url] = (
            '<div id="repo-packages"><h3>0 packages</h3><div class="blankslate">'
            "<h3>No results matched your search.</h3></div></div>"
        )
    result = _update(tmp_path, github)
    assert result.outcome == "paused"
    assert _SECOND not in github.text_requests
    assert _update(tmp_path, github, "b").outcome == "updated"
    assert github.text_requests.count(_SECOND) == 1
    assert len(github.text_requests) < 60
