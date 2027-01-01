"""Publish generated index and source state to their owning Git branches."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ..files import atomic_text_output, owner_line_key
from ..result import ExitStatus
from .git import GitCommandRunner, WorkspaceError
from .index import GitIndexRepository
from .source import GitSourceRepository

MessageSink = Callable[[str], None]
_SOURCE_PATHS = ("owners.txt", "optout.txt", "README.md")


def _reconcile_list(base: str, local: str, upstream: str) -> str:
    """Replay run removals and additions without reintroducing upstream deletions."""

    original = {owner_line_key(line) for line in base.splitlines()}
    generated = local.splitlines()
    removed = original.difference(map(owner_line_key, generated))
    retained = [
        line for line in upstream.splitlines() if owner_line_key(line) not in removed
    ]
    known = original.union(map(owner_line_key, retained))
    retained.extend(line for line in generated if owner_line_key(line) not in known)
    return "".join(f"{line}\n" for line in retained)


def _discard_message(_message: str) -> None:
    return


@dataclass(frozen=True)
class WorkspacePublication:
    """Whether publication created commits on either owning branch."""

    index_committed: bool
    source_committed: bool


class GitBranchPublisher(GitCommandRunner):
    """Synchronize, commit, and push one branch-owned set of paths."""

    def synchronize(self) -> None:
        """Refresh source state before comparing or replacing a daily artifact."""

        self._run(("pull", "--ff-only", "--no-autostash"), required=True)

    def _synchronize_source(self) -> None:
        """Fast-forward with overlapping generated edits temporarily set aside."""

        self._run(("fetch", "origin"), required=True)
        changed = self._run(
            (
                "diff",
                "--name-only",
                "--no-renames",
                "HEAD",
                "@{upstream}",
                "--",
                *_SOURCE_PATHS,
            ),
            required=True,
        ).stdout.splitlines()
        edits: dict[str, tuple[str, str]] = {}
        for name in changed:
            path = self.path / name
            if not path.is_file():
                continue
            base = self._run(("show", f"HEAD:{name}"))
            local = path.read_text(encoding="utf-8")
            if base.returncode or local != base.stdout:
                edits[name] = (base.stdout, local)

        try:
            for name in edits:
                if self._run(("ls-files", "--error-unmatch", "--", name)).returncode:
                    (self.path / name).unlink()
                else:
                    self._run(
                        ("restore", "--staged", "--worktree", "--", name), required=True
                    )
            self._run(
                ("merge", "--ff-only", "--no-autostash", "@{upstream}"), required=True
            )
        except WorkspaceError, OSError:
            for name, (_, local) in edits.items():
                with atomic_text_output(self.path / name) as output:
                    output.write(local)
            raise

        for name, (original, local) in edits.items():
            path = self.path / name
            content = local
            if name != "README.md":
                upstream = path.read_text(encoding="utf-8") if path.exists() else ""
                content = _reconcile_list(original, local, upstream)
            with atomic_text_output(path) as output:
                output.write(content)

    def require_unstaged_index(self) -> None:
        """Reject unrelated staged changes before publishing a managed artifact."""

        result = self._run(("diff", "--cached", "--quiet", "--exit-code"))
        if result.returncode == 1:
            raise WorkspaceError("daily activity requires an unstaged Git index")
        if result.returncode != 0:
            self._raise_command_error(("diff", "--cached"), result)

    def require_published_head(self) -> None:
        """Prevent a daily report from carrying unrelated or unpushed commits."""

        revisions = self._run(("rev-parse", "HEAD", "@{upstream}"), required=True)
        if len(set(revisions.stdout.splitlines())) != 1:
            raise WorkspaceError(
                "daily activity requires a fully published source checkout"
            )

    def publish(
        self,
        branch: str,
        message: str,
        *,
        pathspecs: Sequence[str] | None = None,
        synchronize: bool = False,
    ) -> bool:
        """Publish staged branch paths and return whether a commit was created."""

        if not message:
            raise WorkspaceError("Git commit message is required")
        current = self._run(
            ("branch", "--show-current"),
            required=True,
        ).stdout.strip()
        if current != branch:
            raise WorkspaceError(
                f"worktree is on branch {current or '<detached>'}, expected {branch}"
            )

        if synchronize:
            self._synchronize_source()
        add_arguments = (
            ("add", "--all", "--", ".")
            if pathspecs is None
            else ("add", "--all", "--", *pathspecs)
        )
        self._run(add_arguments, required=True)
        changed = self._run(("diff", "--cached", "--quiet", "--exit-code"))
        if changed.returncode == 0:
            return False
        if changed.returncode != 1:
            self._raise_command_error(
                ("diff", "--cached"),
                changed,
            )

        self._run(
            ("commit", "-m", message),
            required=True,
        )
        self._run(
            (
                "push",
                "--set-upstream",
                "origin",
                f"refs/heads/{branch}:refs/heads/{branch}",
            ),
            required=True,
        )
        return True


class UpdateWorkspacePublisher:  # pylint: disable=too-few-public-methods
    """Commit and push one completed update without mixing branch ownership."""

    def __init__(
        self,
        root: Path | GitSourceRepository,
        *,
        progress: MessageSink | None = None,
        commit_message: str | None = None,
    ) -> None:
        self.repository = (
            root if isinstance(root, GitSourceRepository) else GitSourceRepository(root)
        )
        self.root = self.repository.path.resolve()
        self.progress = progress or _discard_message
        self.commit_message = commit_message or datetime.now(UTC).date().isoformat()

    def publish(
        self,
        index_branch: str,
        index_dir: Path,
        state_file: Path,
    ) -> WorkspacePublication:
        """Publish index state first, then the source branch's generated files."""

        index_dir = index_dir.resolve()
        state_file = state_file.resolve()
        if index_dir == self.root or not index_dir.is_relative_to(self.root):
            raise WorkspaceError(
                f"index worktree must be inside repository root: {index_dir}"
            )
        if not self.repository.is_worktree():
            raise WorkspaceError(
                f"source repository is not a Git worktree: {self.root}"
            )
        if not state_file.is_file():
            raise WorkspaceError(f"runtime state file is missing: {state_file}")

        index_repository = GitIndexRepository(
            index_dir,
            environment=self.repository.command_environment,
            redacted_values=self.repository.redacted_values,
        )
        if not index_repository.is_worktree():
            raise WorkspaceError(f"index repository is not a Git worktree: {index_dir}")
        if index_repository.current_branch() != index_branch:
            raise WorkspaceError(
                f"index worktree is not on expected branch {index_branch}"
            )

        self._copy_state(state_file, index_dir / ".env")
        index_committed = GitBranchPublisher(
            index_dir,
            environment=self.repository.command_environment,
            redacted_values=self.repository.redacted_values,
        ).publish(
            index_branch,
            self.commit_message,
        )
        self._report_publication(index_committed, "index", index_branch)
        if index_committed:
            self._remove_published_backup(index_dir)

        source_branch = self.repository.current_branch()
        if not source_branch:
            raise WorkspaceError("source worktree is detached during publication")
        source_committed = GitBranchPublisher(
            self.root,
            environment=self.repository.command_environment,
            redacted_values=self.repository.redacted_values,
        ).publish(
            source_branch,
            self.commit_message,
            pathspecs=(":(top,glob)*.txt", "README.md"),
            synchronize=True,
        )
        self._report_publication(source_committed, "source", source_branch)
        return WorkspacePublication(index_committed, source_committed)

    @staticmethod
    def _copy_state(source: Path, destination: Path) -> None:
        content = source.read_text(encoding="utf-8")
        with atomic_text_output(destination) as output:
            output.write(content)

    def _report_publication(self, committed: bool, label: str, branch: str) -> None:
        if not committed:
            self.progress(f"No {label} changes to commit")
        else:
            self.progress(f"Published {label} branch {branch}")

    def _remove_published_backup(self, index_dir: Path) -> None:
        backup = index_dir.with_name(f"{index_dir.name}.bak")
        if backup in self.repository.registered_worktree_paths():
            self.repository.remove_worktree(backup)


def published_run_status(run_status: int) -> ExitStatus:
    """Map a finalized run to the status consumed by release publication."""

    if run_status in (ExitStatus.SUCCESS, ExitStatus.GRACEFUL_STOP):
        return ExitStatus.SUCCESS
    return ExitStatus.NON_FATAL
