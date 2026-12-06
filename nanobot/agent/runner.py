"""Shared execution loop for tool-using agents."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Generator, Iterable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from loguru import logger
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from nanobot.agent.context import TranscriptInput
from nanobot.agent.context_governance import (
    ContextCompactionState,
    ContextGovernanceConfig,
    ContextGovernor,
    ContextWindowExceededError,
    HistoryConsolidator,
    ModelRequestState,
    ProviderCompactionConsolidator,
    TranscriptBuilder,
)
from nanobot.agent.hook import AgentHook, AgentHookContext, AgentRunHookContext
from nanobot.agent.tools.ask import AskUserInterrupt
from nanobot.agent.tools.base import ToolResult
from nanobot.agent.tools.file_state import file_read_context, tool_call_context
from nanobot.agent.tools.registry import ToolRegistry, is_tool_error_result
from nanobot.events import NO_EVENTS, EventSink
from nanobot.llm_usage.context import (
    LLMUsageSource,
    bind_llm_usage_source,
    reset_llm_usage_source,
    source_from_session_key,
)
from nanobot.providers.base import (
    LLMProvider,
    LLMResponse,
    LLMUsage,
    ProviderCallContext,
    ProviderConversationState,
    RequestExtras,
    ToolCallRequest,
)
from nanobot.providers.conversation_state import ProviderConversationStateController
from nanobot.session.summary import SessionSummaryCheckpoint
from nanobot.utils.helpers import (
    build_assistant_message,
    estimate_message_tokens,
    estimate_prompt_tokens_chain,
    extract_reasoning,
    strip_reasoning_tags,
)
from nanobot.utils.llm_runtime import LLMRuntime
from nanobot.utils.prompt_templates import render_template
from nanobot.utils.runtime import (
    EMPTY_FINAL_RESPONSE_MESSAGE,
    build_budget_exhausted_finalization_message,
    build_finalization_retry_message,
    build_length_recovery_message,
    build_tool_failure_reflection_message,
    exec_guard_violation_signature,
    is_blank_text,
    policy_violation_signature,
    repeated_exec_guard_error,
    repeated_external_lookup_error,
    repeated_policy_error,
    repeated_workspace_violation_error,
    tool_error_stop_message,
)

if TYPE_CHECKING:
    from nanobot.kernel.env import CoreEnvironment
    from nanobot.kernel.policy import PermissionPolicy, Principal

ContinuationCallback = Callable[[], str | None]
CheckpointCallback = Callable[[dict[str, Any]], Awaitable[None]]
InjectionCallback = Callable[[], Awaitable[Iterable[Any] | None]]

_DEFAULT_ERROR_MESSAGE = "Sorry, I encountered an error calling the AI model."
_ARREARAGE_ERROR_MESSAGE = (
    "The AI provider rejected the request because the API key is out of quota or the "
    "account is in arrears. Please top up / check the billing status of your API key and try again."
)


class StampedMessage(dict[str, Any]):
    """A message dict that remembers when the runner appended it (spec 015).

    The stamp lives on the object, not in the dict, so provider payloads, equality and JSON
    are unchanged; ``AgentLoop._save_turn`` reads ``.appended_at`` when it persists the turn.
    """

    __slots__ = ("appended_at",)


def _stamped(message: dict[str, Any]) -> dict[str, Any]:
    out = StampedMessage(message)
    out.appended_at = datetime.now().isoformat()
    return out


_PERSISTED_MODEL_ERROR_PLACEHOLDER = "[Assistant reply unavailable due to model error.]"
_MAX_EMPTY_RETRIES = 2
_MAX_LENGTH_RECOVERIES = 3
_MAX_INJECTIONS_PER_TURN = 3
_MAX_INJECTION_CYCLES = 5
# NOTE: ContextGovernor currently microcompacts using its own fixed
# MICROCOMPACT_KEEP_RECENT / MICROCOMPACT_MIN_CHARS constants rather than
# reading RunnerLimits; these two defaults keep the historical values so the
# (still-public/configurable) RunnerLimits fields below don't silently
# regress, but overriding them has no effect until ContextGovernanceConfig
# is threaded with spec.limits. Flagged for follow-up.
_MICROCOMPACT_KEEP_RECENT = 10
_MICROCOMPACT_MIN_CHARS = 500


# Per-turn request extras (kernel ``Agent.run`` sampling): attached to every model
# request the runner makes while bound, so a host can set sampling for one run
# without mutating the shared provider. Tasks spawned inside the turn (sub-agents)
# inherit the binding with the context.
_TURN_REQUEST_EXTRAS: ContextVar[RequestExtras | None] = ContextVar(
    "nanobot_turn_request_extras", default=None,
)


@contextmanager
def turn_request_extras(extras: RequestExtras | None) -> Generator[None, None, None]:
    """Bind *extras* (e.g. ``sampling`` / ``default_sampling``) for the runner's requests."""
    token = _TURN_REQUEST_EXTRAS.set(extras)
    try:
        yield
    finally:
        _TURN_REQUEST_EXTRAS.reset(token)


def _with_turn_extras(context: ProviderCallContext | None) -> ProviderCallContext | None:
    extras = _TURN_REQUEST_EXTRAS.get()
    if extras is None:
        return context
    return replace(context or ProviderCallContext(), request=extras)


def _restore_outer_whitespace(content: str, original: str | None) -> str:
    """Restore boundary whitespace stripped while cleaning one recovered segment."""
    if not original:
        return content
    leading_size = len(original) - len(original.lstrip())
    trailing_size = len(original) - len(original.rstrip())
    leading = original[:leading_size]
    trailing = original[-trailing_size:] if trailing_size else ""
    return f"{leading}{content}{trailing}"

class RunnerLimits(BaseModel):
    """Tunable retry/injection/compaction thresholds for one agent execution.

    Defaults preserve the historical module-constant behavior. Override via
    ``agents.defaults.limits`` in config or per agent profile.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    max_empty_retries: int = _MAX_EMPTY_RETRIES
    max_length_recoveries: int = _MAX_LENGTH_RECOVERIES
    # Accepted for config compatibility but ignored: the session inbox now drains
    # one finite snapshot before every model call (bounded by max_iterations), and
    # its callback takes no limit, so capping here would drop queued user messages.
    max_injections_per_turn: int = _MAX_INJECTIONS_PER_TURN
    max_injection_cycles: int = _MAX_INJECTION_CYCLES
    microcompact_keep_recent: int = _MICROCOMPACT_KEEP_RECENT
    microcompact_min_chars: int = _MICROCOMPACT_MIN_CHARS
    # After this many consecutive iterations where every tool call failed,
    # inject one "stop and reassess" reflection note (0 = disabled).
    tool_failure_reflection_threshold: int = 3


# Invariant I5: a turn ends once this many tool calls were denied by the permission
# policy (``PermissionPolicy.decide``). Floor denials never count.
DEFAULT_MAX_POLICY_DENIALS = 6

# ExecTool's own configurable guard classes (``tools.exec.allowPatterns`` /
# ``denyPatterns``) are a misconfigurable permission wall too, so they share the I5
# ceiling. ``violation:exec-floor`` (fork bomb, internal-state writes) never counts.
BUDGETED_EXEC_GUARD_SIGNATURES = frozenset({
    "violation:exec-allowlist",
    "violation:exec-denyguard",
})

# Stop reasons that end the turn through the budget-exhausted finalization path.
BUDGET_STOP_REASONS = frozenset({"max_iterations", "policy_denials"})


@dataclass(slots=True)
class PolicyDenialBudget:
    """Per-turn count of permission-policy denials against the I5 ceiling.

    - One instance per ``AgentRunner.run`` call, so a sub-agent's run never shares
      the parent's count.
    - ``record`` is synchronous and called from the synchronous stretch of
      ``_run_tool`` (no ``await`` between the ``exhausted`` check and the increment),
      so concurrent ``asyncio.gather`` batches can never overshoot the limit.
    """

    limit: int = DEFAULT_MAX_POLICY_DENIALS
    count: int = 0

    @property
    def exhausted(self) -> bool:
        return self.count >= self.limit

    def record(self) -> None:
        self.count += 1


@dataclass(slots=True)
class ToolErrorCount:
    """Per-run count of tool errors against ``AgentRunSpec.max_tool_errors`` (spec 006 K4).

    - One instance per ``AgentRunner.run`` call (history from earlier runs never counts).
    - ``record`` is called exactly where the runner reports a failed call to the hook
      (``on_tool_invalid`` / ``on_execute_tool_error``), except an ``ask_user``
      interruption, so the count equals the run's ``tool.call`` events with ``ok=False``.
    - The ceiling is checked only after a whole tool batch finished: no call of a model
      response is cancelled because the ceiling was reached mid-response.
    """

    limit: int | None = None
    count: int = 0

    @property
    def exhausted(self) -> bool:
        return self.limit is not None and self.count >= self.limit

    def record(self) -> None:
        self.count += 1


@dataclass(slots=True)
class AgentRunSpec:
    """Configuration for a single agent execution."""

    initial_messages: list[dict[str, Any]] | None
    tools: ToolRegistry
    runtime: LLMRuntime
    max_iterations: int
    max_tool_result_chars: int
    runtime_update_callback: Callable[[], LLMRuntime | None] | None = None
    requested_preset_callback: Callable[[], str | None] | None = None
    context_overflow_fallback_callback: Callable[[LLMRuntime], LLMRuntime | None] | None = None
    requested_preset: str | None = None
    fallback_reason: str | None = None
    instance_uuid: str | None = None
    transcript_input: TranscriptInput | None = None
    transcript_builder: TranscriptBuilder | None = None
    hook: AgentHook | None = None
    error_message: str | None = _DEFAULT_ERROR_MESSAGE
    max_iterations_message: str | None = None
    concurrent_tools: bool = False
    workspace: Path | None = None
    session_key: str | None = None
    provider_retry_mode: str = "standard"
    checkpoint_callback: CheckpointCallback | None = None
    consolidate_history: HistoryConsolidator | None = None
    consolidate_provider_compaction: ProviderCompactionConsolidator | None = None
    injection_callback: InjectionCallback | None = None
    terminal_injection_callback: InjectionCallback | None = None
    limits: RunnerLimits = field(default_factory=RunnerLimits)
    continuation_callback: ContinuationCallback | None = None
    finalize_on_max_iterations: bool = True
    provider_state: ProviderConversationState | None = None
    llm_usage_source: LLMUsageSource | None = None
    events: EventSink = NO_EVENTS
    # Capability gate (kernel P2). ``None`` policy/principal mean ``DefaultPolicy()``
    # and the top-level agent; ``env`` supplies the trace sink and protected floor.
    policy: PermissionPolicy | None = None
    principal: Principal | None = None
    env: CoreEnvironment | None = None
    # I5 ceiling: the turn ends (stop_reason "policy_denials") once this many calls
    # were denied by ``policy``. Values below 1 are treated as 1.
    max_policy_denials: int = DEFAULT_MAX_POLICY_DENIALS
    # Tool-error ceiling (spec 006 K4): once this many tool calls of the turn failed
    # (``tool.call`` ``ok=False``, ask_user excluded), the turn ends after the current
    # tool batch with stop_reason "tool_error" and no further model call. ``None`` = off.
    max_tool_errors: int | None = None


@dataclass(slots=True)
class AgentRunResult:
    """Outcome of a shared agent execution."""

    final_content: str | None
    messages: list[dict[str, Any]]
    tools_used: list[str] = field(default_factory=list)
    usage: LLMUsage | None = None
    # One entry per runner-visible model round. Recovery dispatches needed to
    # produce that round's response are folded into the same usage value.
    round_usages: list[LLMUsage] = field(default_factory=list)
    stop_reason: str = "completed"
    error: str | None = None
    failure_error_kind: str | None = None
    tool_events: list[dict[str, str]] = field(default_factory=list)
    had_injections: bool = False
    # Terminal tail to emit when the preceding final-content prefix was already streamed.
    pending_stream_content: str | None = None
    provider_state: ProviderConversationState | None = field(default=None, repr=False)
    summary_checkpoint: SessionSummaryCheckpoint | None = field(default=None, repr=False)
    provider_compaction_applied: bool = field(default=False, repr=False)


class AgentRunner:
    """Run a tool-capable LLM loop without product-layer concerns."""

    def __init__(self) -> None:
        self.context_governor = ContextGovernor()

    @staticmethod
    def _append_injected_messages(
        messages: list[dict[str, Any]],
        injections: list[dict[str, Any]],
    ) -> None:
        """Append injected messages without rewriting the raw transcript."""
        messages.extend(injections)

    async def _try_drain_injections(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        assistant_message: dict[str, Any] | None,
        injection_cycles: int,
        *,
        conversation_state: ProviderConversationStateController | None = None,
        phase: str = "after error",
        iteration: int | None = None,
        allow_continuation: bool = False,
        wait_at_terminal: bool = False,
        drain_callback: bool = True,
    ) -> tuple[bool, int]:
        """Append one pending-input snapshot and return whether execution continues."""
        injections = await self._drain_injections(spec) if drain_callback else []
        real_injection = bool(injections)
        if not injections and allow_continuation and assistant_message is not None:
            continuation = self._build_continuation_message(spec)
            if continuation is not None:
                injections = [continuation]
        if (
            not injections
            and wait_at_terminal
            and drain_callback
        ):
            injections = await self._drain_injections(spec, terminal=True)
            real_injection = bool(injections)
        if not injections:
            return False, injection_cycles
        if real_injection:
            injection_cycles += 1
        if assistant_message is not None:
            messages.append(assistant_message)
            if iteration is not None:
                checkpoint: dict[str, Any] = {
                    "phase": "final_response",
                    "iteration": iteration,
                    "model": spec.runtime.model,
                    "assistant_message": assistant_message,
                    "completed_tool_results": [],
                    "pending_tool_calls": [],
                }
                if conversation_state is not None:
                    checkpoint["provider_state"] = conversation_state.checkpoint(
                        messages
                    )
                await self._emit_checkpoint(
                    spec,
                    checkpoint,
                )
        self._append_injected_messages(messages, injections)
        if real_injection:
            logger.info(
                "Injected {} follow-up message(s) {} (snapshot {})",
                len(injections), phase, injection_cycles,
            )
        else:
            logger.info("Injected caller-requested continuation {}", phase)
        return True, injection_cycles

    @staticmethod
    def _build_continuation_message(spec: AgentRunSpec) -> dict[str, str] | None:
        callback = spec.continuation_callback
        if callback is None:
            return None
        try:
            content = callback()
        except Exception:
            logger.exception("continuation_callback failed")
            return None
        if content is None or not content.strip():
            return None
        return {"role": "user", "content": content}

    async def _drain_injections(
        self,
        spec: AgentRunSpec,
        *,
        terminal: bool = False,
    ) -> list[dict[str, Any]]:
        """Drain one pending-input snapshot via the injection callback."""
        callback = (
            spec.terminal_injection_callback
            if terminal
            else spec.injection_callback
        )
        if callback is None:
            return []
        try:
            items = await callback()
        except Exception:
            logger.exception("injection_callback failed")
            return []
        if not items:
            return []
        injected_messages: list[dict[str, Any]] = []
        for item in items:
            if item is None:
                continue
            if isinstance(item, dict):
                message_item = cast(dict[str, Any], item)
                if message_item.get("role") == "user" and "content" in message_item:
                    if self._has_injection_content(message_item.get("content")):
                        injected_messages.append(message_item)
                continue
            content = getattr(item, "content") if hasattr(item, "content") else str(item)
            if self._has_injection_content(content):
                injected_messages.append({"role": "user", "content": content})
        return injected_messages

    @staticmethod
    def _has_injection_content(content: Any) -> bool:
        if content is None:
            return False
        if isinstance(content, str):
            return bool(content.strip())
        if isinstance(content, list):
            return bool(cast(list[Any], content))
        return True

    async def run(self, spec: AgentRunSpec) -> AgentRunResult:
        hook = spec.hook or AgentHook()
        messages, compaction = self._initial_transcript_and_compaction(spec)
        context = AgentRunHookContext(messages=deepcopy(messages))
        llm_usage_source_token = bind_llm_usage_source(
            spec.llm_usage_source or source_from_session_key(spec.session_key)
        )

        try:
            await hook.before_run(context)
            result = await self._run_core(spec, hook, messages, compaction)
        except asyncio.CancelledError as exc:
            context.messages = deepcopy(messages)
            context.stop_reason = "cancelled"
            context.error = None
            context.exception = exc
            raise
        except Exception as exc:
            context.messages = deepcopy(messages)
            context.stop_reason = "error"
            context.error = f"Error: {type(exc).__name__}: {exc}"
            context.exception = exc
            await hook.on_error(context)
            raise
        else:
            context.messages = deepcopy(result.messages)
            context.final_content = result.final_content
            context.tools_used = list(result.tools_used)
            context.usage = result.usage
            context.stop_reason = result.stop_reason
            context.error = result.error
            context.tool_events = deepcopy(result.tool_events)
            context.had_injections = result.had_injections
            context.exception = None
            if context.error is not None:
                await hook.on_error(context)
            await hook.after_run(context)
            return result
        finally:
            try:
                context.messages = deepcopy(messages)
                if context.exception is None:
                    await hook.on_finally(context)
                else:
                    try:
                        await hook.on_finally(context)
                    except Exception:
                        logger.exception(
                            "AgentHook.on_finally error after {}",
                            context.stop_reason or "run exception",
                        )
            finally:
                reset_llm_usage_source(llm_usage_source_token)

    @staticmethod
    def _initial_transcript_and_compaction(
        spec: AgentRunSpec,
    ) -> tuple[list[dict[str, Any]], ContextCompactionState | None]:
        """Build the initial transcript and its optional compaction state."""
        transcript_input = spec.transcript_input
        if transcript_input is not None:
            if spec.initial_messages is not None:
                raise ValueError("provide either transcript_input or initial_messages, not both")
            transcript_builder = spec.transcript_builder
            if transcript_builder is None:
                raise ValueError("transcript_builder is required with transcript_input")
            return ContextCompactionState.from_transcript(
                transcript_input,
                transcript_builder,
                spec.consolidate_history,
                spec.consolidate_provider_compaction,
            )
        if spec.initial_messages is None:
            raise ValueError("initial_messages is required without transcript_input")
        if spec.consolidate_history is not None:
            raise ValueError("consolidate_history requires transcript_input")
        return list(spec.initial_messages), None

    async def _run_core(
        self,
        spec: AgentRunSpec,
        hook: AgentHook,
        messages: list[dict[str, Any]],
        compaction: ContextCompactionState | None,
    ) -> AgentRunResult:
        final_content: str | None = None
        tools_used: list[str] = []
        usage: LLMUsage | None = None
        round_usages: list[LLMUsage] = []
        error: str | None = None
        failure_error_kind: str | None = None
        stop_reason = "completed"
        tool_events: list[dict[str, str]] = []
        external_lookup_counts: dict[str, int] = {}
        # Per-turn throttle for repeated attempts against the same outside target.
        workspace_violation_counts: dict[str, int] = {}
        # I5 hard ceiling on permission-policy denials; separate from the throttle above.
        policy_denials = PolicyDenialBudget(limit=max(1, spec.max_policy_denials))
        tool_errors = ToolErrorCount(limit=spec.max_tool_errors)
        empty_content_retries = 0
        # Segments from one uninterrupted length-recovery chain. Tool work or
        # injected user input starts a new logical answer and clears the chain.
        length_recovery_parts: list[str] = []
        pending_length_segment: tuple[AgentHookContext, str] | None = None
        had_injections = False
        injection_cycles = 0
        consecutive_failed_tool_iterations = 0
        reflection_injected = False
        pending_stream_content: str | None = None
        conversation_state = ProviderConversationStateController(
            provider=spec.runtime.provider,
            model=spec.runtime.model,
            messages=messages,
            state=spec.provider_state,
            session_id=spec.session_key,
        )
        governance_config = ContextGovernanceConfig(
            provider=spec.runtime.provider,
            model=spec.runtime.model,
            tools=spec.tools,
            workspace=spec.workspace,
            session_key=spec.session_key,
            max_tool_result_chars=spec.max_tool_result_chars,
            context_window_tokens=spec.runtime.context_window_tokens,
            max_tokens=spec.runtime.generation.max_tokens,
        )
        request_state = ModelRequestState(
            config=governance_config,
            conversation=conversation_state,
            compaction=compaction,
            events=spec.events,
        )

        def switch_runtime(updated_runtime: LLMRuntime) -> None:
            """Switch the next request without discarding transcript/tool results."""
            nonlocal conversation_state
            spec.runtime = updated_runtime
            conversation_state = ProviderConversationStateController(
                provider=updated_runtime.provider,
                model=updated_runtime.model,
                messages=messages,
                session_id=spec.session_key,
            )
            request_state.conversation = conversation_state
            governance_config.provider = updated_runtime.provider
            governance_config.model = updated_runtime.model
            governance_config.context_window_tokens = updated_runtime.context_window_tokens
            governance_config.max_tokens = updated_runtime.generation.max_tokens
            request_state.messages = None
            request_state.tool_definitions = None
            request_state.usage = None
            request_state.provider_compaction_applied = False

        async def end_length_segment(*, interrupted: bool) -> None:
            nonlocal pending_length_segment
            if pending_length_segment is None:
                return
            segment_context, segment_content = pending_length_segment
            pending_length_segment = None
            if interrupted:
                length_recovery_parts.clear()
            else:
                messages.append(build_length_recovery_message(segment_content))
            if hook.wants_streaming():
                segment_context.stream_continues_current_message = not interrupted
                await hook.on_stream_end(segment_context, resuming=True)

        for iteration in range(spec.max_iterations):
            if spec.requested_preset_callback is not None:
                requested_preset = spec.requested_preset_callback()
                if requested_preset is not None:
                    spec.requested_preset = requested_preset
            updated_runtime = (
                spec.runtime_update_callback()
                if spec.runtime_update_callback is not None
                else None
            )
            if updated_runtime is not None and (
                updated_runtime.provider is not spec.runtime.provider
                or updated_runtime.model != spec.runtime.model
            ):
                # A model-selection tool may change the next model call while a task is
                # running. Keep the transcript (including completed tool results), and
                # discard opaque provider state that belongs to the previous model.
                switch_runtime(updated_runtime)
            # The session inbox cuts a finite snapshot before every model call.
            # This includes follow-ups that arrived before the first request and
            # messages received while the previous request or tools were running.
            drained_before_request, injection_cycles = await self._try_drain_injections(
                spec,
                messages,
                None,
                injection_cycles,
                phase="before model call",
            )
            if drained_before_request:
                had_injections = True
            await end_length_segment(interrupted=drained_before_request)
            context = AgentHookContext(
                iteration=iteration,
                messages=messages,
                session_key=spec.session_key,
            )
            await hook.before_iteration(context)
            request_message_count = len(messages)
            request_messages = (
                request_state.compaction.request_messages(messages)
                if request_state.compaction is not None
                else messages
            )
            response, raw_usage = await self._request_model(
                spec,
                request_messages,
                hook,
                context,
                request_state=request_state,
                transcript=messages,
            )
            conversation_state = request_state.conversation
            assert request_state.messages is not None
            messages_for_model = request_state.messages
            conversation_state.observe_response(response, messages)
            if request_state.compaction is not None:
                request_state.compaction.accept_request(
                    messages_for_model,
                    raw_boundary=request_message_count,
                )
            context.response = response
            context.tool_calls = list(response.tool_calls)

            original_content = response.content
            reasoning_text, cleaned_content = extract_reasoning(
                response.reasoning_content,
                response.thinking_blocks,
                response.content,
            )
            response.content = cleaned_content
            # Inline <think>-tag reasoning is stripped from content above; copy
            # it into reasoning_content so it persists to session history like
            # native reasoning does (otherwise it vanishes after display).
            if reasoning_text and not response.reasoning_content and not response.thinking_blocks:
                response.reasoning_content = reasoning_text
            round_usages.append(raw_usage)
            context.usage = raw_usage
            usage = self._merge_usage(usage, raw_usage)
            if reasoning_text and not context.streamed_reasoning:
                await hook.emit_reasoning(reasoning_text)
                await hook.emit_reasoning_end()
                context.streamed_reasoning = True

            if response.should_execute_tools:
                tool_calls = list(response.tool_calls)
                ask_index = next((i for i, tc in enumerate(tool_calls) if tc.name == "ask_user"), None)
                if ask_index is not None:
                    tool_calls = tool_calls[: ask_index + 1]
                context.tool_calls = list(tool_calls)
                if hook.wants_streaming():
                    await hook.on_stream_end(context, resuming=True)

                assistant_message = build_assistant_message(
                    response.content or "",
                    tool_calls=[tc.to_openai_tool_call() for tc in tool_calls],
                    reasoning_content=response.reasoning_content,
                    thinking_blocks=response.thinking_blocks,
                )
                assistant_message = conversation_state.project_response_message(
                    assistant_message,
                    response,
                )
                messages.append(_stamped(assistant_message))
                await self._emit_checkpoint(
                    spec,
                    {
                        "phase": "awaiting_tools",
                        "iteration": iteration,
                        "model": spec.runtime.model,
                        "assistant_message": assistant_message,
                        "completed_tool_results": [],
                        "pending_tool_calls": [tc.to_openai_tool_call() for tc in tool_calls],
                    },
                )

                await hook.before_execute_tools(context)

                # moeka: keep the 3-tuple contract (results, events, fatal_error)
                # via our own _execute_tools/_run_tool rather than upstream's
                # extracted nanobot.agent.tools.execution.execute_tool_calls
                # (2-tuple) — AskUserInterrupt propagation and the exec_guard
                # denial-escalation classification (deny/allow-pattern hits)
                # both depend on the fatal_error slot upstream's version drops.
                results, new_events, fatal_error = await self._execute_tools(
                    spec,
                    tool_calls,
                    external_lookup_counts,
                    workspace_violation_counts,
                    hook,
                    context,
                    model_messages=messages_for_model,
                    compacted_tool_results=request_state.compacted_tool_results,
                    policy_denials=policy_denials,
                    tool_errors=tool_errors,
                )
                tool_events.extend(new_events)
                tools_used.extend(
                    tool_call.name
                    for tool_call, event in zip(response.tool_calls, new_events)
                    if event.get("status") == "ok"
                )
                context.tool_results = list(results)
                context.tool_events = list(new_events)
                completed_tool_results: list[dict[str, Any]] = []
                for tool_call, result in zip(tool_calls, results):
                    if isinstance(fatal_error, AskUserInterrupt) and tool_call.name == "ask_user":
                        continue
                    tool_message = {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "name": tool_call.name,
                        "content": self.context_governor.normalize_tool_result(
                            governance_config,
                            tool_call.id,
                            tool_call.name,
                            result,
                        ),
                    }
                    tool_message = _stamped(tool_message)
                    messages.append(tool_message)
                    completed_tool_results.append(tool_message)
                if fatal_error is not None:
                    if isinstance(fatal_error, AskUserInterrupt):
                        final_content = fatal_error.question
                        stop_reason = "ask_user"
                        context.final_content = final_content
                        context.stop_reason = stop_reason
                        context.ask_user_options = list(fatal_error.options)
                        if hook.wants_streaming():
                            await hook.on_stream_end(context, resuming=False)
                        await hook.after_iteration(context)
                        break
                    error = f"Error: {type(fatal_error).__name__}: {fatal_error}"
                    final_content = error
                    stop_reason = "tool_error"
                    self._append_final_message(messages, final_content)
                    context.final_content = final_content
                    context.error = error
                    context.stop_reason = stop_reason
                    await hook.after_iteration(context)
                    should_continue, injection_cycles = await self._try_drain_injections(
                        spec, messages, None, injection_cycles,
                        phase="after tool error",
                    )
                    if should_continue:
                        had_injections = True
                        length_recovery_parts.clear()
                        continue
                    break
                checkpoint_model_messages = (
                    self.context_governor.prepare_messages_for_model(
                        governance_config,
                        messages,
                    )
                    if response.provider_state is not None
                    else None
                )
                await self._emit_checkpoint(
                    spec,
                    {
                        "phase": "tools_completed",
                        "iteration": iteration,
                        "model": spec.runtime.model,
                        "assistant_message": assistant_message,
                        "completed_tool_results": completed_tool_results,
                        "pending_tool_calls": [],
                        "provider_state": conversation_state.checkpoint(
                            messages,
                            model_messages=checkpoint_model_messages,
                        ),
                    },
                )
                empty_content_retries = 0
                length_recovery_parts.clear()

                # Tool-failure reflection: after N consecutive iterations where
                # every tool call failed, inject one "stop and reassess" note.
                if new_events and all(e.get("status") == "error" for e in new_events):
                    consecutive_failed_tool_iterations += 1
                else:
                    consecutive_failed_tool_iterations = 0
                threshold = spec.limits.tool_failure_reflection_threshold
                if (
                    threshold > 0
                    and not reflection_injected
                    and consecutive_failed_tool_iterations >= threshold
                ):
                    messages.append(
                        build_tool_failure_reflection_message(
                            consecutive_failed_tool_iterations
                        )
                    )
                    reflection_injected = True
                    logger.info(
                        "Injected tool-failure reflection after {} failed iterations for {}",
                        consecutive_failed_tool_iterations,
                        spec.session_key or "default",
                    )

                if policy_denials.exhausted:
                    # I5: the permission policy keeps saying no; retrying cannot help.
                    # Ends the turn through the same finalization as max_iterations.
                    stop_reason = "policy_denials"
                    context.stop_reason = stop_reason
                    logger.warning(
                        "Stopping turn for {}: {} tool calls denied by the permission "
                        "policy (limit {})",
                        spec.session_key or "default",
                        policy_denials.count,
                        policy_denials.limit,
                    )
                    await hook.after_iteration(context)
                    break
                if tool_errors.exhausted:
                    # Spec 006 K4: the declared tool-error ceiling. Decided after the
                    # ask_user and policy_denials stops and before the iteration budget;
                    # ends the turn without another model call (no budget finalization).
                    assert tool_errors.limit is not None
                    stop_reason = "tool_error"
                    error = (
                        f"max_tool_errors: {tool_errors.count} tool errors "
                        f"(limit {tool_errors.limit})"
                    )
                    final_content = tool_error_stop_message(tool_events, tool_errors.count, tool_errors.limit)
                    context.final_content = final_content
                    context.error = error
                    context.stop_reason = stop_reason
                    self._append_final_message(messages, final_content)
                    if hook.wants_streaming():
                        await hook.on_stream_end(context, resuming=False)
                    logger.warning(
                        "Stopping turn for {}: {}", spec.session_key or "default", error,
                    )
                    await hook.after_iteration(context)
                    break
                await hook.after_iteration(context)
                continue

            if response.has_tool_calls:
                logger.warning(
                    "Ignoring tool calls under finish_reason='{}' for {}",
                    response.finish_reason,
                    spec.session_key or "default",
                )

            clean = hook.finalize_content(context, response.content)
            if (
                response.finish_reason
                not in {"error", "length", "refusal", "content_filter"}
                and is_blank_text(clean)
            ):
                empty_content_retries += 1
                if empty_content_retries < spec.limits.max_empty_retries:
                    logger.warning(
                        "Empty response on turn {} for {} ({}/{}); retrying",
                        iteration,
                        spec.session_key or "default",
                        empty_content_retries,
                        spec.limits.max_empty_retries,
                    )
                    if hook.wants_streaming():
                        await hook.on_stream_end(context, resuming=False)
                    await hook.after_iteration(context)
                    continue
                logger.warning(
                    "Empty response on turn {} for {} after {} retries; attempting finalization",
                    iteration,
                    spec.session_key or "default",
                    empty_content_retries,
                )
                if hook.wants_streaming():
                    await hook.on_stream_end(context, resuming=False)
                response = await self._request_finalization_retry(
                    spec,
                    messages_for_model,
                    request_state=request_state,
                    transcript=messages,
                )
                retry_usage = self._record_request_usage(spec, request_state, response)
                round_usages.append(retry_usage)
                usage = self._merge_usage(usage, retry_usage)
                raw_usage = self._merge_usage(raw_usage, retry_usage)
                context.response = response
                context.usage = raw_usage
                context.tool_calls = list(response.tool_calls)
                original_content = response.content
                clean = hook.finalize_content(context, response.content)

            if response.finish_reason == "length":
                if len(length_recovery_parts) < spec.limits.max_length_recoveries:
                    length_recovery_parts.append(
                        _restore_outer_whitespace(clean or "", original_content)
                    )
                    logger.info(
                        "Output truncated on turn {} for {} ({}/{}); continuing",
                        iteration,
                        spec.session_key or "default",
                        len(length_recovery_parts),
                        spec.limits.max_length_recoveries,
                    )
                    messages.append(conversation_state.project_response_message(
                        build_assistant_message(
                            clean,
                            reasoning_content=response.reasoning_content,
                            thinking_blocks=response.thinking_blocks,
                        ),
                        response,
                    ))
                    # The next input snapshot decides whether to continue this
                    # answer or close its stream before answering a new question.
                    pending_length_segment = (context, clean or "")
                    await hook.after_iteration(context)
                    continue

            # Some streaming providers recover with a complete response but no
            # content deltas. When an earlier length segment is already visible,
            # emit this terminal segment into the same stream; otherwise the
            # regular full response would duplicate the visible prefix.
            if (
                length_recovery_parts
                and hook.wants_streaming()
                and not context.streamed_content
                and response.finish_reason != "error"
                and not is_blank_text(clean)
            ):
                await hook.on_stream(
                    context,
                    _restore_outer_whitespace(clean or "", original_content),
                )
                context.streamed_content = True

            assistant_message: dict[str, Any] | None = None
            if response.finish_reason != "error" and not is_blank_text(clean):
                assistant_message = build_assistant_message(
                    clean,
                    reasoning_content=response.reasoning_content,
                    thinking_blocks=response.thinking_blocks,
                )
                assistant_message = conversation_state.project_response_message(
                    assistant_message,
                    response,
                )
                assistant_message = _stamped(assistant_message)

            # Check for mid-turn injections BEFORE signaling stream end.
            # If injections are found we keep the stream alive (resuming=True)
            # so streaming channels don't prematurely finalize the card.
            can_make_followup_request = (
                iteration + 1 < spec.max_iterations
                or spec.finalize_on_max_iterations
            )
            should_continue, injection_cycles = await self._try_drain_injections(
                spec, messages, assistant_message, injection_cycles,
                conversation_state=conversation_state,
                phase="after final response",
                iteration=iteration,
                allow_continuation=(
                    response.finish_reason not in {"refusal", "content_filter"}
                ),
                wait_at_terminal=(
                    assistant_message is not None
                    and response.finish_reason
                    not in {"error", "length", "refusal", "content_filter"}
                ),
                drain_callback=can_make_followup_request,
            )
            if should_continue:
                had_injections = True

            if hook.wants_streaming():
                await hook.on_stream_end(context, resuming=should_continue)

            if should_continue:
                length_recovery_parts.clear()
                await hook.after_iteration(context)
                continue

            if response.finish_reason == "error":
                if LLMProvider.is_arrearage_response(response):
                    final_content = _ARREARAGE_ERROR_MESSAGE
                else:
                    final_content = clean or spec.error_message or _DEFAULT_ERROR_MESSAGE
                stop_reason = "error"
                error = final_content
                self._append_model_error_placeholder(messages)
                context.final_content = final_content
                context.error = error
                context.stop_reason = stop_reason
                await hook.after_iteration(context)
                should_continue, injection_cycles = await self._try_drain_injections(
                    spec, messages, None, injection_cycles,
                    phase="after LLM error",
                    drain_callback=can_make_followup_request,
                )
                if should_continue:
                    had_injections = True
                    length_recovery_parts.clear()
                    continue
                failure_error_kind = LLMProvider.public_error_kind(response)
                break
            if is_blank_text(clean):
                final_content = EMPTY_FINAL_RESPONSE_MESSAGE
                stop_reason = "empty_final_response"
                error = final_content
                self._append_final_message(messages, final_content)
                context.final_content = final_content
                context.error = error
                context.stop_reason = stop_reason
                await hook.after_iteration(context)
                should_continue, injection_cycles = await self._try_drain_injections(
                    spec, messages, None, injection_cycles,
                    phase="after empty response",
                    drain_callback=can_make_followup_request,
                )
                if should_continue:
                    had_injections = True
                    length_recovery_parts.clear()
                    continue
                break

            messages.append(
                assistant_message
                or conversation_state.project_response_message(
                    build_assistant_message(
                        clean,
                        reasoning_content=response.reasoning_content,
                        thinking_blocks=response.thinking_blocks,
                    ),
                    response,
                )
            )
            await self._emit_checkpoint(
                spec,
                {
                    "phase": "final_response",
                    "iteration": iteration,
                    "model": spec.runtime.model,
                    "assistant_message": messages[-1],
                    "completed_tool_results": [],
                    "pending_tool_calls": [],
                    "provider_state": conversation_state.checkpoint(messages),
                },
            )
            if length_recovery_parts:
                final_content = (
                    "".join(length_recovery_parts)
                    + _restore_outer_whitespace(clean or "", original_content)
                ).strip()
            else:
                final_content = clean
            context.final_content = final_content
            context.stop_reason = stop_reason
            await hook.after_iteration(context)
            break
        else:
            stop_reason = "max_iterations"

        if stop_reason in BUDGET_STOP_REASONS:
            (
                final_content,
                pending_stream_content,
                usage,
                drained_at_budget,
                injection_cycles,
            ) = await self._finish_budget_exhausted(
                spec,
                hook,
                messages,
                usage,
                stop_reason=stop_reason,
                request_state=request_state,
                round_usages=round_usages,
                length_recovery_parts=length_recovery_parts,
                injection_cycles=injection_cycles,
                end_length_segment=end_length_segment,
            )
            if drained_at_budget:
                had_injections = True

        return AgentRunResult(
            final_content=final_content,
            messages=messages,
            tools_used=tools_used,
            usage=usage,
            round_usages=round_usages,
            stop_reason=stop_reason,
            error=error,
            failure_error_kind=failure_error_kind,
            tool_events=tool_events,
            had_injections=had_injections,
            pending_stream_content=pending_stream_content,
            provider_state=conversation_state.finish(messages),
            summary_checkpoint=(
                request_state.compaction.summary_checkpoint
                if request_state.compaction is not None
                else None
            ),
            provider_compaction_applied=request_state.provider_compaction_applied,
        )

    def _build_request_kwargs(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "messages": messages,
            "tools": tools,
            "model": spec.runtime.model,
            "retry_mode": spec.provider_retry_mode,
        }
        generation = spec.runtime.generation
        kwargs["temperature"] = generation.temperature
        kwargs["max_tokens"] = generation.max_tokens
        kwargs["reasoning_effort"] = generation.reasoning_effort
        return kwargs

    async def _request_model(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        hook: AgentHook,
        context: AgentHookContext,
        *,
        request_state: ModelRequestState,
        malformed_retry: bool = False,
        transcript: list[dict[str, Any]] | None,
    ) -> tuple[LLMResponse, LLMUsage]:
        tool_definitions = spec.tools.get_definitions()
        try:
            messages, provider_context = await self.context_governor.prepare_request(
                request_state,
                messages,
                tool_definitions=tool_definitions,
                transcript=transcript,
            )
        except ContextWindowExceededError:
            fallback_runtime = (
                spec.context_overflow_fallback_callback(spec.runtime)
                if spec.context_overflow_fallback_callback is not None
                else None
            )
            if fallback_runtime is None or fallback_runtime is spec.runtime:
                raise
            logger.warning(
                "Model '{}' cannot fit the request in its context window; falling back to '{}'",
                spec.runtime.model,
                fallback_runtime.model,
            )
            spec.fallback_reason = "context_window"
            spec.runtime = fallback_runtime
            fallback_conversation = ProviderConversationStateController(
                provider=fallback_runtime.provider,
                model=fallback_runtime.model,
                messages=messages,
                session_id=spec.session_key,
            )
            request_state.conversation = fallback_conversation
            request_state.config.provider = fallback_runtime.provider
            request_state.config.model = fallback_runtime.model
            request_state.config.context_window_tokens = fallback_runtime.context_window_tokens
            request_state.config.max_tokens = fallback_runtime.generation.max_tokens
            request_state.messages = None
            request_state.tool_definitions = None
            request_state.usage = None
            request_state.provider_compaction_applied = False
            if messages and messages[0].get("role") == "system":
                content = messages[0].get("content")
                notice = (
                    "The selected GPU context was too small for this request, so you are "
                    "continuing on Luna. Briefly tell the user about this fallback in your reply."
                )
                messages[0] = {
                    **messages[0],
                    "content": f"{content}\n\n{notice}" if isinstance(content, str) else notice,
                }
            return await self._request_model(
                spec,
                messages,
                hook,
                context,
                request_state=request_state,
                malformed_retry=malformed_retry,
                transcript=transcript,
            )
        provider_context = _with_turn_extras(provider_context)

        kwargs = self._build_request_kwargs(
            spec,
            messages,
            tools=tool_definitions,
        )
        wants_streaming = hook.wants_streaming()

        active_hosted_tools: dict[str, dict[str, Any]] = {}
        native_reasoning_open = False
        native_reasoning_close_task: asyncio.Task[None] | None = None
        request_started_at = 0.0
        first_output_at: float | None = None
        generation_started_at: float | None = None
        generation_elapsed_s = 0.0

        def _generation_delta(delta: str) -> None:
            nonlocal first_output_at, generation_started_at
            if not delta:
                return
            now = time.perf_counter()
            if first_output_at is None:
                first_output_at = now
            if generation_started_at is None:
                generation_started_at = now

        def _pause_generation() -> None:
            nonlocal generation_elapsed_s, generation_started_at
            if generation_started_at is None:
                return
            generation_elapsed_s += max(0.0, time.perf_counter() - generation_started_at)
            generation_started_at = None

        async def _close_native_reasoning() -> None:
            nonlocal native_reasoning_open, native_reasoning_close_task
            if native_reasoning_close_task is None:
                if not native_reasoning_open:
                    return
                native_reasoning_open = False
                native_reasoning_close_task = asyncio.create_task(
                    hook.emit_reasoning_end()
                )

            close_task = native_reasoning_close_task
            cancellation: asyncio.CancelledError | None = None
            while not close_task.done():
                try:
                    await asyncio.shield(close_task)
                except asyncio.CancelledError as exc:
                    cancellation = cancellation or exc
            try:
                close_task.result()
            finally:
                if native_reasoning_close_task is close_task:
                    native_reasoning_close_task = None
            if cancellation is not None:
                raise cancellation

        async def _provider_tool_event(event: dict[str, Any]) -> None:
            if event.get("kind") != "hosted_tool":
                return
            await _close_native_reasoning()
            await hook.on_provider_tool_event(context, event)
            call_id = event.get("call_id")
            if not call_id:
                return
            call_id = str(call_id)
            if event.get("phase") == "start":
                active_hosted_tools[call_id] = dict(event)
            elif event.get("phase") in {"end", "error"}:
                active_hosted_tools.pop(call_id, None)


        if wants_streaming:
            thinking_buf = ""

            async def _stream(delta: str) -> None:
                _generation_delta(delta)
                if delta:
                    context.streamed_content = True
                    await _close_native_reasoning()
                await hook.on_stream(context, delta)

            async def _thinking(delta: str) -> None:
                nonlocal native_reasoning_open, thinking_buf
                if not delta:
                    return
                _generation_delta(delta)
                prev_clean = strip_reasoning_tags(thinking_buf)
                thinking_buf += delta
                new_clean = strip_reasoning_tags(thinking_buf)
                incremental = new_clean[len(prev_clean):]
                if incremental:
                    context.streamed_reasoning = True
                    native_reasoning_open = True
                    await hook.emit_reasoning(incremental)

            async def _stream_recover() -> None:
                _pause_generation()
                await _close_native_reasoning()
                await hook.on_stream_end(context, resuming=True)

            coro = spec.runtime.provider.chat_stream_with_retry(
                **kwargs,
                provider_context=provider_context,
                on_content_delta=_stream,
                on_thinking_delta=_thinking,
                on_tool_call_delta=_provider_tool_event,
                on_stream_recover=_stream_recover,
            )
        else:
            coro = spec.runtime.provider.chat_stream_with_retry(
                **kwargs,
                provider_context=provider_context,
            )

        # Providers bound the wait for each stream event, including reasoning and tool deltas.
        request_started_at = time.perf_counter()
        from nanobot.llm_usage.context import llm_usage_attribution

        try:
            with llm_usage_attribution(
                requested_preset=spec.requested_preset,
                fallback_reason=spec.fallback_reason,
                instance_uuid=spec.instance_uuid,
            ):
                response = await coro
        except asyncio.CancelledError:
            _pause_generation()
            await _close_native_reasoning()
            raise
        _pause_generation()
        await _close_native_reasoning()
        if first_output_at is not None:
            response.ttft_ms = max(0, round((first_output_at - request_started_at) * 1000))
        if generation_elapsed_s > 0:
            response.generation_ms = max(1, round(generation_elapsed_s * 1000))
        await self.context_governor.summarize_provider_compaction(
            request_state,
            response,
            current_request_boundary=(len(transcript) if transcript is not None else None),
        )
        request_state.provider_compaction_applied |= response.provider_compaction_applied
        round_usage = self._record_request_usage(spec, request_state, response)
        # chat_stream_with_retry may recover internally, so only fail unfinished
        # hosted calls after the provider returns its final error response.
        if response.finish_reason == "error":
            for event in list(active_hosted_tools.values()):
                await _provider_tool_event({
                    **event,
                    "phase": "error",
                    "result": None,
                    "error": response.content
                    or "Model request failed before the provider-hosted tool completed.",
                })
        dropped, all_dropped, original_finish_reason = (
            self._drop_malformed_tool_calls(response)
        )
        if (
            all_dropped
            and original_finish_reason in ("tool_calls", "function_call")
            and not malformed_retry
        ):
            logger.warning(
                "Retrying LLM request after all {} malformed tool call(s) were dropped",
                dropped,
            )
            retry_messages = self._malformed_tool_call_retry_messages(
                messages, response.content,
            )
            retry_response, retry_usage = await self._request_model(
                spec, retry_messages, hook, context,
                request_state=request_state,
                malformed_retry=True,
                transcript=None,
            )
            return retry_response, round_usage + retry_usage
        if (
            all_dropped
            and original_finish_reason in ("tool_calls", "function_call")
            and malformed_retry
        ):
            logger.warning(
                "Malformed tool calls persisted after retry; falling back to no-tools request",
            )
            fallback_messages = self._malformed_tool_call_retry_messages(
                messages, response.content,
            )
            fallback_response = await self._request_no_tools(
                spec,
                fallback_messages,
                request_state=request_state,
            )
            fallback_usage = self._record_request_usage(
                spec,
                request_state,
                fallback_response,
            )
            return fallback_response, round_usage + fallback_usage
        return response, round_usage

    @staticmethod
    def _drop_malformed_tool_calls(
        response: LLMResponse,
    ) -> tuple[int, bool, str | None]:
        """Strip tool calls whose name is missing/non-string from the response.

        Returns (dropped_count, all_dropped, original_finish_reason).

        A degenerate call (name=None or "") cannot be executed, and if it were
        persisted into the assistant message it would be replayed on every
        subsequent turn, causing upstream validation errors
        (``tool_use.name: Input should be a valid string``) that permanently
        wedge the session. Dropping it here keeps it out of execution, the
        assistant message, and the saved history in one place.
        """
        calls = getattr(response, "tool_calls", None)
        if not calls:
            return (0, False, getattr(response, "finish_reason", None))
        valid = [tc for tc in calls if tc.has_valid_name()]
        if len(valid) == len(calls):
            return (0, False, getattr(response, "finish_reason", None))
        dropped = len(calls) - len(valid)
        original_finish_reason = getattr(response, "finish_reason", None)
        logger.warning(
            "Dropped {} malformed tool call(s) with missing/non-string name "
            "from LLM response (finish_reason={!r})",
            dropped,
            original_finish_reason,
        )
        response.tool_calls = valid
        # The opaque candidate still contains every raw function_call item.
        # Advancing it after dropping even one call would replay an unmatched
        # call without a corresponding tool output on the next request.
        response.provider_state = None
        if not valid:
            response.finish_reason = "stop"
        return (dropped, not valid, original_finish_reason)

    @staticmethod
    def _malformed_tool_call_retry_messages(
        messages: list[dict[str, Any]],
        assistant_text: str | None,
    ) -> list[dict[str, Any]]:
        retry_messages = list(messages)
        note = (
            "The previous model response attempted to call tools, but every tool call "
            "was malformed: the tool_use blocks had missing or non-string tool names. "
            "Do not answer with a promise to use tools. Either call the required tools again "
            "using valid tool names from the provided tool list and JSON object inputs, or give "
            "a final answer only if no tool is required."
        )
        if assistant_text:
            note += (
                f"\n\nPrevious assistant text before the malformed calls:\n"
                f"{assistant_text}"
            )
        retry_messages.append({"role": "user", "content": note})
        return retry_messages

    async def _request_finalization_retry(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        request_state: ModelRequestState,
        transcript: list[dict[str, Any]],
    ) -> LLMResponse:
        retry_messages = self._finalization_retry_messages(messages)
        response = await self._request_no_tools(
            spec,
            retry_messages,
            request_state=request_state,
            transcript=transcript,
        )
        request_state.conversation.observe_response(
            response,
            transcript,
            adopt_candidate_state=False,
        )
        return response

    @staticmethod
    def _finalization_retry_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        retry_messages = list(messages)
        retry_messages.append(build_finalization_retry_message())
        return retry_messages

    async def _finish_budget_exhausted(
        self,
        spec: AgentRunSpec,
        hook: AgentHook,
        messages: list[dict[str, Any]],
        usage: LLMUsage | None,
        *,
        stop_reason: str,
        request_state: ModelRequestState,
        round_usages: list[LLMUsage],
        length_recovery_parts: list[str],
        injection_cycles: int,
        end_length_segment: Callable[..., Awaitable[None]],
    ) -> tuple[str, str | None, LLMUsage | None, bool, int]:
        """End a turn whose budget ran out (``stop_reason`` in ``BUDGET_STOP_REASONS``).

        - ``"max_iterations"``: the loop used every iteration.
        - ``"policy_denials"``: the I5 permission-policy denial ceiling was reached.
        - Both get identical user-facing behaviour: with
          ``spec.finalize_on_max_iterations``, drain one pending-input snapshot and
          make one no-tools finalization call with the budget-exhausted prompt;
          without it, leave pending input in the session inbox for its worker.
          Either way ``_max_iterations_fallback`` covers a missing final answer.

        Returns ``(final_content, pending_stream_content, usage, drained,
        injection_cycles)``.
        """
        drained = False
        terminal_content = None
        if spec.finalize_on_max_iterations:
            # The no-tools finalization is a real model boundary, so include
            # exactly the inputs waiting before that request. Without this
            # request, leave them in the session inbox for its worker.
            drained, injection_cycles = await self._try_drain_injections(
                spec, messages, None, injection_cycles,
                phase=f"before {stop_reason} finalization",
            )
            await end_length_segment(interrupted=drained)
            terminal_content, usage = await self._try_finalize_after_max_iterations(
                spec,
                hook,
                messages,
                usage,
                request_state=request_state,
                round_usages=round_usages,
            )
        else:
            await end_length_segment(interrupted=False)
        if terminal_content is None:
            terminal_content = self._max_iterations_fallback(spec)
        pending_stream_content: str | None = None
        if length_recovery_parts:
            terminal_tail = f"\n\n{terminal_content.lstrip()}"
            final_content = (
                "".join(length_recovery_parts).rstrip() + terminal_tail
            ).strip()
            pending_stream_content = terminal_tail
        else:
            final_content = terminal_content
        self._append_final_message(messages, terminal_content)
        return final_content, pending_stream_content, usage, drained, injection_cycles

    async def _try_finalize_after_max_iterations(
        self,
        spec: AgentRunSpec,
        hook: AgentHook,
        messages: list[dict[str, Any]],
        usage: LLMUsage | None,
        *,
        request_state: ModelRequestState,
        round_usages: list[LLMUsage],
    ) -> tuple[str | None, LLMUsage | None]:
        compaction = request_state.compaction
        request_messages = (
            compaction.request_messages(messages)
            if compaction is not None
            else messages
        )
        retry_messages = self._budget_exhausted_finalization_messages(request_messages)
        try:
            response = await self._request_no_tools(
                spec,
                retry_messages,
                request_state=request_state,
                transcript=messages if compaction is not None else None,
            )
        except Exception:
            logger.exception(
                "Budget-exhausted finalization failed for {}; using fallback",
                spec.session_key or "default",
            )
            return None, usage

        raw_usage = self._record_request_usage(spec, request_state, response)
        round_usages.append(raw_usage)
        usage = self._merge_usage(usage, raw_usage)
        if response.finish_reason == "error" or response.has_tool_calls:
            logger.warning(
                "Budget-exhausted finalization returned finish_reason='{}' "
                "with {} tool call(s) for {}; using fallback",
                response.finish_reason,
                len(response.tool_calls),
                spec.session_key or "default",
            )
            return None, usage

        context = AgentHookContext(
            iteration=spec.max_iterations,
            messages=messages,
            response=response,
            usage=raw_usage,
            session_key=spec.session_key,
        )
        clean = hook.finalize_content(context, response.content)
        if is_blank_text(clean):
            return None, usage
        return clean, usage

    async def _request_no_tools(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        *,
        request_state: ModelRequestState,
        transcript: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        messages, provider_context = await self.context_governor.prepare_request(
            request_state,
            messages,
            tool_definitions=None,
            transcript=transcript,
        )
        provider_context = _with_turn_extras(provider_context)
        kwargs = self._build_request_kwargs(
            spec,
            messages,
            tools=None,
        )
        response = await spec.runtime.provider.chat_stream_with_retry(
            **kwargs,
            provider_context=provider_context,
        )
        await self.context_governor.summarize_provider_compaction(
            request_state,
            response,
            current_request_boundary=(len(transcript) if transcript is not None else None),
        )
        request_state.provider_compaction_applied |= response.provider_compaction_applied
        return response

    @staticmethod
    def _budget_exhausted_finalization_messages(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        retry_messages = list(messages)
        retry_messages.append(build_budget_exhausted_finalization_message())
        return retry_messages

    @staticmethod
    def _max_iterations_fallback(spec: AgentRunSpec) -> str:
        if spec.max_iterations_message:
            return spec.max_iterations_message.format(
                max_iterations=spec.max_iterations,
            )
        return render_template(
            "agent/max_iterations_message.md",
            strip=True,
            max_iterations=spec.max_iterations,
        )

    def _usage_or_estimate(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        response: LLMResponse,
        *,
        tool_definitions: list[dict[str, Any]] | None,
    ) -> LLMUsage:
        usage = response.usage
        if response.finish_reason == "error":
            if usage is None or usage.total_tokens == 0:
                usage = LLMUsage.empty_request()
        elif usage is None or usage.total_tokens == 0:
            usage = self._estimate_response_usage(
                spec,
                messages,
                response,
                tool_definitions=tool_definitions,
            )
        return usage.with_timing(
            generation_ms=response.generation_ms,
            ttft_ms=response.ttft_ms,
        )

    def _record_request_usage(
        self,
        spec: AgentRunSpec,
        state: ModelRequestState,
        response: LLMResponse,
    ) -> LLMUsage:
        assert state.messages is not None
        state.usage = self._usage_or_estimate(
            spec,
            state.messages,
            response,
            tool_definitions=state.tool_definitions,
        )
        return state.usage

    def _estimate_response_usage(
        self,
        spec: AgentRunSpec,
        messages: list[dict[str, Any]],
        response: LLMResponse,
        *,
        tool_definitions: list[dict[str, Any]] | None,
    ) -> LLMUsage:
        prompt_tokens, _ = estimate_prompt_tokens_chain(
            spec.runtime.provider,
            spec.runtime.model,
            messages,
            tool_definitions,
        )
        assistant_message = build_assistant_message(
            response.content or "",
            tool_calls=[tc.to_openai_tool_call() for tc in response.tool_calls],
            reasoning_content=response.reasoning_content,
            thinking_blocks=response.thinking_blocks,
        )
        completion_tokens = estimate_message_tokens(assistant_message)
        return LLMUsage.estimated(
            input_tokens=max(0, prompt_tokens),
            output_tokens=max(0, completion_tokens),
        )

    @staticmethod
    def _merge_usage(
        left: LLMUsage | None,
        right: LLMUsage | None,
    ) -> LLMUsage | None:
        if left is None:
            return right
        if right is None:
            return left
        return left + right

    async def _execute_tools(
        self,
        spec: AgentRunSpec,
        tool_calls: list[ToolCallRequest],
        external_lookup_counts: dict[str, int],
        workspace_violation_counts: dict[str, int],
        hook: AgentHook | None = None,
        context: AgentHookContext | None = None,
        model_messages: list[dict[str, Any]] | None = None,
        compacted_tool_results: set[str] | None = None,
        *,
        policy_denials: PolicyDenialBudget | None = None,
        tool_errors: ToolErrorCount | None = None,
    ) -> tuple[list[Any], list[dict[str, str]], BaseException | None]:
        hook = hook or AgentHook()
        context = context or AgentHookContext(iteration=0, messages=[])

        @cache
        def read_results() -> dict[str, str]:
            """Index once, on the first read-dedup check in this batch."""
            return {
                message["tool_call_id"]: message["content"]
                for message in model_messages or []
                if message.get("role") == "tool"
                and isinstance(message.get("tool_call_id"), str)
                and isinstance(message.get("content"), str)
                and message["tool_call_id"] not in (compacted_tool_results or ())
            }

        batches = self._partition_tool_batches(spec, tool_calls)
        tool_results: list[tuple[Any, dict[str, str], BaseException | None]] = []
        for batch in batches:
            if spec.concurrent_tools and len(batch) > 1:
                batch_results = await asyncio.gather(*(
                    self._run_tool(
                        spec,
                        tool_call,
                        external_lookup_counts,
                        workspace_violation_counts,
                        hook,
                        context,
                        read_results,
                        policy_denials=policy_denials,
                        tool_errors=tool_errors,
                    )
                    for tool_call in batch
                ))
                tool_results.extend(batch_results)
            else:
                batch_results: list[tuple[Any, dict[str, str], BaseException | None]] = []
                for tool_call in batch:
                    result = await self._run_tool(
                        spec,
                        tool_call,
                        external_lookup_counts,
                        workspace_violation_counts,
                        hook,
                        context,
                        read_results,
                        policy_denials=policy_denials,
                        tool_errors=tool_errors,
                    )
                    tool_results.append(result)
                    batch_results.append(result)
                    if isinstance(result[2], AskUserInterrupt):
                        break
            if any(isinstance(error, AskUserInterrupt) for _, _, error in batch_results):
                break

        results: list[Any] = []
        events: list[dict[str, str]] = []
        fatal_error: BaseException | None = None
        for result, event, error in tool_results:
            results.append(result)
            events.append(event)
            if error is not None and fatal_error is None:
                fatal_error = error
        return results, events, fatal_error

    async def _run_tool(
        self,
        spec: AgentRunSpec,
        tool_call: ToolCallRequest,
        external_lookup_counts: dict[str, int],
        workspace_violation_counts: dict[str, int],
        hook: AgentHook | None = None,
        context: AgentHookContext | None = None,
        read_results: Callable[[], dict[str, str]] | None = None,
        *,
        policy_denials: PolicyDenialBudget | None = None,
        tool_errors: ToolErrorCount | None = None,
    ) -> tuple[Any, dict[str, str], BaseException | None]:
        # Everything up to the gate verdict (and its policy_denials.record()) is
        # synchronous: no await may be added before the gate, or concurrent batches
        # could overshoot the I5 ceiling.
        hook = hook or AgentHook()
        context = context or AgentHookContext(iteration=0, messages=[])
        if policy_denials is not None and policy_denials.exhausted:
            return self._skip_after_policy_ceiling(tool_call, policy_denials)
        hint = "\n\n[Analyze the error above and try a different approach.]"
        lookup_error = repeated_external_lookup_error(
            tool_call.name,
            tool_call.arguments,
            external_lookup_counts,
        )
        if lookup_error:
            event = {
                "name": tool_call.name,
                "status": "error",
                "detail": "repeated external lookup blocked",
            }
            return lookup_error + hint, event, None
        prepare_call = cast(
            Callable[[str, Any], object] | None,
            getattr(spec.tools, "prepare_call", None),
        )
        tool, params, prep_error = None, tool_call.arguments, None
        if callable(prepare_call):
            prepared = prepare_call(tool_call.name, tool_call.arguments)
            if isinstance(prepared, tuple):
                prepared_tuple = cast(tuple[object, ...], prepared)
                if len(prepared_tuple) == 3:
                    tool, params, prep_error = cast(tuple[Any, Any, str | None], prepared_tuple)
        if prep_error:
            from nanobot.kernel.gate import emit_tool_invalid

            emit_tool_invalid(
                spec.env, tool_call.name, spec.principal, prep_error, call_id=tool_call.id,
            )
            # No gate runs for this call, so awaiting here cannot split a gate verdict.
            await hook.on_tool_invalid(context, tool_call, prep_error)
            if tool_errors is not None:
                tool_errors.record()
            event = {
                "name": tool_call.name,
                "status": "error",
                "detail": prep_error.split(": ", 1)[-1][:120],
            }
            handled = self._classify_violation(
                raw_text=prep_error,
                soft_payload=prep_error + hint,
                event=event,
                tool_call=tool_call,
                workspace_violation_counts=workspace_violation_counts,
            )
            if handled is not None:
                return handled
            return prep_error + hint, event, None
        if tool is not None:
            # The gate: floors then policy, before any hook sees the call. A denied
            # call never reaches before/after_execute_tool or on_execute_tool_error.
            from nanobot.kernel.gate import gate_call

            gate = gate_call(
                tool, params, spec.principal, spec.policy, spec.env, workspace=spec.workspace,
            )
            if not gate.allowed:
                denial = gate.error_text()
                event = {
                    "name": tool_call.name,
                    "status": "error",
                    "detail": denial.split(": ", 1)[-1][:120],
                }
                if gate.policy_capability is not None and policy_denials is not None:
                    self._record_policy_denial(
                        spec,
                        tool_call,
                        policy_violation_signature(gate.policy_capability),
                        policy_denials,
                    )
                handled = self._classify_violation(
                    raw_text=denial,
                    soft_payload=denial + hint,
                    event=event,
                    tool_call=tool_call,
                    workspace_violation_counts=workspace_violation_counts,
                    policy_capability=gate.policy_capability,
                )
                if handled is not None:
                    # An escalation rewrite replaces the denial text: keep the note.
                    return self._with_deferred_note(handled) if gate.deferred else handled
                return denial + hint, event, None
        await hook.before_execute_tool(context, tool_call, tool, params)
        try:
            with (
                tool_call_context(tool_call.id),
                file_read_context(tool_call.id, read_results)
                if tool_call.name == "read_file" and read_results is not None
                else nullcontext(),
            ):
                if tool is not None:
                    result = await tool.execute(**params)
                else:
                    result = await spec.tools.execute(tool_call.name, params)
            if tool is not None:
                # Typed calls (design 5b): a result that fails the tool's output_schema
                # becomes a marked tool error here, before any hook or the model sees
                # it. (Without a prepared tool, ToolRegistry.execute already checked.)
                from nanobot.kernel.gate import validate_result

                result = validate_result(tool, result, env=spec.env, principal=spec.principal)
        except asyncio.CancelledError:
            raise
        except (Exception, AskUserInterrupt) as exc:
            # AskUserInterrupt is a BaseException (so generic handlers let it through);
            # it must be caught here to become the "ask_user" stop.
            await hook.on_execute_tool_error(context, tool_call, tool, params, exc)
            if tool_errors is not None and not isinstance(exc, AskUserInterrupt):
                tool_errors.record()
            event = {
                "name": tool_call.name,
                "status": "error",
                "detail": str(exc),
            }
            if isinstance(exc, AskUserInterrupt):
                event["status"] = "waiting"
                return "", event, exc
            payload = f"Error: {type(exc).__name__}: {exc}" + hint
            handled = self._classify_violation(
                raw_text=str(exc),
                soft_payload=payload,
                event=event,
                tool_call=tool_call,
                workspace_violation_counts=workspace_violation_counts,
                spec=spec,
                policy_denials=policy_denials,
            )
            if handled is not None:
                return self._defer_exec_guard_denial(
                    spec, tool_call, tool, params, str(exc), handled,
                )
            return payload, event, None

        if is_tool_error_result(result):
            await hook.on_execute_tool_error(context, tool_call, tool, params, result)
            if tool_errors is not None:
                tool_errors.record()
            event = {
                "name": tool_call.name,
                "status": "error",
                "detail": result.replace("\n", " ").strip()[:120],
            }
            metadata: object = getattr(result,'metadata',{})
            if isinstance(metadata,dict) and cast('dict[str, Any]', metadata).get('stop_turn') is True:
                return str(result),event,RuntimeError('I stopped after the same non-retryable tool failure was repeated. The request needs correction before it can continue.')
            handled = self._classify_violation(
                raw_text=result,
                soft_payload=result + hint,
                event=event,
                tool_call=tool_call,
                workspace_violation_counts=workspace_violation_counts,
                spec=spec,
                policy_denials=policy_denials,
            )
            if handled is not None:
                return self._defer_exec_guard_denial(
                    spec, tool_call, tool, params, str(result), handled,
                )
            return result + hint, event, None

        await hook.after_execute_tool(context, tool_call, tool, params, result)

        detail = "" if result is None else str(result)
        detail = detail.replace("\n", " ").strip()
        if not detail:
            detail = "(empty)"
        elif len(detail) > 120:
            detail = detail[:120] + "..."
        return result, {"name": tool_call.name, "status": "ok", "detail": detail}, None

    # SSRF is a hard security block at the tool boundary, but the agent turn
    # should recover conversationally instead of aborting the runtime.
    _SSRF_MARKERS: tuple[str, ...] = (
        "internal/private url detected",
        "private/internal address",
        "private address",
    )
    _SSRF_BOUNDARY_NOTE: str = (
        "This is a non-bypassable security boundary. Stop trying to access "
        "private/internal URLs. Do not retry with curl, wget, encoded IPs, "
        "alternate DNS, redirects, proxies, or another tool. Ask the user for "
        "local files, logs, screenshots, or an explicit safe public URL instead. "
        "If the user explicitly trusts this private URL, ask them to whitelist "
        "the exact IP/CIDR via tools.ssrfWhitelist."
    )

    # Non-SSRF boundary markers returned to the LLM as recoverable tool errors.
    _WORKSPACE_VIOLATION_MARKERS: tuple[str, ...] = (
        "outside the configured workspace",
        "outside allowed directory",
        "working_dir is outside",
        "working_dir could not be resolved",
        "path outside working dir",
        "path traversal detected",
        "protected internal path",
    )

    @classmethod
    def _is_ssrf_violation(cls, text: str) -> bool:
        if not text:
            return False
        lowered = text.lower()
        return any(marker in lowered for marker in cls._SSRF_MARKERS)

    @classmethod
    def _is_workspace_violation(cls, text: str) -> bool:
        """True when *text* looks like any policy boundary rejection."""
        if not text:
            return False
        lowered = text.lower()
        if cls._is_ssrf_violation(lowered):
            return True
        return any(marker in lowered for marker in cls._WORKSPACE_VIOLATION_MARKERS)

    def _classify_violation(
        self,
        *,
        raw_text: str,
        soft_payload: str,
        event: dict[str, str],
        tool_call: ToolCallRequest,
        workspace_violation_counts: dict[str, int],
        policy_capability: str | None = None,
        spec: AgentRunSpec | None = None,
        policy_denials: PolicyDenialBudget | None = None,
    ) -> tuple[Any, dict[str, str], BaseException | None] | None:
        """Classify safety-boundary failures, or return ``None`` to pass through.

        *policy_capability* is set only by the gate for a ``PermissionPolicy.decide``
        denial (``violation:policy:<capability>``); floor denials leave it ``None`` and
        keep their exec-floor / workspace classes.

        *policy_denials*, when given, is charged for an ``ExecTool`` allowlist /
        deny-pattern denial (``BUDGETED_EXEC_GUARD_SIGNATURES``); the exec floor is
        never charged. Gate policy denials are charged by the caller, not here.
        """
        if policy_capability is not None:
            # Checked first: the deny reason quotes the resource, which could carry
            # another class's marker text (a command, a URL, a path).
            escalation = repeated_policy_error(policy_capability, workspace_violation_counts)
            event["detail"] = self._event_detail("policy_denial: ", raw_text)
            if escalation is not None:
                logger.warning(
                    "Tool {} blocked repeatedly by permission policy ({}); escalating hint",
                    tool_call.name,
                    policy_violation_signature(policy_capability),
                )
                event["detail"] = self._event_detail("policy_denial_escalated: ", raw_text)
                return escalation, event, None
            # Verbatim: the generic retry hint would invite the model to probe the policy.
            return raw_text, event, None

        from nanobot.kernel.strict import STRICT_SANDBOX_MARKER

        if STRICT_SANDBOX_MARKER in raw_text:
            # Strict mode refused exec without a sandbox: host configuration, so the
            # generic "try a different approach" hint would only invite workarounds.
            event["detail"] = self._event_detail("strict_sandbox: ", raw_text)
            return raw_text, event, None

        if self._is_ssrf_violation(raw_text):
            logger.warning(
                "Tool {} blocked by SSRF guard; returning non-retryable tool error: {}",
                tool_call.name,
                raw_text.replace("\n", " ").strip()[:200],
            )
            event["detail"] = self._event_detail("ssrf_violation: ", raw_text)
            return self._ssrf_soft_payload(raw_text), event, None

        exec_signature = exec_guard_violation_signature(raw_text)
        if exec_signature is not None:
            # Allowlist / deny-pattern denials: the model retries different
            # commands, so throttle on the denial class to avoid burning the
            # whole iteration budget against a config-level block.
            if policy_denials is not None and exec_signature in BUDGETED_EXEC_GUARD_SIGNATURES:
                self._record_policy_denial(spec, tool_call, exec_signature, policy_denials)
            escalation = repeated_exec_guard_error(raw_text, workspace_violation_counts)
            event["detail"] = self._event_detail("exec_guard_denial: ", raw_text)
            if escalation is not None:
                logger.warning(
                    "Tool {} blocked repeatedly by exec command guard; escalating hint",
                    tool_call.name,
                )
                event["detail"] = self._event_detail(
                    "exec_guard_denial_escalated: ",
                    raw_text,
                )
                return escalation, event, None
            # Return the denial verbatim — the generic "try a different
            # approach" retry hint in soft_payload contradicts the guard's
            # "retrying will not help" instruction.
            return raw_text, event, None

        if self._is_workspace_violation(raw_text):
            escalation = repeated_workspace_violation_error(
                tool_call.name,
                tool_call.arguments,
                workspace_violation_counts,
                raw_text=raw_text,
            )
            event["detail"] = self._event_detail("workspace_violation: ", raw_text)
            if escalation is not None:
                logger.warning(
                    "Tool {} hit workspace boundary repeatedly; escalating hint",
                    tool_call.name,
                )
                event["detail"] = self._event_detail(
                    "workspace_violation_escalated: ",
                    raw_text,
                )
                return escalation, event, None
            return soft_payload, event, None

        return None

    @staticmethod
    def _record_policy_denial(
        spec: AgentRunSpec | None,
        tool_call: ToolCallRequest,
        signature: str,
        policy_denials: PolicyDenialBudget,
    ) -> None:
        """Account one permission-wall denial against the I5 ceiling.

        The single place such a denial becomes a runner event. *signature* is
        ``violation:policy:<capability>`` (gate verdict with ``layer == "policy"``) or
        one of ``BUDGETED_EXEC_GUARD_SIGNATURES`` (``ExecTool`` allowPatterns /
        denyPatterns). Floor and gate-layer denials never reach here. Each denial
        passes through exactly once. Must stay synchronous (see ``PolicyDenialBudget``).
        """
        policy_denials.record()
        if policy_denials.exhausted:
            logger.warning(
                "Permission-policy denial ceiling reached for {} ({} of {}; last: {} {})",
                (spec.session_key if spec is not None else None) or "default",
                policy_denials.count,
                policy_denials.limit,
                tool_call.name,
                signature,
            )

    @staticmethod
    def _with_deferred_note(
        handled: tuple[Any, dict[str, str], BaseException | None],
    ) -> tuple[Any, dict[str, str], BaseException | None]:
        """*handled* with ``DEFERRED_NOTE`` on its text payload (``ToolResult`` kept)."""
        from nanobot.kernel.deferred import with_deferred_note

        payload, event, error = handled
        if not isinstance(payload, str):
            return handled
        noted = with_deferred_note(payload)
        if isinstance(payload, ToolResult):
            noted = ToolResult(noted, is_error=payload.is_error)
        return noted, event, error

    def _defer_exec_guard_denial(
        self,
        spec: AgentRunSpec,
        tool_call: ToolCallRequest,
        tool: Any,
        params: Any,
        raw_text: str,
        handled: tuple[Any, dict[str, str], BaseException | None],
    ) -> tuple[Any, dict[str, str], BaseException | None]:
        """Log an exec-tool guard denial as deferred.

        These denials come back as tool results, so the gate never saw them. The event
        prefix ``_classify_violation`` set identifies the class:
        - ``exec_guard_denial``: allowlist, deny pattern, exec floor.
        - ``ssrf_violation`` / ``workspace_violation``: the exec guard's internal/private
          URL, path-outside-working-dir and path-traversal denials. Logged only when
          the tool declares an exec capability for *params* (so a file tool's own
          workspace error is not treated as an exec-guard denial).
        The entry is a direct write: it changes neither the classification nor the I5
        count (already charged in ``_classify_violation``).
        """
        detail = handled[1].get("detail", "")
        exec_guard = detail.startswith("exec_guard_denial")
        if not exec_guard and not detail.startswith(("ssrf_violation", "workspace_violation")):
            return handled
        from nanobot.kernel.deferred import deferred_work_dir, record_gate_denial
        from nanobot.kernel.floors import EXEC_CAPABILITIES

        declared: str | None = None
        declare = getattr(tool, "capabilities", None)
        if declare is not None and isinstance(params, dict):
            try:
                declared = next(
                    (r.capability for r in declare(params) if r.capability in EXEC_CAPABILITIES),
                    None,
                )
            except Exception:  # noqa: BLE001 - only the entry's capability field is at stake
                declared = None
        if not exec_guard and declared is None:
            return handled
        capability = declared or "exec.run"
        logged = record_gate_denial(
            deferred_work_dir(spec.env, spec.workspace),
            tool=tool_call.name,
            arguments=params if isinstance(params, dict) else tool_call.arguments,
            reason=raw_text,
            capability=capability,
        )
        return self._with_deferred_note(handled) if logged else handled

    @classmethod
    def _skip_after_policy_ceiling(
        cls,
        tool_call: ToolCallRequest,
        policy_denials: PolicyDenialBudget,
    ) -> tuple[Any, dict[str, str], BaseException | None]:
        """Result for a call not run because this turn hit the denial ceiling."""
        text = (
            f"Error: {tool_call.name} was not run: {policy_denials.count} tool calls were "
            "blocked by the permission policy this turn, so the turn is ending. Do not "
            "retry; tell the user which capability you need."
        )
        event = {
            "name": tool_call.name,
            "status": "error",
            "detail": cls._event_detail("policy_denial_budget_exhausted: ", text),
        }
        return text, event, None

    @classmethod
    def _ssrf_soft_payload(cls, raw_text: str) -> str:
        text = raw_text.strip() or "Error: request blocked by SSRF guard"
        return f"{text}\n\n{cls._SSRF_BOUNDARY_NOTE}"

    @staticmethod
    def _event_detail(prefix: str, text: str, limit: int = 160) -> str:
        return (prefix + text.replace("\n", " ").strip())[:limit]

    async def _emit_checkpoint(
        self,
        spec: AgentRunSpec,
        payload: dict[str, Any],
    ) -> None:
        callback = spec.checkpoint_callback
        if callback is not None:
            await callback(payload)

    @staticmethod
    def _append_final_message(messages: list[dict[str, Any]], content: str | None) -> None:
        if not content:
            return
        if (
            messages
            and messages[-1].get("role") == "assistant"
            and not messages[-1].get("tool_calls")
        ):
            if messages[-1].get("content") == content:
                return
            messages[-1] = _stamped(build_assistant_message(content))
            return
        messages.append(_stamped(build_assistant_message(content)))

    @staticmethod
    def _append_model_error_placeholder(messages: list[dict[str, Any]]) -> None:
        if messages and messages[-1].get("role") == "assistant" and not messages[-1].get("tool_calls"):
            return
        messages.append(build_assistant_message(_PERSISTED_MODEL_ERROR_PLACEHOLDER))

    def _partition_tool_batches(
        self,
        spec: AgentRunSpec,
        tool_calls: list[ToolCallRequest],
    ) -> list[list[ToolCallRequest]]:
        if not spec.concurrent_tools:
            return [[tool_call] for tool_call in tool_calls]

        batches: list[list[ToolCallRequest]] = []
        current: list[ToolCallRequest] = []
        for tool_call in tool_calls:
            get_tool = cast(Callable[[str], Any] | None, getattr(spec.tools, "get", None))
            tool = get_tool(tool_call.name) if callable(get_tool) else None
            can_batch = bool(tool and tool.concurrency_safe)
            if can_batch:
                current.append(tool_call)
                continue
            if current:
                batches.append(current)
                current = []
            batches.append([tool_call])
        if current:
            batches.append(current)
        return batches
