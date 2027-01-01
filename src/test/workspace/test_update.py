"""Integration tests for the Python-owned outer update lifecycle."""

import hashlib
import os
import secrets
from collections.abc import Iterable, Mapping
from datetime import date
from pathlib import Path

import httpx
import pytest

from bkg_py.application import ApplicationContext
from bkg_py.database.composition import DatabaseRepositories
from bkg_py.database.models import PackageRecord, PackageRef
from bkg_py.database.settings import DatabaseSettings
from bkg_py.github import GitHubClient, GitHubSettings
from bkg_py.result import ExitStatus
from bkg_py.workspace import GitSourceRepository, WorkflowHandoffControl
from bkg_py.workspace import update as workspace_update
from bkg_py.workspace.activity import read_run_receipt, receipt_path
from bkg_py.workspace.update import (
    UpdateApplicationRequest,
    UpdateWorkflowExecution,
    UpdateWorkflowRequest,
    run_update_workflow,
)

from .repository_support import create_repository_with_remote, git

TEST_GITHUB_TOKEN = secrets.token_urlsafe(12)


def _workflow_source(tmp_path: Path) -> tuple[Path, Path]:
    repository, remote = create_repository_with_remote(tmp_path)
    (repository / "src").mkdir()
    (repository / "src" / "env.env").write_text("", encoding="utf-8")
    (repository / "owners.txt").write_text("", encoding="utf-8")
    (repository / "optout.txt").write_text("", encoding="utf-8")
    git(repository, "add", "-A")
    git(repository, "commit", "-qm", "workflow source")
    git(repository, "push", "-q", "origin", "master")
    git(repository, "branch", "index")
    git(repository, "push", "-qu", "origin", "index")
    return repository, remote


def _snapshot_payload(invocation: Path) -> None:
    archive = invocation / ".bkg" / ".snapshot" / "index.db"
    archive.parent.mkdir(parents=True)
    DatabaseRepositories(DatabaseSettings(archive)).kernel.ensure_schema()


def _set_workflow_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", TEST_GITHUB_TOKEN)
    monkeypatch.setenv("GITHUB_ACTOR", "test-actor")
    monkeypatch.setenv("GITHUB_OWNER", "example")
    monkeypatch.setenv("GITHUB_REPO", "backage")
    monkeypatch.setenv("GITHUB_BRANCH", "master")
    monkeypatch.delenv("BKG_HANDOFF_CONTROL_REF", raising=False)


@pytest.mark.parametrize(
    "case", ["new", "retry", "published", "missing", "network", "transfer"]
)
def test_workflow_bootstrap_requires_empty_index_and_no_releases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """Missing data must never turn an established fork into a fresh install."""

    source, remote = _workflow_source(tmp_path)
    if case not in {"published", "network", "transfer"}:
        git(source, "push", "origin", "--delete", "index")
    if case == "retry":
        git(source, "branch", "-D", "index")
        repository = GitSourceRepository(source)
        repository.create_empty_branch("index")
        repository.push_branch("index")
    _set_workflow_environment(monkeypatch)
    before = git(remote, "rev-parse", "master").stdout
    started: list[bool] = []
    diagnostics: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if case == "transfer" and request.url.path.endswith("/latest"):
            return httpx.Response(
                200,
                json={
                    "assets": [
                        {"name": "index.db", "url": "https://api.github.com/assets/1"}
                    ]
                },
            )
        if case in {"network", "transfer"}:
            raise httpx.ConnectError("offline", request=request)
        if request.url.path.endswith("/latest"):
            return httpx.Response(404)
        return httpx.Response(200, json=[{"assets": []}] if case == "missing" else [])

    def client(*_args: object, **_kwargs: object) -> GitHubClient:
        return GitHubClient(
            GitHubSettings(token=TEST_GITHUB_TOKEN, user_agent="test", max_attempts=1),
            client=httpx.Client(transport=httpx.MockTransport(respond)),
        )

    monkeypatch.setattr(ApplicationContext, "github_client", client)

    def run(
        _options: UpdateApplicationRequest,
        app: ApplicationContext,
        _handoff: WorkflowHandoffControl,
        _baseline: str | None,
    ) -> ExitStatus:
        started.append(app.config.is_first == "true")
        app.database.kernel.ensure_schema()
        app.snapshots.prepare_database_snapshot()
        return ExitStatus.SUCCESS

    status = run_update_workflow(
        UpdateWorkflowRequest(
            root=tmp_path / "checkout",
            invocation_directory=tmp_path,
            clone_url=remote.as_uri(),
        ),
        UpdateWorkflowExecution(run, diagnostic=diagnostics.append),
    )
    if case in {"new", "retry"}:
        assert status == ExitStatus.SUCCESS, diagnostics
        assert started == [True]
    else:
        assert status == ExitStatus.NON_FATAL
        assert not started
        assert diagnostics
        assert not (tmp_path / "checkout/index.db").exists()
        assert git(remote, "rev-parse", "master").stdout == before


def test_clone_url_credentials_are_captured_without_process_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Embedded clone credentials remain available to later workspace services."""

    captured_source: str | None = None
    captured_environment: dict[str, str] = {}
    captured_redacted_values: tuple[str, ...] = ()
    embedded_token = secrets.token_urlsafe(12)
    source = f"https://x-access-token:{embedded_token}@example.invalid/repository.git"
    _repository, remote = _workflow_source(tmp_path)
    invocation = tmp_path / "invocation"
    invocation.mkdir()
    _snapshot_payload(invocation)
    _set_workflow_environment(monkeypatch)
    monkeypatch.delenv("GITHUB_TOKEN")
    clone_repository = workspace_update.clone_repository

    def capture_clone(
        clone_source: str,
        destination: Path,
        branch: str,
        *,
        environment: Mapping[str, str] | None = None,
        redacted_values: Iterable[str] = (),
    ) -> GitSourceRepository:
        nonlocal captured_source, captured_environment, captured_redacted_values
        captured_source = clone_source
        captured_environment = dict(environment or {})
        captured_redacted_values = tuple(redacted_values)
        return clone_repository(
            remote.as_uri(),
            destination,
            branch,
            environment=environment,
            redacted_values=redacted_values,
        )

    def run_application(
        _options: UpdateApplicationRequest,
        application: ApplicationContext,
        _handoff: WorkflowHandoffControl,
        _baseline: str | None,
    ) -> ExitStatus:
        assert application.github_settings.token == embedded_token
        assert application.settings.source["GITHUB_TOKEN"] == embedded_token
        assert "GITHUB_TOKEN" not in os.environ
        application.snapshots.prepare_database_snapshot()
        return ExitStatus.NON_FATAL

    monkeypatch.setattr(workspace_update, "clone_repository", capture_clone)
    status = run_update_workflow(
        UpdateWorkflowRequest(
            root=Path("checkout"),
            invocation_directory=invocation,
            clone_url=source,
        ),
        UpdateWorkflowExecution(run_application=run_application),
    )

    assert status is ExitStatus.NON_FATAL
    assert captured_source == source
    assert captured_environment["GITHUB_TOKEN"] == embedded_token
    assert embedded_token in captured_redacted_values
    assert "GITHUB_TOKEN" not in os.environ


@pytest.mark.parametrize(
    ("owner", "run_status"),
    [
        ("example", ExitStatus.SUCCESS),
        ("ipitio", ExitStatus.SUCCESS),
        ("ipitio", ExitStatus.GRACEFUL_STOP),
    ],
)
def test_update_workflow_clones_restores_runs_and_publishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: str,
    run_status: ExitStatus,
) -> None:
    """One service call carries downloaded state through both owning branches."""

    _source, remote = _workflow_source(tmp_path)
    invocation = tmp_path / "invocation"
    invocation.mkdir()
    _snapshot_payload(invocation)
    _set_workflow_environment(monkeypatch)
    monkeypatch.setenv("GITHUB_OWNER", owner)
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("BKG_INDEX_DB", "outer.db")
    if owner == "ipitio":
        database = DatabaseRepositories(
            DatabaseSettings(invocation / ".bkg/.snapshot/index.db")
        )
        database.packages.write_package(
            PackageRecord(
                PackageRef("1", "users", "container", "alpha", "repo-a", "package"),
                1,
                1,
                1,
                1,
                1,
                "2026-07-28",
            )
        )
    observed_options: list[UpdateApplicationRequest] = []
    diagnostics: list[str] = []

    def run_application(
        options: UpdateApplicationRequest,
        application: ApplicationContext,
        _handoff: WorkflowHandoffControl,
        baseline: str | None,
    ) -> ExitStatus:
        observed_options.append(options)
        assert baseline is None
        assert application.config.root == str(invocation / "checkout")
        assert application.config.index_name == "index"
        assert application.github_settings.token == TEST_GITHUB_TOKEN
        assert application.settings.source["GITHUB_ACTOR"] == "test-actor"
        assert application.settings.source["GITHUB_BRANCH"] == "master"
        assert os.environ["BKG_INDEX_DB"] == "outer.db"
        application.snapshots.prepare_database_snapshot()
        index_dir = Path(application.config.index_dir or "")
        (index_dir / "generated.json").write_text("{}\n", encoding="utf-8")
        shell = index_dir / "index.html"
        shell.write_text("dashboard shell\n", encoding="utf-8")
        (Path(application.config.root) / "README.md").write_text(
            "updated source\n",
            encoding="utf-8",
        )
        return run_status

    status = run_update_workflow(
        UpdateWorkflowRequest(
            root=Path("checkout"),
            invocation_directory=invocation,
            clone_url=remote.as_uri(),
            run_date=date(2026, 7, 28),
        ),
        UpdateWorkflowExecution(
            run_application=run_application, diagnostic=diagnostics.append
        ),
    )

    assert status is ExitStatus.SUCCESS, diagnostics
    assert len(observed_options) == 1
    assert observed_options[0].source_published_today
    assert observed_options[0].working_directory == invocation / "checkout/src"
    assert observed_options[0].run_date == date(2026, 7, 28)
    assert os.environ["BKG_INDEX_DB"] == "outer.db"
    assert git(remote, "show", "index:generated.json").stdout == "{}\n"
    assert git(remote, "show", "index:index.html").stdout == "dashboard shell\n"
    assert git(remote, "show", "master:README.md").stdout == "updated source\n"
    assert (invocation / "checkout/.snapshot/index.db").stat().st_size > 100
    if owner == "ipitio":
        receipt = read_run_receipt(invocation / "checkout")
        archive = invocation / "checkout/.snapshot/index.db"
        assert (
            receipt.snapshot.sha256 == hashlib.sha256(archive.read_bytes()).hexdigest()
        )
        assert receipt.snapshot.size_bytes == archive.stat().st_size
        assert receipt.status is run_status
        assert receipt.run_id == "12345"
        assert receipt.data_date == date(2026, 7, 28)
    else:
        assert not receipt_path(invocation / "checkout").exists()


def test_update_workflow_resets_published_stop_state_before_restoring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed prior run cannot stop setup before the new run is configured."""

    source, remote = _workflow_source(tmp_path)
    git(source, "switch", "-q", "index")
    (source / ".env").write_text(
        "BKG_SCRIPT_START=1\nBKG_TIMEOUT=1\n",
        encoding="utf-8",
    )
    git(source, "add", ".env")
    git(source, "commit", "-qm", "stale run state")
    git(source, "push", "-q", "origin", "index")
    git(source, "switch", "-q", "master")

    invocation = tmp_path / "invocation"
    invocation.mkdir()
    _snapshot_payload(invocation)
    _set_workflow_environment(monkeypatch)
    ran = False

    def run_application(
        _options: UpdateApplicationRequest,
        application: ApplicationContext,
        _handoff: WorkflowHandoffControl,
        _baseline: str | None,
    ) -> ExitStatus:
        nonlocal ran
        application.stop.check()
        assert application.state.get("BKG_TIMEOUT") == "0"
        assert int(application.state.get("BKG_SCRIPT_START") or "0") > 1
        application.snapshots.prepare_database_snapshot()
        ran = True
        return ExitStatus.SUCCESS

    status = run_update_workflow(
        UpdateWorkflowRequest(
            root=Path("checkout"),
            invocation_directory=invocation,
            clone_url=remote.as_uri(),
        ),
        UpdateWorkflowExecution(run_application=run_application),
    )

    assert status is ExitStatus.SUCCESS
    assert ran


def test_update_workflow_does_not_publish_nonfatal_application_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that did not finalize successfully leaves both remotes unchanged."""

    _source, remote = _workflow_source(tmp_path)
    invocation = tmp_path / "invocation"
    invocation.mkdir()
    _snapshot_payload(invocation)
    _set_workflow_environment(monkeypatch)

    def run_application(
        _options: UpdateApplicationRequest,
        application: ApplicationContext,
        _handoff: WorkflowHandoffControl,
        _baseline: str | None,
    ) -> ExitStatus:
        application.snapshots.prepare_database_snapshot()
        index_dir = Path(application.config.index_dir or "")
        (index_dir / "not-published.json").write_text("{}\n", encoding="utf-8")
        return ExitStatus.NON_FATAL

    status = run_update_workflow(
        UpdateWorkflowRequest(
            root=Path("checkout"),
            invocation_directory=invocation,
            clone_url=remote.as_uri(),
        ),
        UpdateWorkflowExecution(run_application=run_application),
    )

    assert status is ExitStatus.NON_FATAL
    assert git(remote, "show", "index:not-published.json", check=False).returncode != 0


@pytest.mark.parametrize(
    "snapshot_content", [None, b"x"], ids=("missing", "undersized")
)
def test_update_workflow_rejects_invalid_final_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    snapshot_content: bytes | None,
) -> None:
    """Publication cannot proceed without a complete final snapshot."""

    _source, remote = _workflow_source(tmp_path)
    invocation = tmp_path / "invocation"
    invocation.mkdir()
    _snapshot_payload(invocation)
    _set_workflow_environment(monkeypatch)
    diagnostics: list[str] = []

    def run_application(
        _options: UpdateApplicationRequest,
        application: ApplicationContext,
        _handoff: WorkflowHandoffControl,
        _baseline: str | None,
    ) -> ExitStatus:
        archive = application.snapshots.prepare_database_snapshot()
        if snapshot_content is None:
            archive.unlink()
        else:
            archive.write_bytes(snapshot_content)
        return ExitStatus.SUCCESS

    status = run_update_workflow(
        UpdateWorkflowRequest(
            root=Path("checkout"),
            invocation_directory=invocation,
            clone_url=remote.as_uri(),
        ),
        UpdateWorkflowExecution(
            diagnostic=diagnostics.append,
            run_application=run_application,
        ),
    )

    assert status is ExitStatus.NON_FATAL
    assert diagnostics == ["prepared database snapshot is missing or undersized"]
