"""Shell execution tool."""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any, Protocol, cast
from urllib.parse import unquote

from loguru import logger
from pydantic import Field

from nanobot.agent.tools.base import Tool, ToolResult, capability_request, tool_parameters
from nanobot.agent.tools.context import ToolContext, current_request_session_key
from nanobot.agent.tools.exec_session import (
    DEFAULT_EXEC_SESSION_MANAGER,
    DEFAULT_MAX_OUTPUT_CHARS,
    DEFAULT_YIELD_MS,
    MAX_OUTPUT_CHARS,
    MAX_YIELD_MS,
    ExecSessionManager,
    clamp_session_int,
    format_session_poll,
)
from nanobot.agent.tools.sandbox import SANDBOX_BACKENDS, expand_vars, wrap_command
from nanobot.agent.tools.schema import (
    BooleanSchema,
    IntegerSchema,
    StringSchema,
    tool_parameters_schema,
)
from nanobot.config_base import Base
from nanobot.security.workspace_access import current_scope_allows_loopback, current_tool_workspace
from nanobot.security.workspace_policy import is_path_within

if TYPE_CHECKING:
    from nanobot.kernel.env import CoreEnvironment
    from nanobot.kernel.policy import CapabilityRequest

_IS_WINDOWS = sys.platform == "win32"
_PROCESS_TREE_OWNER_ATTR = "_nanobot_process_tree_owner"


def _legacy_media_dir() -> Path:
    """Legacy media root (env-less fallback), via the ambient adapter (I1)."""
    from nanobot.kernel.legacy import legacy_media_dir

    return legacy_media_dir()


class _ProcessTreeOwner(Protocol):
    creation_flags: int

    def assign_and_resume(self, pid: int) -> None: ...

    def release(self) -> None: ...

    def terminate(self) -> None: ...


def _reap_pid(pid: int) -> None:
    """Best-effort ``waitpid`` to reap a child and prevent zombies.

    Call this after killing or after normal completion of any subprocess
    as a safety net — asyncio's child-watcher *should* have reaped it,
    but in containers / edge-cases it sometimes doesn't.

    Uses ``os`` capability checks rather than ``_IS_WINDOWS`` so this is
    safe when tests patch the platform flag while still running on Windows
    (``os.waitpid`` / ``os.WNOHANG`` do not exist there).
    """
    waitpid = getattr(os, "waitpid", None)
    wnohang = getattr(os, "WNOHANG", None)
    if waitpid is None or wnohang is None:
        return
    try:
        waitpid(pid, wnohang)
    except (ProcessLookupError, ChildProcessError):
        # Already reaped, or not our child — both are fine.
        pass
    except OSError as exc:
        logger.debug("_reap_pid({}): {}", pid, exc)


def _utf8_safe_end(buf: bytes) -> int:
    """Length of *buf* without a trailing incomplete UTF-8 sequence."""
    end = len(buf)
    i = end
    while i > 0 and end - i < 3 and (buf[i - 1] & 0xC0) == 0x80:
        i -= 1
    if i > 0 and buf[i - 1] >= 0xC0:
        lead = buf[i - 1]
        need = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
        if end - (i - 1) < need:
            return i - 1
    return end


def _utf8_safe_start(buf: bytes) -> int:
    """Offset of the first byte of *buf* that is not a stray continuation byte."""
    start = 0
    while start < min(3, len(buf)) and (buf[start] & 0xC0) == 0x80:
        start += 1
    return start


class _BoundedCapture:
    """Byte-capped capture of one output stream of a one-shot exec.

    Keeps the first ``cap // 2`` and the last ``cap - cap // 2`` bytes and only
    counts what falls in between, so a command printing gigabytes costs at most
    ``cap`` bytes of memory. The caller keeps draining the pipe past the cap
    (the child never blocks on a full pipe and exits normally with its real
    exit code); the timeout still bounds how long that can take.
    """

    def __init__(self, cap: int) -> None:
        self._head_cap = cap // 2
        self._tail_cap = cap - self._head_cap
        self._head = bytearray()
        self._tail: deque[bytes] = deque()
        self._tail_len = 0
        self.total = 0

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        room = self._head_cap - len(self._head)
        if room > 0:
            self._head += chunk[:room]
            chunk = chunk[room:]
            if not chunk:
                return
        self._tail.append(chunk)
        self._tail_len += len(chunk)
        # Drop whole chunks that are entirely older than the tail window.
        while self._tail and self._tail_len - len(self._tail[0]) >= self._tail_cap:
            self._tail_len -= len(self._tail.popleft())

    def decode(self) -> tuple[str, int]:
        """Return (decoded text, number of bytes discarded in the middle)."""
        head = bytes(self._head)
        tail = b"".join(self._tail)
        if len(tail) > self._tail_cap:
            tail = tail[-self._tail_cap:]
        discarded = self.total - len(head) - len(tail)
        if discarded == 0:
            # Under the cap: exactly the bytes communicate() would have
            # returned, decoded exactly as before.
            return (head + tail).decode("utf-8", errors="replace"), 0
        # Cut both sides of the gap on UTF-8 character boundaries so the seam
        # does not produce replacement characters.
        end = _utf8_safe_end(head)
        start = _utf8_safe_start(tail)
        discarded += (len(head) - end) + start
        text = head[:end].decode("utf-8", errors="replace") + tail[start:].decode(
            "utf-8", errors="replace"
        )
        return text, discarded


# Policy note appended to recoverable workspace-boundary guard errors.
# It is an application-level path check on the command text, not OS-level
# isolation (that is the sandbox's job), so the wording must not claim more.
_WORKSPACE_BOUNDARY_NOTE = (
    "\n\nNote: this is a policy decision, not a transient failure. The "
    "restrict_to_workspace setting is enforced by an application-level path "
    "check, not OS-level isolation. Do NOT retry with shell tricks (symlinks, "
    "base64 piping, alternative tools, working_dir overrides). If the user "
    "genuinely needs this resource, tell them you cannot reach it under the "
    "current restrict_to_workspace policy and ask how to proceed."
)


class ExecToolConfig(Base):
    """Shell exec tool configuration."""
    enable: bool = True
    timeout: int = Field(default=60, ge=0)  # Hard timeout (s); 0 = no limit. Not capped by the per-call max.
    path_prepend: str = ""
    path_append: str = ""
    sandbox: str = ""
    sandbox_ro_binds: list[str] = Field(default_factory=list)
    sandbox_rw_binds: list[str] = Field(default_factory=list)
    allowed_env_keys: list[str] = Field(default_factory=list)
    allow_patterns: list[str] = Field(default_factory=list)
    deny_patterns: list[str] = Field(default_factory=list)
    # DANGEROUS (moeka deviation): allow sudo commands. When enabled, sudo
    # commands require an inline safety justification before execution.
    allow_sudo: bool = False


@dataclass(slots=True)
class _PreparedCommand:
    command: str
    cwd: str
    env: dict[str, str]
    timeout: int | None
    shell_program: str | None
    login: bool


@tool_parameters(
    tool_parameters_schema(
        command=StringSchema("The shell command to execute"),
        cmd=StringSchema("Compatibility alias for command"),
        working_dir=StringSchema("Optional working directory for the command"),
        workdir=StringSchema("Compatibility alias for working_dir"),
        timeout=IntegerSchema(
            description="Hard timeout in seconds (default 60, max 600).",
            minimum=1,
            maximum=600,
        ),
        shell=StringSchema(
            (
                "Shell override; omit for PowerShell, or pass 'cmd' for cmd.exe."
                if _IS_WINDOWS
                else "Shell override; omit for bash, or pass 'sh' or 'zsh'."
            ),
            nullable=True,
        ),
        login=BooleanSchema(
            description="Run bash/zsh as a login shell.",
            default=False,
            nullable=True,
        ),
        yield_time_ms=IntegerSchema(
            description="Return after this many milliseconds if still running; omit to wait for exit.",
            minimum=0,
            maximum=MAX_YIELD_MS,
            nullable=True,
        ),
        max_output_chars=IntegerSchema(
            description="Session output limit in characters (default 10000, max 50000).",
            minimum=1000,
            maximum=MAX_OUTPUT_CHARS,
            nullable=True,
        ),
        max_output_tokens=IntegerSchema(
            description="Compatibility alias for max_output_chars.",
            minimum=1000,
            maximum=MAX_OUTPUT_CHARS,
            nullable=True,
        ),
    )
)
class ExecTool(Tool):
    """Tool to execute shell commands."""
    _scopes = {"core", "subagent"}

    config_key = "exec"
    io = {"effects": ["exec"]}  # spec 011 FR-014

    @classmethod
    def config_cls(cls):
        return ExecToolConfig

    @classmethod
    def enabled(cls, ctx: ToolContext) -> bool:
        return ctx.config.exec.enable

    @classmethod
    def create(cls, ctx: ToolContext) -> Tool:
        cfg = ctx.config.exec
        return cls(
            working_dir=ctx.workspace,
            timeout=cfg.timeout,
            restrict_to_workspace=ctx.config.restrict_to_workspace,
            webui_allow_local_service_access=ctx.config.webui_allow_local_service_access,
            sandbox=cfg.sandbox,
            path_prepend=cfg.path_prepend,
            path_append=cfg.path_append,
            # One grant list for file tools and the shell sandbox (spec 015): file roots become
            # the bwrap read-only / read-write binds, so a read root is read-only in the shell too.
            sandbox_ro_binds=[*cfg.sandbox_ro_binds, *ctx.config.file.read_roots],
            sandbox_rw_binds=[*cfg.sandbox_rw_binds, *ctx.config.file.write_roots],
            allowed_env_keys=cfg.allowed_env_keys,
            allow_patterns=cfg.allow_patterns,
            deny_patterns=cfg.deny_patterns,
            allow_sudo=cfg.allow_sudo,
            session_manager=ctx.exec_session_manager,
            media_dir=ctx.env.paths.media_dir if ctx.env is not None else None,
            env=ctx.env,
        )

    _SUDO_PATTERN = re.compile(r"(?:^|\s|[;&|`(\n])\s*sudo\b", re.MULTILINE)

    # Always applied, never user-tunable: writes to these files corrupt
    # internal state (history.jsonl / .dream_cursor) and crash /dream (#2989).
    _INTERNAL_DENY_PATTERNS: list[str] = [
        r">>?\s*\S*(?:history\.jsonl|\.dream_cursor)",
        r"\btee\b[^|;&<>]*(?:history\.jsonl|\.dream_cursor)",
        r"\b(?:cp|mv)\b(?:\s+[^\s|;&<>]+)+\s+\S*(?:history\.jsonl|\.dream_cursor)",
        r"\bdd\b[^|;&<>]*\bof=\S*(?:history\.jsonl|\.dream_cursor)",
        r"\bsed\s+-i[^|;&<>]*(?:history\.jsonl|\.dream_cursor)",
        # The usage ledger: forging it would forge what the agent's own calls cost. A hint for
        # obvious command lines (any tool that names the file); the file floor and
        # ``kernel.usage.checkpoint()`` are the real defences.
        r"llm_usage\.sqlite3",
    ]

    # Fork bomb: a near-universal foot-gun that is never a legitimate command.
    _FORK_BOMB_PATTERN = r":\(\)\s*\{.*\};\s*:"

    # The non-removable floor: always applied, never exemptible by
    # allow_patterns, independent of the deny_patterns passed by config or the
    # constructor. Moeka is a server-management agent, so rm -rf, dd, mkfs and
    # shutdown are deliberately NOT here; user deny_patterns can only ADD to
    # the floor, they can never replace or shrink it.
    _FLOOR_DENY_PATTERNS: list[str] = _INTERNAL_DENY_PATTERNS + [_FORK_BOMB_PATTERN]

    def __init__(
        self,
        timeout: int = 60,
        working_dir: str | None = None,
        deny_patterns: list[str] | None = None,
        allow_patterns: list[str] | None = None,
        restrict_to_workspace: bool = False,
        webui_allow_local_service_access: bool = True,
        allow_local_preview_access: bool | None = None,
        sandbox: str = "",
        path_prepend: str = "",
        path_append: str = "",
        sandbox_ro_binds: list[str] | None = None,
        sandbox_rw_binds: list[str] | None = None,
        allowed_env_keys: list[str] | None = None,
        allow_sudo: bool = False,
        session_manager: ExecSessionManager | None = None,
        max_capture_bytes: int = 4 * 1024 * 1024,
        media_dir: Path | None = None,
        env: CoreEnvironment | None = None,
    ):
        self.timeout = timeout
        # Host env (R3): the child env is built from env.exec_base_env and
        # allowed_env_keys resolve via env.credentials (scope "exec"). ``None``
        # keeps the legacy behaviour: a copy of the process environment.
        self._env = env
        # Host media root (env.paths.media_dir); ``None`` = legacy media dir.
        self.media_dir = media_dir
        # Per-stream byte cap for one-shot output capture (see _BoundedCapture);
        # execute() never lets it drop below 4x the effective output limit.
        self.max_capture_bytes = max_capture_bytes
        self.working_dir = working_dir
        self.sandbox = sandbox
        self.allow_sudo = allow_sudo
        # Floor first, then caller-supplied patterns: patterns only add.
        self.deny_patterns = list(self._FLOOR_DENY_PATTERNS) + list(deny_patterns or [])
        self.allow_patterns = allow_patterns or []
        if self.allow_patterns:
            # Non-empty allow_patterns flips exec into whitelist-only mode —
            # easy to leave behind after a one-off task, so make it loud.
            logger.warning(
                "exec: whitelist-only mode active — tools.exec.allow_patterns has "
                "{} pattern(s); every non-matching command will be blocked",
                len(self.allow_patterns),
            )
        self.restrict_to_workspace = restrict_to_workspace
        if allow_local_preview_access is not None:
            webui_allow_local_service_access = allow_local_preview_access
        self.webui_allow_local_service_access = webui_allow_local_service_access
        self.path_prepend = path_prepend
        self.path_append = path_append
        bind_env: Mapping[str, str] = self._exec_base_env() if sandbox_ro_binds or sandbox_rw_binds else {}
        self.sandbox_ro_binds = self._normalize_bind_roots(sandbox_ro_binds, bind_env)
        self.sandbox_rw_binds = self._normalize_bind_roots(sandbox_rw_binds, bind_env)
        self.allowed_env_keys = allowed_env_keys or []
        self._session_manager = session_manager or DEFAULT_EXEC_SESSION_MANAGER

    @property
    def name(self) -> str:
        return "exec"

    _MAX_TIMEOUT = 600
    _MAX_OUTPUT = 10_000
    _READ_CHUNK = 64 * 1024

    # Kernel device files safe as stdio redirect targets (#3599).
    _BENIGN_DEVICE_PATHS: frozenset[str] = frozenset({
        "/dev/null",
        "/dev/zero",
        "/dev/full",
        "/dev/random",
        "/dev/urandom",
        "/dev/stdin",
        "/dev/stdout",
        "/dev/stderr",
        "/dev/tty",
    })

    @property
    def description(self) -> str:
        platform_note = (
            "On Windows, use PowerShell syntax by default; pass shell='cmd' "
            "only for cmd-specific commands. "
            if _IS_WINDOWS
            else "On Unix, commands run through bash by default; pass shell='sh' "
            "or shell='zsh' when needed. "
        )
        return (
            "Execute a shell command and return its output. "
            "Destructive operations (rm -rf, dd, mkfs, shutdown) are permitted by default — "
            "this is a server-management agent. "
            "sudo is gated by tools.exec.allow_sudo in config. "
            "A fork bomb and writes to nanobot internal state files "
            "(history.jsonl, .dream_cursor) are always blocked. "
            "Use this for tests, builds, package commands, git commands, and "
            "other process execution. Prefer read_file/find_files/grep for "
            "inspection and apply_patch/write_file/edit_file for file changes "
            "instead of cat, shell find/grep, echo, or sed. "
            "Use -y or --yes flags to avoid interactive prompts. "
            f"{platform_note}"
            "For long-running or interactive commands, pass yield_time_ms; "
            "if the command keeps running, exec returns a session_id; poll it, "
            "send input, or terminate it with exec_session. Output is truncated at "
            "10 000 chars; timeout defaults to 60s."
        )

    @property
    def exclusive(self) -> bool:
        return True

    _capability_names = frozenset({"exec.run"})

    def capabilities(self, params: dict[str, Any]) -> list[CapabilityRequest]:
        command = params.get("command") or params.get("cmd") or ""
        return [capability_request("exec.run", command)]

    @property
    def sandbox_active(self) -> bool:
        """True when commands really run inside a sandbox backend.

        - ``sandbox`` must name a backend ``wrap_command`` knows (``bwrap``/``seatbelt``).
        - Always False on Windows, where the sandbox is skipped and commands run bare.
        Strict mode (``nanobot.kernel.strict``) refuses exec unless this is True.
        """
        return bool(self.sandbox) and self.sandbox in SANDBOX_BACKENDS and not _IS_WINDOWS

    def _strict_refusal(self) -> str | None:
        """The strict-mode refusal when the env is strict and no sandbox is active."""
        from nanobot.kernel.strict import is_strict, strict_sandbox_message

        if is_strict(self._env) and not self.sandbox_active:
            return ToolResult.error(strict_sandbox_message(self.name))
        return None

    async def execute(
        self, command: str | None = None, cmd: str | None = None,
        working_dir: str | None = None, workdir: str | None = None,
        timeout: int | None = None, shell: str | None = None,
        login: bool | None = None, yield_time_ms: int | None = None,
        max_output_chars: int | None = None,
        max_output_tokens: int | None = None,
        **kwargs: Any,
    ) -> str:
        # Strict mode first: without a declared sandbox nothing reaches the guard.
        if (refusal := self._strict_refusal()) is not None:
            return refusal
        command = command or cmd
        working_dir = working_dir or workdir
        if not command:
            return ToolResult.error("Error: Missing command. Provide command or cmd.")
        if max_output_chars is None:
            max_output_chars = max_output_tokens

        prepared = self._prepare_command(command, working_dir, timeout, shell, login)
        if isinstance(prepared, str):
            return prepared

        if yield_time_ms is not None:
            return await self._execute_session(prepared, yield_time_ms, max_output_chars)

        process: asyncio.subprocess.Process | None = None
        try:
            process = await self._spawn(
                prepared.command,
                prepared.cwd,
                prepared.env,
                prepared.shell_program,
                prepared.login,
                process_tree=True,
            )

            max_len = clamp_session_int(max_output_chars, self._MAX_OUTPUT, 1000, MAX_OUTPUT_CHARS)
            capture_cap = max(self.max_capture_bytes, 4 * max_len)
            try:
                stdout, stderr = await asyncio.wait_for(
                    self._communicate_bounded(process, capture_cap),
                    timeout=prepared.timeout,
                )
            except asyncio.TimeoutError:
                await self._kill_process_tree(process)
                return ToolResult.error(f"Error: Command timed out after {prepared.timeout} seconds")
            except asyncio.CancelledError:
                await self._kill_process_tree(process)
                raise

            # Safety-net reap: asyncio *should* have reaped the child via
            # process.wait(), but in containers the child-watcher sometimes
            # misses it, leaving a zombie.
            _reap_pid(process.pid)

            output_parts: list[str] = []

            stdout_text, stdout_discarded = stdout.decode()
            stderr_text, stderr_discarded = stderr.decode()
            discarded = stdout_discarded + stderr_discarded

            if stdout_text:
                output_parts.append(stdout_text)

            if stderr_text.strip():
                output_parts.append(f"STDERR:\n{stderr_text}")

            output_parts.append(f"\nExit code: {process.returncode}")

            result = "\n".join(output_parts) if output_parts else "(no output)"

            capped_note = (
                f"... ({discarded:,} bytes discarded after the capture limit) ..."
                if discarded
                else ""
            )
            if len(result) > max_len:
                half = max_len // 2
                marker = f"\n\n... ({len(result) - max_len:,} chars truncated) ...\n"
                if capped_note:
                    marker += capped_note + "\n"
                result = result[:half] + marker + "\n" + result[-half:]
            elif capped_note:
                result += "\n\n" + capped_note

            self._release_process_tree(process)
            return result

        except Exception as e:
            # Kill and reap the child if it was spawned but an unexpected
            # error prevented the output capture from completing.
            if process is not None:
                await self._kill_process_tree(process)
            return ToolResult.error(f"Error executing command: {str(e)}")

    async def _communicate_bounded(
        self, process: asyncio.subprocess.Process, cap: int
    ) -> tuple[_BoundedCapture, _BoundedCapture]:
        """Like ``process.communicate()`` but with at most *cap* bytes kept per stream.

        stdout and stderr are read concurrently in ``_READ_CHUNK`` pieces until
        EOF. Past the cap the bytes are drained and discarded (counted, not
        stored), so the child keeps running to its natural exit and its real
        exit code is reported; the caller's timeout still bounds the drain.
        """
        stdout, stderr = _BoundedCapture(cap), _BoundedCapture(cap)

        async def _drain(stream: asyncio.StreamReader | None, sink: _BoundedCapture) -> None:
            if stream is None:
                return
            while chunk := await stream.read(self._READ_CHUNK):
                sink.feed(chunk)

        readers = [
            asyncio.ensure_future(_drain(process.stdout, stdout)),
            asyncio.ensure_future(_drain(process.stderr, stderr)),
        ]
        try:
            await asyncio.gather(*readers)
        finally:
            for reader in readers:
                reader.cancel()
        await process.wait()
        return stdout, stderr

    async def _execute_session(
        self,
        prepared: _PreparedCommand,
        yield_time_ms: int | None,
        max_output_chars: int | None,
    ) -> str:
        try:
            session_id, poll = await self._session_manager.start(
                command=prepared.command,
                cwd=prepared.cwd,
                env=prepared.env,
                timeout=prepared.timeout,
                shell_program=prepared.shell_program,
                login=prepared.login,
                yield_time_ms=clamp_session_int(yield_time_ms, DEFAULT_YIELD_MS, 0, MAX_YIELD_MS),
                owner_session_key=current_request_session_key(),
                input_guard=self.check_session_input,
                max_output_chars=clamp_session_int(
                    max_output_chars,
                    DEFAULT_MAX_OUTPUT_CHARS,
                    1000,
                    MAX_OUTPUT_CHARS,
                ),
            )
            result = format_session_poll(session_id, poll)
            return ToolResult.error(result) if poll.timed_out else result
        except Exception as exc:
            return ToolResult.error(f"Error executing command: {exc}")

    def _resolve_timeout(self, timeout: int | None) -> int | None:
        """Resolve the effective hard timeout in seconds (None = no limit).

        A per-call timeout supplied by the model stays capped at _MAX_TIMEOUT so
        the LLM cannot request unbounded execution. The config-level default
        (self.timeout) may exceed that cap, and 0 disables the limit entirely
        for trusted long-running tasks (#3595).
        """
        if timeout:
            return min(timeout, self._MAX_TIMEOUT)
        if self.timeout and self.timeout > 0:
            return self.timeout
        return None

    def _prepare_command(
        self,
        command: str,
        working_dir: str | None = None,
        timeout: int | None = None,
        shell: str | None = None,
        login: bool | None = None,
    ) -> _PreparedCommand | str:
        access = current_tool_workspace(
            self.working_dir,
            restrict_to_workspace=self.restrict_to_workspace,
            sandbox_restricts_workspace=bool(self.sandbox),
        )
        workspace_root = str(access.project_path) if access.project_path is not None else self.working_dir
        if working_dir:
            requested_dir = Path(working_dir).expanduser()
            cwd = str(
                requested_dir
                if requested_dir.is_absolute()
                else Path(workspace_root or os.getcwd()) / requested_dir
            )
        else:
            cwd = workspace_root or os.getcwd()
        # Prevent an LLM-supplied working_dir from escaping the configured
        # workspace when restrict_to_workspace is enabled (#2826). Without
        # this, a caller can pass working_dir="/etc" and then all absolute
        # paths under /etc would pass the _guard_command check that anchors
        # on cwd.
        if access.restrict_to_workspace and workspace_root:
            try:
                requested = Path(cwd).expanduser().resolve()
                resolved_root = Path(workspace_root).expanduser().resolve()
            except Exception:
                return ToolResult.error(
                    "Error: working_dir could not be resolved"
                    + _WORKSPACE_BOUNDARY_NOTE
                )
            if not is_path_within(requested, resolved_root):
                return ToolResult.error(
                    "Error: working_dir is outside the configured workspace"
                    + _WORKSPACE_BOUNDARY_NOTE
                )

        # moeka: unlike upstream, the command guard always runs regardless of
        # restrict_to_workspace. deny_patterns/allow_patterns are a separate,
        # operator-configured safety mechanism independent of workspace-escape
        # prevention — full workspace access is an explicit trust decision
        # about *where* commands run, not whether deny/allow patterns apply.
        # See tests/integration/test_exec_real.py's blockable_when_configured
        # tests.
        guard_error = self._guard_command(
            command,
            cwd,
            restrict_to_workspace=access.restrict_to_workspace,
            workspace_root=workspace_root,
        )
        if guard_error:
            return guard_error

        sudo_error = self._sudo_violation(command)
        if sudo_error:
            return sudo_error

        if self.sandbox:
            if _IS_WINDOWS:
                logger.warning(
                    "Sandbox '{}' is not supported on Windows; running unsandboxed",
                    self.sandbox,
                )
            else:
                workspace = workspace_root or cwd
                command = wrap_command(
                    self.sandbox,
                    command,
                    workspace,
                    cwd,
                    sandbox_ro_binds=[str(p) for p in self.sandbox_ro_binds],
                    sandbox_rw_binds=[str(p) for p in self.sandbox_rw_binds],
                    media_dir=self.media_dir,
                    env_vars=self._exec_base_env(),
                )
                cwd = str(Path(workspace).resolve())

        effective_timeout = self._resolve_timeout(timeout)
        env = self._build_env()

        if self.path_prepend or self.path_append:
            if _IS_WINDOWS:
                env["PATH"] = self._compose_path(env.get("PATH", ""))
            else:
                command = self._wrap_path_export(command, env)

        shell_program, shell_error = self._resolve_shell(shell, env)
        if shell_error:
            return shell_error

        return _PreparedCommand(
            command=command,
            cwd=cwd,
            env=env,
            timeout=effective_timeout,
            shell_program=shell_program,
            login=False if login is None else login,
        )

    def _compose_path(self, current_path: str) -> str:
        parts: list[str] = []
        if self.path_prepend:
            parts.append(self.path_prepend)
        if current_path:
            parts.append(current_path)
        if self.path_append:
            parts.append(self.path_append)
        return os.pathsep.join(parts)

    def _wrap_path_export(self, command: str, env: dict[str, str]) -> str:
        segments: list[str] = []
        if self.path_prepend:
            env["NANOBOT_PATH_PREPEND"] = self.path_prepend
            segments.append("$NANOBOT_PATH_PREPEND")
        segments.append("$PATH")
        if self.path_append:
            env["NANOBOT_PATH_APPEND"] = self.path_append
            segments.append("$NANOBOT_PATH_APPEND")
        path_expr = os.pathsep.join(segments)
        return f'export PATH="{path_expr}"; {command}'

    @staticmethod
    async def _spawn(
        command: str, cwd: str, env: dict[str, str],
        shell_program: str | None = None,
        login: bool = False,
        *,
        stdin: int = asyncio.subprocess.DEVNULL,
        process_tree: bool = False,
    ) -> asyncio.subprocess.Process:
        """Launch *command* in a platform-appropriate shell."""
        if _IS_WINDOWS:
            windows_job = None
            process = None
            creation_flags = 0
            if process_tree and sys.platform == "win32":
                windows_job = ExecTool._create_windows_job()
                creation_flags = windows_job.creation_flags
            # Default to PowerShell so single-line and multi-line commands
            # share the same shell semantics.  cmd.exe is reachable via the
            # explicit shell="cmd" parameter (see _resolve_shell).
            default_program = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
            program = shell_program or default_program
            program_name = PureWindowsPath(program).name.lower()
            try:
                if program_name in ("cmd", "cmd.exe"):
                    cmd_env = {**env, "COMSPEC": program}
                    process = await asyncio.create_subprocess_shell(
                        command,
                        stdin=stdin,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=cwd,
                        env=cmd_env,
                        creationflags=creation_flags,
                    )
                else:
                    command = ExecTool._normalize_powershell_command(command)
                    command = (
                        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
                        "if ($PSVersionTable.PSVersion.Major -lt 6) { $OutputEncoding = [Console]::OutputEncoding }\n"
                        "$PSDefaultParameterValues['Out-File:Encoding'] = 'utf8'\n"
                        f"{command}\n"
                        "if ($LASTEXITCODE -ne $null) { exit $LASTEXITCODE }"
                    )
                    process = await asyncio.create_subprocess_exec(
                        program, "-NoProfile", "-NonInteractive", "-Command", command,
                        stdin=stdin,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=cwd,
                        env=env,
                        creationflags=creation_flags,
                    )
                if windows_job is not None:
                    windows_job.assign_and_resume(process.pid)
                    setattr(process, _PROCESS_TREE_OWNER_ATTR, windows_job)
                return process
            except BaseException:
                if windows_job is not None:
                    windows_job.terminate()
                if process is not None:
                    await ExecTool._kill_process(process)
                raise
        shell_program = shell_program or shutil.which("bash") or "/bin/bash"
        args: list[str] = [shell_program]
        shell_name = Path(shell_program).name.lower()
        if login and shell_name in {"bash", "bash.exe", "zsh", "zsh.exe"}:
            args.append("-l")
        args.extend(["-c", command])
        # Linux command children cannot gain privileges, including through scripts.
        if sys.platform.startswith("linux"):
            setpriv = shutil.which("setpriv")
            if setpriv is None:
                raise RuntimeError("setpriv is required for NoNewPrivileges")
            args = [setpriv, "--no-new-privs", *args]
        if process_tree:
            return await asyncio.create_subprocess_exec(
                *args,
                stdin=stdin,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=env,
                start_new_session=True,
            )
        return await asyncio.create_subprocess_exec(
            *args,
            stdin=stdin,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
        )

    @staticmethod
    def _normalize_powershell_command(command: str) -> str:
        stripped = command.lstrip()
        if not stripped or stripped[0] not in {"'", '"'}:
            return command

        quote = stripped[0]
        end = stripped.find(quote, 1)
        if end == -1 or end + 1 >= len(stripped) or not stripped[end + 1].isspace():
            return command

        executable = stripped[1:end]
        looks_like_windows_executable = (
            bool(re.match(r"^[A-Za-z]:[\\/]", executable))
            or executable.startswith(r"\\")
            or executable.lower().endswith((".exe", ".cmd", ".bat", ".ps1"))
        )
        if not looks_like_windows_executable:
            return command

        leading = command[: len(command) - len(stripped)]
        return f"{leading}& {stripped}"

    @staticmethod
    def _resolve_shell(
        shell: str | None, child_env: Mapping[str, str] | None = None,
    ) -> tuple[str | None, str | None]:
        """Resolve the requested shell; ``cmd`` uses the child env's ``COMSPEC``."""
        if not shell:
            return None, None
        if "\0" in shell or "\n" in shell or "\r" in shell:
            return None, ToolResult.error("Error: shell contains invalid characters")
        if _IS_WINDOWS:
            win_allowed = {"powershell", "powershell.exe", "pwsh", "pwsh.exe", "cmd", "cmd.exe"}
            path = Path(shell).expanduser()
            if path.is_absolute():
                name = path.name.lower()
                if name not in win_allowed:
                    return None, ToolResult.error(
                        f"Error: unsupported shell {shell!r}. "
                        "Allowed: powershell, pwsh, cmd"
                    )
                if not path.is_file():
                    return None, ToolResult.error(f"Error: shell is not found: {shell}")
                return str(path), None
            if "/" in shell or "\\" in shell:
                return None, ToolResult.error("Error: shell must be a shell name or absolute path")
            if shell.lower() not in win_allowed:
                return None, ToolResult.error(
                    f"Error: unsupported shell {shell!r}. "
                    "Allowed: powershell, pwsh, cmd"
                )
            if shell.lower() in ("cmd", "cmd.exe"):
                resolved = (child_env or {}).get("COMSPEC") or shutil.which("cmd") or "cmd"
                return resolved, None
            resolved = shutil.which(shell) or shell
            return resolved, None
        allowed = {"sh", "bash", "zsh"}
        path = Path(shell).expanduser()
        if path.is_absolute():
            if path.name not in allowed:
                return None, ToolResult.error(f"Error: unsupported shell {shell!r}. Allowed: bash, sh, zsh")
            if not path.is_file() or not os.access(path, os.X_OK):
                return None, ToolResult.error(f"Error: shell is not executable: {shell}")
            return str(path), None
        if "/" in shell or "\\" in shell:
            return None, ToolResult.error("Error: shell must be a shell name or absolute path")
        if shell not in allowed:
            return None, ToolResult.error(f"Error: unsupported shell {shell!r}. Allowed: bash, sh, zsh")
        resolved = shutil.which(shell)
        if not resolved:
            return None, ToolResult.error(f"Error: shell not found: {shell}")
        return resolved, None

    @staticmethod
    async def _kill_process(process: asyncio.subprocess.Process) -> None:
        """Kill a subprocess and reap it to prevent zombies.

        Safe to call when the process has already exited (e.g. generic
        exception handlers after a successful ``communicate()``): skips
        ``kill()`` and only runs the safety-net reap.
        """
        if process.returncode is not None:
            _reap_pid(process.pid)
            return
        try:
            with suppress(ProcessLookupError):
                process.kill()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=5.0)
        finally:
            _reap_pid(process.pid)

    @staticmethod
    async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
        """Kill a session process and descendants, then reap the root process."""
        owner = ExecTool._process_tree_owner(process)
        try:
            if owner is not None:
                owner.terminate()
            elif _IS_WINDOWS:
                if process.returncode is None:
                    with suppress(OSError, asyncio.TimeoutError):
                        await asyncio.wait_for(
                            asyncio.to_thread(
                                subprocess.run,
                                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                check=False,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            ),
                            timeout=5.0,
                        )
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=5.0)
        finally:
            if owner is not None:
                ExecTool._drop_process_tree_owner(process)
            _reap_pid(process.pid)

    @staticmethod
    def _process_tree_owner(
        process: asyncio.subprocess.Process,
    ) -> _ProcessTreeOwner | None:
        # _spawn is the only writer for this private ownership marker.
        return cast(_ProcessTreeOwner | None, vars(process).get(_PROCESS_TREE_OWNER_ATTR))

    @staticmethod
    def _create_windows_job() -> _ProcessTreeOwner:
        from nanobot.agent.tools._windows_job import WindowsJob

        return WindowsJob.create()

    @staticmethod
    def _drop_process_tree_owner(process: asyncio.subprocess.Process) -> None:
        with suppress(AttributeError):
            delattr(process, _PROCESS_TREE_OWNER_ATTR)

    @staticmethod
    def _release_process_tree(process: asyncio.subprocess.Process) -> None:
        owner = ExecTool._process_tree_owner(process)
        if owner is None:
            return
        owner.release()
        ExecTool._drop_process_tree_owner(process)

    def _exec_base_env(self) -> Mapping[str, str]:
        """The base env a child sees (R3): ``env.exec_base_env``, else a legacy snapshot."""
        if self._env is not None:
            return self._env.exec_base_env
        from nanobot.kernel.legacy import process_env_snapshot

        return process_env_snapshot()

    def _build_env(self) -> dict[str, str]:
        """Build a minimal environment for subprocess execution.

        On Unix, only HOME/LANG/TERM are passed by default. If callers request
        ``login=True``, bash/zsh may source the user's profile and add PATH or
        other variables.

        On Windows, ``cmd.exe`` has no login-profile mechanism, so a curated
        set of system variables (including PATH) is forwarded.  API keys and
        other secrets are still excluded.
        """
        base = self._exec_base_env()
        if _IS_WINDOWS:
            sr = base.get("SYSTEMROOT", r"C:\Windows")
            env = {
                "SYSTEMROOT": sr,
                "COMSPEC": base.get("COMSPEC", f"{sr}\\system32\\cmd.exe"),
                "USERPROFILE": base.get("USERPROFILE", ""),
                "HOMEDRIVE": base.get("HOMEDRIVE", "C:"),
                "HOMEPATH": base.get("HOMEPATH", "\\"),
                "TEMP": base.get("TEMP", f"{sr}\\Temp"),
                "TMP": base.get("TMP", f"{sr}\\Temp"),
                "PATHEXT": base.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
                "PATH": base.get("PATH", f"{sr}\\system32;{sr}"),
                "PYTHONUNBUFFERED": "1",
                "APPDATA": base.get("APPDATA", ""),
                "LOCALAPPDATA": base.get("LOCALAPPDATA", ""),
                "ProgramData": base.get("ProgramData", ""),
                "ProgramFiles": base.get("ProgramFiles", ""),
                "ProgramFiles(x86)": base.get("ProgramFiles(x86)", ""),
                "ProgramW6432": base.get("ProgramW6432", ""),
            }
        else:
            env = {
                "HOME": base.get("HOME", "/tmp"),
                "LANG": base.get("LANG", "C.UTF-8"),
                "TERM": base.get("TERM", "dumb"),
                "PYTHONUNBUFFERED": "1",
            }
        for key in self.allowed_env_keys:
            val = (
                self._env.credentials.resolve(key, scope="exec")
                if self._env is not None
                else base.get(key)
            )
            if val is not None:
                env[key] = val
        return env

    def _guard_command(
        self,
        command: str,
        cwd: str,
        *,
        restrict_to_workspace: bool | None = None,
        workspace_root: str | None = None,
    ) -> str | None:
        """Best-effort safety guard for potentially destructive commands."""
        cmd = command.strip()
        lower = cmd.lower()

        # The floor (fork bomb, internal state files) is checked first and is
        # never exempted by allow_patterns.
        floor_error = self._floor_violation(cmd, lower)
        if floor_error:
            return floor_error

        explicitly_allowed = self._explicitly_allowed(lower)
        if not explicitly_allowed:
            deny_error = self._deny_violation(cmd, lower)
            if deny_error:
                return deny_error

            if self.allow_patterns:
                return ToolResult.error(
                    "Error: Command blocked by allowlist filter. exec is in "
                    "whitelist-only mode: tools.exec.allow_patterns is non-empty "
                    f"({len(self.allow_patterns)} pattern(s)), so ONLY commands matching "
                    "those patterns may run. Retrying with different commands will not "
                    "help — every non-matching command is blocked. Report to the user "
                    "that tools.exec.allowPatterns in the nanobot config must be "
                    "cleared or extended."
                )

        url_error = self._internal_url_violation(cmd)
        if url_error:
            return url_error

        should_restrict = self.restrict_to_workspace if restrict_to_workspace is None else restrict_to_workspace
        if should_restrict:
            if "..\\" in cmd or "../" in cmd:
                return ToolResult.error(
                    "Error: Command blocked by safety guard (path traversal detected)"
                    + _WORKSPACE_BOUNDARY_NOTE
                )

            cwd_path = Path(cwd).resolve()
            resolved_workspace = (
                Path(workspace_root).expanduser().resolve()
                if workspace_root
                else None
            )
            sandbox_bind_roots = self._active_sandbox_bind_roots(
                resolved_workspace or cwd_path
            )

            # Expand against the env the child actually gets (base env plus the
            # allowedEnvKeys resolved through env.credentials), so ``$KEY/...`` is
            # checked as the path the child will open. Words that start with a
            # variable (``$KEY/x``) are not path tokens until expanded, so the
            # command is also scanned once with every reference expanded (unset
            # variables become empty, as in the shell).
            expand_env = self._build_env()
            candidates = self._extract_absolute_paths(cmd)
            if "$" in cmd or (_IS_WINDOWS and "%" in cmd):
                expanded_cmd = expand_vars(cmd, expand_env, unset="")
                for extra in self._extract_absolute_paths(expanded_cmd):
                    if extra not in candidates:
                        candidates.append(extra)
            for raw in candidates:
                try:
                    expanded = expand_vars(raw.strip(), expand_env)
                    # Python's expanduser() intentionally does not implement
                    # shell directory-stack forms. ``~+`` is the active cwd,
                    # while ``~-`` and indexed forms can resolve outside it;
                    # normalize the former and fail closed on the latter.
                    if expanded == "~+":
                        p = cwd_path
                    elif expanded.startswith("~+/"):
                        p = (cwd_path / expanded[3:]).resolve()
                    elif re.match(r"^~(?:-|[+-]\d+)(?:/|$)", expanded):
                        return ToolResult.error(
                            "Error: Command blocked by safety guard "
                            "(path outside working dir)"
                            + _WORKSPACE_BOUNDARY_NOTE
                        )
                    else:
                        p = Path(expanded).expanduser().resolve()
                    # Match against the un-resolved path first.  On Linux,
                    # /dev/stderr is a symlink to /proc/self/fd/2 and
                    # ``Path.resolve()`` would mask the device-file intent.
                    if self._is_benign_device_path(expanded):
                        continue
                except Exception:
                    continue

                if self._is_benign_device_path(str(p)):
                    continue

                media_path = (
                    self.media_dir if self.media_dir is not None else _legacy_media_dir()
                ).resolve()
                allowed = (
                    is_path_within(p, cwd_path)
                    or is_path_within(p, media_path)
                )
                if not allowed and resolved_workspace is not None:
                    allowed = is_path_within(p, resolved_workspace)
                if not allowed and sandbox_bind_roots:
                    allowed = any(is_path_within(p, root) for root in sandbox_bind_roots)
                if p.is_absolute() and not allowed:
                    return ToolResult.error(
                        "Error: Command blocked by safety guard (path outside working dir)"
                        + _WORKSPACE_BOUNDARY_NOTE
                    )

        return None

    @classmethod
    def floor_denial(cls, lower: str) -> tuple[str, str] | None:
        """Return ``(pattern, message)`` for the first floor pattern in *lower*.

        Pure (no logging); shared with ``nanobot.kernel.floors.check_floors`` so
        the kernel floor and this tool emit the identical denial text.
        """
        for pattern in cls._FLOOR_DENY_PATTERNS:
            if re.search(pattern, lower):
                what = (
                    "is a fork bomb"
                    if pattern == cls._FORK_BOMB_PATTERN
                    else "would write to a nanobot internal state file"
                )
                return pattern, (
                    "Error: Command blocked by safety guard (dangerous pattern detected) — "
                    f"{what}. Matched {pattern!r}. This guard is not configurable."
                )
        return None

    def _floor_violation(self, cmd: str, lower: str) -> str | None:
        """Non-configurable floor: fork bomb and internal state file writes."""
        hit = self.floor_denial(lower)
        if hit is None:
            return None
        pattern, message = hit
        logger.warning("exec: command blocked by floor pattern {!r}: {!r}", pattern, cmd[:120])
        return ToolResult.error(message)

    def _explicitly_allowed(self, lower: str) -> bool:
        """True when every top-level shell segment matches an allow pattern.

        allow_patterns take priority over deny_patterns so that users can
        exempt specific commands (e.g. "rm -rf" inside a build directory)
        from the deny list via configuration. A chained command is only
        explicitly allowed when every top-level shell segment matches.
        """
        segments = self._split_shell_segments(lower)
        return bool(self.allow_patterns) and bool(segments) and all(
            any(re.fullmatch(pattern, segment) for pattern in self.allow_patterns)
            for segment in segments
        )

    def _deny_violation(self, cmd: str, lower: str) -> str | None:
        for pattern in self.deny_patterns:
            if re.search(pattern, lower):
                logger.warning("exec: command blocked by deny pattern {!r}: {!r}", pattern, cmd[:120])
                return ToolResult.error(
                    "Error: Command blocked by safety guard (dangerous pattern detected). "
                    f"Matched {pattern!r}. "
                    f"Adjust tools.exec.deny_patterns in config to permit it."
                )
        return None

    def _internal_url_violation(self, cmd: str) -> str | None:
        from nanobot.security.network import contains_internal_url
        if contains_internal_url(
            cmd,
            allow_loopback=current_scope_allows_loopback(
                enabled=self.webui_allow_local_service_access,
            ),
        ):
            # The runner turns this marker into a non-retryable security hint.
            return ToolResult.error("Error: Command blocked by safety guard (internal/private URL detected)")
        return None

    def _sudo_violation(self, command: str) -> str | None:
        # moeka: sudo is gated by tools.exec.allow_sudo (defaults False) with a
        # clear opt-in denial message. Destructive commands stay permitted by
        # default (server-management agent); only privilege escalation is gated.
        if self._SUDO_PATTERN.search(command) and not self.allow_sudo:
            logger.warning(
                "exec: sudo command rejected (allow_sudo=False): {!r}", command[:120]
            )
            return (
                "Error: Command blocked - sudo is not enabled. "
                "Set tools.exec.allow_sudo = true in your config "
                "(e.g. ~/.nanobot/config.json) to permit elevated commands."
            )
        return None

    def check_session_input(self, text: str) -> str | None:
        """Screen stdin sent to an exec session with exec's command checks.

        Runs the floor, deny patterns (honouring the allow-pattern exemption),
        the sudo gate and the internal-URL check on the input text, exactly as a
        fresh exec command would get them. The allowlist (whitelist-only mode)
        and workspace path checks are NOT applied: session input is not a
        command and may be REPL code, a password prompt answer or keystrokes.

        This is a best-effort hint for line-oriented shells only. A REPL or any
        other interpreter can still receive anything; real containment is the
        sandbox / host layer.
        """
        # bash drops NUL bytes, so screen a NUL-stripped copy (the original
        # text is still what gets sent on a pass).
        cmd = text.replace("\x00", "").strip()
        if not cmd:
            return None
        lower = cmd.lower()
        error = self._floor_violation(cmd, lower)
        if error is None and not self._explicitly_allowed(lower):
            error = self._deny_violation(cmd, lower)
        if error is None:
            error = self._sudo_violation(cmd)
        if error is None:
            error = self._internal_url_violation(cmd)
        if error is None:
            return None
        return ToolResult.error(
            f"{error}\n\n(exec_session input was not sent. It is screened with the same "
            "checks as exec commands; this is a best-effort check on line-oriented "
            "input, not a sandbox.)"
        )

    @staticmethod
    def _split_shell_segments(command: str) -> list[str]:
        """Split shell commands on top-level chaining operators."""
        segments: list[str] = []
        current: list[str] = []
        quote: str | None = None
        escaped = False
        paren_depth = 0
        i = 0

        while i < len(command):
            ch = command[i]

            if escaped:
                current.append(ch)
                escaped = False
                i += 1
                continue

            if ch == "\\" and quote != "'":
                current.append(ch)
                escaped = True
                i += 1
                continue

            if quote is not None:
                current.append(ch)
                if ch == quote:
                    quote = None
                i += 1
                continue

            if ch in {"'", '"', "`"}:
                current.append(ch)
                quote = ch
                i += 1
                continue

            if ch == "(":
                paren_depth += 1
                current.append(ch)
                i += 1
                continue

            if ch == ")" and paren_depth > 0:
                paren_depth -= 1
                current.append(ch)
                i += 1
                continue

            operator_len = 0
            if paren_depth == 0:
                if command.startswith(("&&", "||"), i):
                    operator_len = 2
                elif ch == "&" and not (
                    (i > 0 and command[i - 1] in "<>") or command.startswith("&>", i)
                ):
                    current.append(ch)
                    operator_len = 1
                # A newline separates commands just like ";" does, so a payload
                # smuggled onto its own line must be checked on its own too.
                elif ch in {";", "|", "\n", "\r"}:
                    operator_len = 1

            if operator_len:
                segment = "".join(current).strip()
                if segment:
                    segments.append(segment)
                current = []
                i += operator_len
                continue

            current.append(ch)
            i += 1

        segment = "".join(current).strip()
        if segment:
            segments.append(segment)
        return segments

    @classmethod
    def _is_benign_device_path(cls, path: str) -> bool:
        """Return True for kernel device files that should never be workspace-blocked."""
        if path in cls._BENIGN_DEVICE_PATHS:
            return True
        return path.startswith("/dev/fd/")

    @staticmethod
    def _extract_absolute_paths(command: str) -> list[str]:
        # Windows: match drive-root paths like `C:\` as well as `C:\path\to\file`, and UNC paths like `\\server\share`
        # NOTE: `*` is required so `C:\` (nothing after the slash) is still extracted.
        win_paths = re.findall(
            r"(?<![A-Za-z])(?:[A-Za-z]:[^\s\"'|><;]*|\\\\[^\s\"'|><;]+(?:\\[^\s\"'|><;]+)*)",
            command
        )
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars="();<>|&")
            lexer.whitespace_split = True
            lexer.commenters = ""
            tokens = list(lexer)
        except ValueError:
            # Keep malformed quoting fail-closed. The shell will normally reject
            # it too, but a conservative raw scan must not turn it into a bypass.
            tokens = [command]

        paths = [*win_paths]
        seen = set(win_paths)
        for index, token in enumerate(tokens):
            for path in ExecTool._extract_posix_paths_from_token(token):
                if path not in seen:
                    paths.append(path)
                    seen.add(path)
            if index > 0 and tokens[index - 1] in {"-c", "-lc", "--command"}:
                for path in ExecTool._extract_absolute_paths(token):
                    if path not in seen:
                        paths.append(path)
                        seen.add(path)
        return paths

    @staticmethod
    def _extract_posix_paths_from_token(token: str) -> list[str]:
        """Extract local POSIX/home paths from one shell-decoded token.

        ``shlex`` separates real grouping/redirection operators while preserving
        parentheses and spaces that were quoted or escaped as part of a path.
        Embedded scripts (for example ``sh -c \"cat /tmp/x\"``) still need a
        small boundary scan. Colons are not general boundaries: treating them
        as such misclassifies URLs, ``host:/remote`` and ``C:/Windows``. They
        are considered only inside a syntactically valid assignment, where
        shells expand each colon-delimited tilde component.
        """
        paths: list[str] = []
        for match in re.finditer(
            r"file://(?:[^/\s\"']+)?(/[^\s\"'<>|;&]*)",
            token,
            flags=re.IGNORECASE,
        ):
            uri_prefix = token[: match.start()]
            raw_path = match.group(1)
            if uri_prefix.count("(") > uri_prefix.count(")"):
                raw_path = raw_path.split(")", 1)[0]
            if uri_prefix.count("{") > uri_prefix.count("}"):
                raw_path = raw_path.split(",", 1)[0].split("}", 1)[0]
            raw_path = raw_path.split("?", 1)[0].split("#", 1)[0]
            if raw_path:
                paths.append(unquote(raw_path))
        boundary_chars = frozenset(" \t\r\n=({,<>|;&\"'")
        i = 0
        while i < len(token):
            is_posix = token[i] == "/"
            home_match = re.match(
                r"~(?:[+-](?:\d+)?|[A-Za-z0-9_.@-]+)?(?=/|:|$)",
                token[i:],
            )
            is_home = home_match is not None
            if not is_posix and not is_home:
                i += 1
                continue

            prefix = token[:i]
            parameter_default = (
                i >= 2 and token[i - 2] == ":" and token[i - 1] in "-+?="
            )
            word_start = max(
                (prefix.rfind(char) for char in " \t\r\n<>|;&"),
                default=-1,
            ) + 1
            word_prefix = prefix[word_start:]
            assignment_component = bool(
                re.fullmatch(
                    r"(?:[A-Za-z_][A-Za-z0-9_]*|--?[A-Za-z0-9_.-]+)="
                    r"(?:[^:=\s]*:)*",
                    word_prefix,
                )
            )
            at_boundary = i == 0 or token[i - 1] in boundary_chars
            if is_home:
                # A shell word beginning with ``~`` is a separate shlex token.
                # Mid-token expansion is valid only after ``=`` or a colon in
                # an assignment. This avoids PromQL/Loki ``=~`` and ``|~``
                # match operators while covering PATH-like values.
                at_boundary = i == 0 or assignment_component
            if not at_boundary and not parameter_default:
                i += 1
                continue

            if re.search(r"[A-Za-z][A-Za-z0-9+.-]*://", word_prefix) or re.match(
                r"(?:[^/:=\s]+@)?[^/:=\s]+:$",
                word_prefix,
            ):
                # HTTP-style URL path/query fragments and scp-style remote paths
                # are not local filesystem references. ``file://`` paths were
                # decoded above. Windows drive paths are already captured by the
                # platform-specific expression above.
                i += 1
                continue

            assignment_value = assignment_component
            if i == 0 or assignment_value:
                end = len(token)
                if assignment_value:
                    separator = token.find(":", i)
                    if separator >= 0:
                        end = separator
            elif token[i - 1] in {"'", '"'}:
                quote = token[i - 1]
                closing = token.find(quote, i)
                end = len(token) if closing < 0 else closing
            else:
                end_chars = set(" \t\r\n\"'<>|;&")
                if prefix.count("(") > prefix.count(")"):
                    end_chars.add(")")
                if prefix.count("{") > prefix.count("}"):
                    end_chars.update({",", "}"})
                end = i
                while end < len(token) and token[end] not in end_chars:
                    end += 1

            candidate = token[i:end]
            if candidate:
                paths.append(candidate)
            i = max(end, i + 1)
        return paths

    @staticmethod
    def _normalize_bind_roots(
        paths: list[str] | None, env_vars: Mapping[str, str] | None = None,
    ) -> list[Path]:
        roots: list[Path] = []
        seen: set[str] = set()
        for raw in paths or []:
            value = str(raw).strip()
            if not value:
                continue
            path = Path(expand_vars(value, env_vars or {})).expanduser()
            if not path.is_absolute():
                continue
            with suppress(OSError, RuntimeError, ValueError):
                resolved = path.resolve(strict=False)
                key = os.path.normcase(os.fspath(resolved))
                if key in seen:
                    continue
                seen.add(key)
                roots.append(resolved)
        return roots

    def _active_sandbox_bind_roots(
        self,
        workspace_root: Path | None = None,
    ) -> list[Path]:
        if self.sandbox not in ("bwrap", "seatbelt") or _IS_WINDOWS:
            return []
        roots = [*self.sandbox_ro_binds, *self.sandbox_rw_binds]
        if workspace_root is None:
            return roots
        return [
            root
            for root in roots
            if not is_path_within(workspace_root, root)
        ]
