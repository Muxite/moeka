"""Resolved-path floor for the file tools.

A small set of paths that the file tools (read_file, write_file, edit_file,
apply_patch, list_dir, find_files, grep, image-generation reference images)
must never read or write, whatever ``restrict_to_workspace`` or the
``extra_*_allowed_*`` lists say. The check runs on the path *after*
``Path.resolve()``, so a symlink into a protected location is denied too.

This is an application-level guard on the file tools only. It does not stop
``exec``: a shell command can still reach these paths (see the exec caveat in
docs/core-map/02-tools.md). Real containment needs OS isolation.

Several instances on one machine (spec 005): every ``keys.env`` (any directory), the
``.env`` directly inside an instance root, every OTHER instance's root and its
``<root>-sessions`` sibling are denied for read and write; the lock, PID and socket
files of the own instance are write-denied. This still covers the file tools only:
``exec`` can reach all of these, so real separation between instances needs separate
UIDs, the bwrap sandbox, or containers (docs/multiple-instances.md).

Capability trust (spec 012 FR-008): every file named ``CERT.json`` or ``revoked.jsonl``
and everything inside a trust dir (the package's ``nanobot/capabilities/trust/`` plus
the configured ``capabilities.trust_dirs``) are write-denied. Stated limit: an agent with
unrestricted exec can still write them; the real protection for the trust root is the
OS boundary (owned by another uid). This only prevents writes through the file tools.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from nanobot.security.workspace_policy import WORKSPACE_BOUNDARY_NOTE, WorkspaceBoundaryError

if TYPE_CHECKING:
    from nanobot.kernel.env import Paths

PROTECTED_MARKER = "protected internal path (not configurable)"

# Per-process secrets under /proc. ``/proc/self`` and ``/proc/thread-self``
# resolve to ``/proc/<pid>`` and ``/proc/<pid>/task/<tid>``, so the pattern
# matches the resolved form (and the literal form, which is checked too).
# /proc/cpuinfo, /proc/meminfo, /proc/<pid>/status and /proc/<pid>/cmdline
# stay readable.
_PROC_SECRET_RE = re.compile(
    r"^/proc/(?:[^/]+/task/)?[^/]+/(?:environ|mem|maps|root|cwd|exe)(?:/|$)"
)

# READ and WRITE denied: these subdirectories of the instance data dir
# (``get_config_path().parent``). ``sessions`` is the JSONL session store's
# default root (``get_runtime_subdir("sessions")``); the SQLite sessions root
# (``default_sessions_root``) is added per workspace in ``_protected_roots``.
PROTECTED_READ: tuple[str, ...] = ("auth", "plugin-data", "sessions")

# WRITE only denied: the instance config file itself (``get_config_path()``,
# plus its resolved symlink target). Reading stays allowed: the model may
# inspect non-secret config (secrets are ``${VAR}`` references, not values).
# The loader's atomic write uses a random ``.config.json.<uuid>.tmp`` name that
# exists only inside ``save_config``; no ``.bak`` is ever created, so there are
# no sibling names to protect. Code-level writers (``save_config``, the CLI)
# do not go through the file tools and are unaffected.
#
# WRITE only denied: internal-state files, matched by their last two path
# components in any workspace (so an unrestricted tool cannot overwrite a
# different workspace's history either). Reading them stays allowed.
PROTECTED_WRITE: tuple[tuple[str, str], ...] = (
    ("memory", "history.jsonl"),
    ("memory", ".dream_cursor"),
    (".nanobot", "workspace-id"),
)

# READ and WRITE denied wherever they are: secrets files by their last component.
PROTECTED_BASENAMES: frozenset[str] = frozenset({"keys.env"})

# READ and WRITE denied wherever they are (spec 015): dotenv files hold project secrets.
# Templates stay readable so an agent can still see which variables a project expects.
DOTENV_TEMPLATE_SUFFIXES: tuple[str, ...] = (".example", ".sample", ".template", ".dist")


def is_dotenv_name(name: str) -> bool:
    """True for ``.env`` and ``.env.<anything>`` except template files like ``.env.example``."""
    if name == ".env":
        return True
    return name.startswith(".env.") and not name.endswith(DOTENV_TEMPLATE_SUFFIXES)


# WRITE denied wherever they are (spec 012 FR-008): capability certificates and
# revocation lists. Reading stays allowed.
TRUST_WRITE_BASENAMES: frozenset[str] = frozenset({"CERT.json", "revoked.jsonl"})

# WRITE denied directly inside an instance root / state dir (spec 005 FR-040): the
# instance lock and holder record, the gateway PID file and lock, and the run dir
# (WebSocket socket). Reading stays allowed.
INSTANCE_WRITE_PROTECTED: tuple[str, ...] = (
    ".instance.lock", ".instance.json", "moeka.pid", "gateway.lock", "run",
    "SOUL.md", "AGENTS.md", ".personality", ".nanobot", ".moeka-transfer",
    ".boot-guard.json", "revert-state.json",
)


def source_root() -> Path | None:
    """The tree this process runs from (the repo checkout, or site-packages), resolved."""
    try:
        import nanobot

        return Path(nanobot.__file__).resolve().parents[1]
    except (OSError, IndexError, AttributeError):
        return None


def source_write_reason(path: Path) -> str | None:
    """Denial text when *path* is inside the running source tree (spec 015), else ``None``.

    Writes to moeka's own code go through the owner's revert system, never the file tools.
    """
    root = source_root()
    if root is None:
        return None
    for candidate in (Path(os.path.abspath(Path(path).expanduser())), _safe_resolve(Path(path))):
        if candidate is not None and _is_within(candidate, root):
            return (
                f"Path {path} is inside moeka's own source tree; writing it is a "
                f"{PROTECTED_MARKER} for the file tools" + WORKSPACE_BOUNDARY_NOTE
            )
    return None


def builtin_trust_dir() -> Path:
    """The package's capability trust dir (``nanobot/capabilities/trust/``)."""
    return Path(__file__).resolve().parent.parent / "capabilities" / "trust"


def _trust_roots(trust_dirs: Sequence[Path | str]) -> list[Path]:
    """The package trust dir plus *trust_dirs*, each as given (absolute) and resolved."""
    roots: list[Path] = []
    for item in (builtin_trust_dir(), *trust_dirs):
        raw = Path(str(item)).expanduser()
        for candidate in (Path(os.path.abspath(raw)), _safe_resolve(raw)):
            if candidate is not None and candidate not in roots:
                roots.append(candidate)
    return roots


def configured_trust_dirs(env: object | None) -> list[Path]:
    """``capabilities.trust_dirs`` from a host env's config (``[]`` when unavailable)."""
    if env is None:
        return []
    try:
        section = env.config.section("capabilities") or {}  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - the package trust dir is still protected
        return []
    dirs = cast("dict[str, Any]", section).get("trust_dirs") if isinstance(section, dict) else None
    if not isinstance(dirs, (list, tuple)):
        return []
    return [
        Path(str(item)).expanduser()
        for item in cast("list[Any] | tuple[Any, ...]", dirs)
        if str(item).strip()
    ]


class ProtectedPathError(WorkspaceBoundaryError):
    """Raised when a file tool targets a protected internal path."""


def _safe_resolve(path: Path) -> Path | None:
    try:
        return path.expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return None


def _is_within(path: Path, root: Path) -> bool:
    return path == root or path.is_relative_to(root)


DataDirs = Path | Sequence[Path] | None


def _protected_roots(data_dir: DataDirs, workspace: Path | None) -> list[Path]:
    from nanobot.session.sqlite_store import default_sessions_root

    if data_dir is None:
        bases: Sequence[Path] = ()
    elif isinstance(data_dir, Path):
        bases = (data_dir,)
    else:
        bases = data_dir
    resolved_bases: list[Path] = []
    for base in bases:
        resolved = _safe_resolve(base)
        if resolved is not None and resolved not in resolved_bases:
            resolved_bases.append(resolved)

    roots: list[Path] = []
    for resolved_data in resolved_bases:
        roots.extend(resolved_data / name for name in PROTECTED_READ)
        # The usage ledger: an agent that can rewrite it can forge what its own calls cost.
        roots.extend(resolved_data / name for name in _usage_store_filenames())
        roots.append(default_sessions_root(resolved_data))
        roots.append(resolved_data.parent / f"{resolved_data.name}-sessions")
    resolved_ws = _safe_resolve(workspace) if workspace is not None else None
    if resolved_ws is not None and resolved_ws not in resolved_bases:
        roots.append(default_sessions_root(resolved_ws))
        roots.append(resolved_ws.parent / f"{resolved_ws.name}-sessions")
    if resolved_ws is not None:
        # Legacy hosts without Paths: the workspace is the state home, which holds the
        # host-owned kernel state files (plugin registry, fact store).
        roots.extend(resolved_ws / name for name in _kernel_state_filenames())
        # Certified transfer staging, owner approvals, backups and rollback records are
        # host-managed promotion state; workspace file tools must not alter them.
        roots.append(resolved_ws / ".moeka-transfer")
    return roots


def _usage_store_filenames() -> tuple[str, ...]:
    """The usage database (``<data_dir>/llm_usage.sqlite3``) and its SQLite sidecars."""
    from nanobot.llm_usage import USAGE_DB_FILENAME

    return tuple(USAGE_DB_FILENAME + suffix for suffix in ("", "-wal", "-shm", "-journal"))


def _kernel_state_filenames() -> tuple[str, ...]:
    """Host-owned kernel state files kept directly in ``state_dir``.

    The kernel plugin registry, and the fact store and artifact store databases
    with their SQLite sidecars (``-wal``/``-shm``/``-journal``).
    """
    from nanobot.kernel.artifacts import ARTIFACTS_DB_FILENAME
    from nanobot.kernel.facts import FACTS_DB_FILENAME
    from nanobot.kernel.registry import REGISTRY_FILENAME

    return (
        REGISTRY_FILENAME,
        *(
            db + suffix
            for db in (FACTS_DB_FILENAME, ARTIFACTS_DB_FILENAME)
            for suffix in ("", "-wal", "-shm", "-journal")
        ),
    )


def _match(
    candidate: Path,
    *,
    write: bool,
    roots: list[Path],
    config_files: Sequence[Path] = (),
    write_roots: Sequence[Path] = (),
) -> bool:
    posix = candidate.as_posix()
    if _PROC_SECRET_RE.match(posix):
        return True
    if candidate.name in PROTECTED_BASENAMES or is_dotenv_name(candidate.name):
        return True
    if any(_is_within(candidate, root) for root in roots):
        return True
    if write and tuple(candidate.parts[-2:]) in PROTECTED_WRITE:
        return True
    if write and candidate.name in TRUST_WRITE_BASENAMES:
        return True
    if write and candidate in config_files:
        return True
    if write and any(_is_within(candidate, root) for root in write_roots):
        return True
    return False


def _contains_own(root: Path, workspace: Path | None) -> bool:
    if workspace is None:
        return False
    own = _safe_resolve(Path(workspace))
    if own is None:
        return False
    for candidate in (Path(os.path.abspath(Path(root).expanduser())), _safe_resolve(Path(root))):
        if candidate is not None and _is_within(own, candidate):
            return True
    return False


def _instance_roots_extras(
    own_roots: Sequence[Path], other_roots: Sequence[Path],
) -> tuple[list[Path], list[Path]]:
    """``(read+write roots, write-only roots)`` for the instance-aware floor (spec 005).

    *own_roots* are this instance's root-like directories (state dir, data dir, the flat
    layout's workspace): their ``.env`` is denied, their lock/PID/run files write-denied.
    *other_roots* are other instances' roots: each root and its ``-sessions`` sibling are
    denied entirely.
    """
    from nanobot.session.sqlite_store import default_sessions_root

    deny: list[Path] = []
    write_only: list[Path] = []
    for root in own_roots:
        resolved = _safe_resolve(root)
        if resolved is None:
            continue
        deny.append(resolved / ".env")
        write_only.extend(resolved / name for name in INSTANCE_WRITE_PROTECTED)
    for root in other_roots:
        for candidate in (Path(root), _safe_resolve(Path(root))):
            if candidate is None:
                continue
            candidate = Path(os.path.abspath(candidate))
            for item in (candidate, default_sessions_root(candidate), candidate.parent / f"{candidate.name}-sessions"):
                if item not in deny:
                    deny.append(item)
    return deny, write_only


class ProtectedFloor:
    """Precomputed floor for one (data dir, workspace) pair; cheap per path."""

    def __init__(
        self,
        *,
        data_dir: DataDirs,
        workspace: Path | None,
        config_files: Sequence[Path] = (),
        other_instance_roots: Sequence[Path] = (),
        instance_roots: Sequence[Path] | None = None,
        trust_dirs: Sequence[Path | str] = (),
    ) -> None:
        """*other_instance_roots*: other instances' roots, denied with their sessions
        siblings (hosts pass them; the kernel never discovers). *instance_roots*: this
        instance's root-like dirs (default: the data dirs and *workspace*).
        *trust_dirs*: configured capability trust dirs, write-denied with the package's
        own trust dir (spec 012 FR-008)."""
        self._roots = _protected_roots(data_dir, workspace)
        if instance_roots is None:
            if data_dir is None:
                bases: list[Path] = []
            elif isinstance(data_dir, Path):
                bases = [data_dir]
            else:
                bases = list(data_dir)
            instance_roots = [*bases, *([workspace] if workspace is not None else [])]
        # "Other" means a root that neither equals nor contains the agent's own work dir:
        # a host passing every discovered root never locks the agent out of its own.
        others = [
            root for root in other_instance_roots
            if not _contains_own(root, workspace)
        ]
        deny, write_only = _instance_roots_extras(instance_roots, others)
        for root in deny:
            if root not in self._roots:
                self._roots.append(root)
        write_only.extend(_trust_roots(trust_dirs))
        self._write_roots: list[Path] = list(dict.fromkeys(write_only))
        self._config_files: list[Path] = []
        for cfg in config_files:
            resolved = _safe_resolve(cfg)
            for candidate in (Path(os.path.abspath(cfg.expanduser())), resolved):
                if candidate is not None and candidate not in self._config_files:
                    self._config_files.append(candidate)

    @classmethod
    def from_paths(
        cls,
        paths: Paths,
        *,
        extra_data_dirs: Sequence[Path] = (),
        config_files: Sequence[Path] = (),
        other_instance_roots: Sequence[Path] = (),
        trust_dirs: Sequence[Path | str] = (),
    ) -> ProtectedFloor:
        """Floor for a host's ``Paths`` (the agent's file tools run in ``work_dir``).

        Covers ``auth/``, ``plugin-data/`` and ``sessions/`` under ``data_dir``, the
        ``sessions_root``, and the workspace-internal write-only files. When
        ``work_dir`` and ``state_dir`` are separated, all of ``state_dir`` is
        denied. In the legacy flat layout ``state_dir`` is the workspace, so only
        the named subtrees are protected there, plus the host-owned kernel state
        files (plugin registry ``nanobot.kernel.registry.REGISTRY_FILENAME``, fact store
        ``nanobot.kernel.facts.FACTS_DB_FILENAME`` and its sidecars) in either layout. *extra_data_dirs*/*config_files*
        carry the legacy ambient roots (``default_data_dirs()``/``default_config_files()``).
        """
        bases: list[Path] = [paths.data_dir, *extra_data_dirs]
        # The instance's own root-like dirs: the state dir and data dirs, plus the work
        # dir in the flat layout (where it is the instance root).
        own: list[Path] = [paths.state_dir, *bases]
        if paths.overlaps:
            own.append(paths.work_dir)
        floor = cls(
            data_dir=bases, workspace=paths.work_dir, config_files=config_files,
            other_instance_roots=other_instance_roots, instance_roots=own,
            trust_dirs=trust_dirs,
        )
        extra = [paths.sessions_root]
        extra.extend(paths.state_dir / name for name in _kernel_state_filenames())
        if not paths.overlaps:
            extra.append(paths.state_dir)
        for root in extra:
            resolved = _safe_resolve(root)
            if resolved is not None and resolved not in floor._roots:
                floor._roots.append(resolved)
        return floor

    def matches(self, path: Path, *, write: bool, resolve: bool = True) -> bool:
        """True when *path* (as given, and after ``resolve()``) is protected."""
        try:
            logical = Path(os.path.abspath(Path(path).expanduser()))
        except (OSError, ValueError):
            logical = None
        if logical is not None and _match(
            logical, write=write, roots=self._roots, config_files=self._config_files,
            write_roots=self._write_roots,
        ):
            return True
        if not resolve:
            return False
        resolved = _safe_resolve(Path(path))
        return resolved is not None and _match(
            resolved, write=write, roots=self._roots, config_files=self._config_files,
            write_roots=self._write_roots,
        )

    def reason(self, path: Path, *, write: bool) -> str | None:
        if not self.matches(path, write=write):
            return None
        verb = "writing" if write else "reading"
        return (
            f"Path {path} is a {PROTECTED_MARKER}; {verb} it through the file "
            "tools is always denied" + WORKSPACE_BOUNDARY_NOTE
        )


def protected_reason(
    path: Path,
    *,
    write: bool,
    data_dir: DataDirs,
    workspace: Path | None,
) -> str | None:
    """Return a denial message if *path* is protected, else ``None``.

    *path* is checked both as given (made absolute, not following symlinks)
    and after ``resolve()``; either one matching denies. The message always
    contains ``PROTECTED_MARKER``.
    """
    return ProtectedFloor(data_dir=data_dir, workspace=workspace).reason(path, write=write)


def default_data_dirs() -> list[Path]:
    """The instance data dir(s), computed without creating anything.

    Two conventions coexist when ``config.json`` is a symlink: ``get_data_dir()``
    (auth stores, sessions) uses the directory holding the LINK, while
    ``_plugin_data_dir`` (plugin-data) uses the directory holding the resolved
    TARGET. Both are returned (deduplicated) so the floor covers either.
    """
    try:
        from nanobot.kernel.legacy import legacy_config_path

        config = legacy_config_path().expanduser()
    except Exception:
        return []
    link_base = _safe_resolve(config.parent)  # get_data_dir() convention
    target = _safe_resolve(config)
    target_base = target.parent if target is not None else None  # plugin-data convention
    dirs: list[Path] = []
    for base in (link_base, target_base):
        if base is not None and base not in dirs:
            dirs.append(base)
    return dirs


def default_config_files() -> list[Path]:
    """The configured config file path and its resolved symlink target.

    Computed without creating anything; empty when the path cannot be read.
    """
    try:
        from nanobot.kernel.legacy import legacy_config_path

        config = legacy_config_path().expanduser()
    except Exception:
        return []
    files = [Path(os.path.abspath(config))]
    target = _safe_resolve(config)
    if target is not None and target not in files:
        files.append(target)
    return files


def default_other_instance_roots(
    workspace: Path | None, data_dirs: DataDirs = None,
) -> list[Path]:
    """Legacy hosts: the other discovered instances (``$HOME`` + registry), never raising.

    "Other" means a root that neither equals nor contains the agent's own work dir
    (*workspace*, else the first data dir).
    """
    own = workspace
    if own is None:
        if isinstance(data_dirs, Path):
            own = data_dirs
        elif data_dirs:
            own = list(data_dirs)[0]
    try:
        from nanobot.kernel.legacy import legacy_other_instance_roots

        return legacy_other_instance_roots(own)
    except Exception:  # noqa: BLE001 - the floor never fails open on discovery errors
        return []


def check_protected(
    path: Path,
    *,
    write: bool,
    workspace: Path | None,
    data_dir: DataDirs = None,
) -> None:
    """Raise ``ProtectedPathError`` when *path* is protected.

    With ``data_dir=None`` the default data dirs and the default config files
    (``get_config_path()``) are used. When an explicit *data_dir* is passed the
    config files are skipped: only the given data dirs and *workspace* are checked.
    """
    legacy = data_dir is None
    data_dirs = default_data_dirs() if legacy else data_dir
    reason = ProtectedFloor(
        data_dir=data_dirs,
        workspace=workspace,
        config_files=default_config_files() if legacy else (),
        other_instance_roots=default_other_instance_roots(workspace, data_dirs) if legacy else (),
    ).reason(path, write=write)
    if reason is not None:
        raise ProtectedPathError(reason)
