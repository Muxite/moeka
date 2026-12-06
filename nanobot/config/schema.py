"""Configuration schema using Pydantic."""
from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal, cast

from pydantic import AliasChoices, ConfigDict, Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from nanobot.config.timezone import detect_system_timezone
from nanobot.config_base import Base

if TYPE_CHECKING:
    from nanobot.agent.runner import RunnerLimits
    from nanobot.agent.tools.cli_apps import CliAppsToolConfig
    from nanobot.agent.tools.filesystem import FileToolsConfig
    from nanobot.agent.tools.image_generation import ImageGenerationToolConfig
    from nanobot.agent.tools.self import MyToolConfig
    from nanobot.agent.tools.shell import ExecToolConfig
    from nanobot.agent.tools.web import WebToolsConfig
    from nanobot.cron.types import CronSchedule


class UnexpandedWorkspaceError(ValueError):
    """``agents.defaults.workspace`` still holds an unexpanded ``${VAR}`` (spec 005 FR-025).

    Raised by :attr:`Config.workspace_path`; CLI entry points turn it into exit code 2
    before anything is created.
    """

    def __init__(self, value: str) -> None:
        self.value = value
        super().__init__(
            f"workspace {value!r} contains an unexpanded variable; set MOEKA_WORKSPACE "
            "(or pass --workspace PATH) to the instance root instead of relying on a default"
        )


_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_set_env_refs(value: str) -> str:
    """Expand ``${VAR}`` references whose variable is set; leave the others as-is.

    This is the effective workspace string of a config that was loaded without
    ``resolve_config_env_vars`` (diagnostic commands): ``${MOEKA_WORKSPACE}`` with the
    variable set means that path, never a guess.
    """
    if "${" not in value:
        return value
    return _ENV_REF_RE.sub(lambda m: os.environ.get(m.group(1)) or m.group(0), value)


class ChannelsConfig(Base):
    """Configuration for chat channels.

    Built-in and plugin channel configs are stored as extra fields (dicts).
    Each channel parses its own config in __init__.
    Per-channel "streaming": true enables streaming output (requires send_delta impl).
    """

    model_config = ConfigDict(extra="allow")

    send_progress: bool = True  # stream agent's text progress to the channel
    send_tool_hints: bool = True  # stream tool-call hints (e.g. read_file("…"))
    show_reasoning: bool = True  # surface model reasoning when channel implements it
    extract_document_text: bool = True  # Deprecated and ignored; documents are read on demand
    send_max_retries: int = Field(default=3, ge=0, le=10)  # Max delivery attempts (initial send included)
    transcription_provider: str = "groq"  # Deprecated: use top-level transcription.provider
    transcription_language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}$")  # Deprecated: use top-level transcription.language


class TranscriptionConfig(Base):
    """Cross-channel audio transcription configuration."""

    enabled: bool = True
    provider: str | None = None  # Validated by nanobot.audio.transcription_registry.
    model: str | None = None
    language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}$")
    max_duration_sec: int = Field(default=120, ge=1, le=600)
    max_upload_mb: int = Field(default=25, ge=1, le=100)


class DisplayConfig(Base):
    """How the interactive CLI surfaces progress while the agent works."""

    send_progress: bool = True  # print the agent's text progress
    send_tool_hints: bool = True  # print tool-call hints (e.g. read_file("…"))
    show_reasoning: bool = True  # print model reasoning when the provider streams it


class DreamConfig(Base):
    """Dream memory consolidation configuration."""

    _HOUR_MS = 3_600_000

    enabled: bool = True  # Register the periodic Dream consolidation job on startup
    interval_h: int = Field(default=2, ge=1)  # Every 2 hours by default
    cron: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )  # Legacy cron expression override
    model_override: str | None = Field(
        default=None,
        validation_alias=AliasChoices("modelOverride", "model", "model_override"),
    )  # Model preset name for Dream sessions
    # Spec 010 FR-001: "pending" stages Dream's skill creates/merges in
    # ``<workspace>/skills-pending/`` for ``nanobot capabilities accept``; "direct" writes
    # ``skills/`` as before.
    skill_writes: Literal["pending", "direct"] = "pending"

    def build_schedule(self, timezone: str) -> CronSchedule:
        """Build the runtime schedule, preferring the legacy cron override if present."""
        # Gateway-owned scheduler types; imported on use to keep the kernel import graph clean.
        from nanobot.cron.types import CronSchedule

        if self.cron:
            return CronSchedule(kind="cron", expr=self.cron, tz=timezone)
        return CronSchedule(kind="every", every_ms=self.interval_h * self._HOUR_MS)

    def describe_schedule(self) -> str:
        """Return a human-readable summary for logs and startup output."""
        if self.cron:
            return f"cron {self.cron} (legacy)"
        hours = self.interval_h
        return f"every {hours}h"


class VecConfig(Base):
    """Semantic vector memory configuration."""

    enable: bool = True
    embedding_model: str = "all-MiniLM-L6-v2"
    # Chars threshold above which MEMORY.md is retrieved semantically instead of injected in full.
    memory_semantic_threshold: int = 2048
    # Always include this many most-recent history entries (recency anchor).
    history_recent_k: int = 15
    # Pull this many additional semantically-relevant entries from older history.
    history_semantic_k: int = 10
    # Maximum skills to surface by semantic relevance when the skills list is long.
    skills_top_k: int = 10
    # How many memory chunks to pull per semantic query.
    memory_top_k: int = 10
    # Record every retrieval (query, store, returned chunks) to a retrieval_log
    # table in vec.db for observability. Off by default.
    log_retrievals: bool = False


class InlineFallbackConfig(Base):
    """One inline fallback model configuration."""

    model: str
    provider: str
    max_tokens: int | None = None
    context_window_tokens: int | None = None
    temperature: float | None = None
    reasoning_effort: str | None = None


FallbackCandidate = str | InlineFallbackConfig


ModelTier = Literal["local", "fast", "standard", "frontier"]
"""Model tiers, cheapest first (the router's escalation ladder, I6)."""


class ModelPresetConfig(Base):
    """A named set of model + generation parameters for quick switching."""

    model: str
    provider: str = "auto"
    max_tokens: int = 8192
    context_window_tokens: int = 200_000
    temperature: float = 0.1
    reasoning_effort: str | None = None
    # Cost ledger (kernel ledger, I6). All optional; absent = unknown, never free.
    # ``tier="local"`` with no prices is the one convention for cost 0 (self-hosted).
    # Prices are USD per million tokens; cache writes bill at the input price.
    tier: ModelTier | None = None
    price_in_per_mtok: float | None = Field(default=None, ge=0)
    price_out_per_mtok: float | None = Field(default=None, ge=0)
    price_cache_read_per_mtok: float | None = Field(default=None, ge=0)

    def to_generation_settings(self) -> Any:
        from nanobot.providers.base import GenerationSettings
        return GenerationSettings(
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            reasoning_effort=self.reasoning_effort,
        )


class ModelRoutingConfig(Base):
    """Runtime policy for the daily Luna/GPU model pair."""

    enabled: bool = False
    mode: Literal["auto", "luna", "gpu"] = "auto"
    luna_preset: str = "luna"
    gpu_preset: str = "gpu"
    gpu_api_base: str = "http://127.0.0.1:11437/v1"
    gpu_model: str = "gpt-oss:20b"
    gpu_context_window_tokens: int = Field(default=16_384, ge=1024, le=131_072)
    gpu_max_tokens: int = Field(default=2048, ge=1, le=8192)
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=10)
    first_output_timeout_seconds: float = Field(default=30.0, gt=0, le=120)


class RoutePolicyConfig(Base):
    """Shadow mode for the deterministic route policy (``nanobot/kernel/route_policy.py``).

    With ``shadow`` on, each turn appends the policy's decision beside the live provider to
    ``<workspace>/route_shadow.jsonl``. It never changes what runs.
    """

    shadow: bool = False


class AgentDefaults(Base):
    """Default agent configuration."""

    workspace: str = "~/.nanobot"
    model_preset: str | None = None  # Active preset name — takes precedence over fields below
    model: str = "anthropic/claude-opus-4-5"
    provider: str = (
        "auto"  # Provider name (e.g. "anthropic", "openrouter") or "auto" for auto-detection
    )
    max_tokens: int = 8192
    context_window_tokens: int = 200_000
    temperature: float = 0.1
    fallback_models: list[FallbackCandidate] = Field(default_factory=list)
    max_tool_iterations: int = 200
    max_concurrent_subagents: int = Field(default=4, ge=1)
    max_tool_result_chars: int = 16_000
    provider_retry_mode: Literal["standard", "persistent"] = "standard"
    tool_hint_max_length: int = Field(
        default=40,
        ge=20,
        le=500,
        validation_alias=AliasChoices("toolHintMaxLength"),
        serialization_alias="toolHintMaxLength",
    )  # Max characters for tool hint display (e.g. "$ cd …/project && npm test")
    reasoning_effort: str | None = None  # low / medium / high / xhigh / max / adaptive / none — LLM thinking effort; None preserves the provider default
    timezone: str = "UTC"  # Effective IANA timezone, e.g. "Asia/Shanghai"
    timezone_mode: Literal["auto", "manual"] = "auto"
    bot_name: str = "Moeka"  # Display name shown in CLI prompts (e.g. "{name} is thinking...")
    bot_icon: str = "🐈"  # Short icon (emoji or text) shown next to the bot name in CLI; "" to omit
    unified_session: bool = False  # Share one session across all channels (single-user multi-device)
    disabled_skills: list[str] = Field(default_factory=list)  # Skill names to exclude from loading (e.g. ["summarize", "skill-creator"])
    session_ttl_minutes: int = Field(
        default=15,
        ge=0,
        validation_alias=AliasChoices("idleCompactAfterMinutes", "sessionTtlMinutes"),
        serialization_alias="idleCompactAfterMinutes",
    )  # Auto-compact idle threshold in minutes (0 = disabled)
    idle_compact_check_interval_seconds: int = Field(
        default=60,
        ge=0,
    )  # Minimum interval in seconds between scans for idle sessions
    dream: DreamConfig = Field(default_factory=DreamConfig)
    vec: VecConfig = Field(default_factory=lambda: VecConfig())
    tools_allow: list[str] | None = None  # None = all tools; [] = no tools
    tools_deny: list[str] = Field(default_factory=list)  # tool names never registered
    allowed_skills: list[str] | None = None  # None = all skills (minus disabled_skills)
    planning: bool = False  # plan-then-execute: one pre-run LLM call injects a plan note
    limits: RunnerLimits = Field(
        default_factory=lambda: _lazy_default("nanobot.agent.runner", "RunnerLimits"),
    )

    @model_validator(mode="before")
    @classmethod
    def resolve_timezone(cls, value: object) -> object:
        """Detect new defaults server-side while preserving configured timezones."""
        if not isinstance(value, dict):
            return value

        data = dict(cast(dict[str, object], value))
        timezone_mode = data.get("timezoneMode", data.get("timezone_mode"))
        if timezone_mode is None:
            timezone_mode = "manual" if "timezone" in data else "auto"
            data["timezoneMode"] = timezone_mode
        if timezone_mode == "auto":
            data["timezone"] = detect_system_timezone()
        return data

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError:
            raise ValueError(f"unknown timezone {value!r}") from None
        return value


class InlineSkillConfig(Base):
    """A skill defined in code rather than as a SKILL.md on disk.

    ``metadata`` mirrors the SKILL.md nanobot frontmatter payload
    (``always: bool``, ``requires: {bins: [...], env: [...]}``). Inline skills
    shadow workspace/builtin skills of the same name and are exempt from
    ``skills_include`` filtering (the host registered them explicitly), but
    still honor ``skills_exclude``.
    """

    name: str
    content: str
    description: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentProfileConfig(Base):
    """A named scoping bundle: model preset, persona, tools, skills, limits.

    Resolved by embedding hosts via ``MoekaCore.create(profile=...)``; fields
    left at their defaults inherit the corresponding ``agents.defaults``
    behavior. ``tools_allow`` is a hard allowlist applied at tool-discovery
    time, so tools added to moeka later never silently appear in a scoped agent.
    """

    model_preset: str | None = None
    system_prompt: str | None = None  # inline persona text (wins over system_prompt_file)
    system_prompt_file: str | None = None  # persona file, read once at create time
    tools_allow: list[str] | None = None  # None = all tools; [] = no tools
    tools_deny: list[str] = Field(default_factory=list)
    skills_include: list[str] | None = None  # None = all skills (minus exclude); [] = none
    skills_exclude: list[str] = Field(default_factory=list)
    skills_inline: list[InlineSkillConfig] = Field(default_factory=list)  # in-code skills
    memory_enabled: bool = True  # False disables semantic vec memory for this profile
    vec_collections: list[str] = Field(default_factory=list)  # document collections this profile uses
    planning: bool = False  # plan-then-execute for this profile
    limits: RunnerLimits | None = None


class AgentsConfig(Base):
    """Agent configuration."""

    defaults: AgentDefaults = Field(default_factory=AgentDefaults)


class ProviderConfig(Base):
    """LLM provider configuration."""

    # User-facing name for dynamic custom providers.
    display_name: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    api_key: str | None = Field(default=None, repr=False)
    api_base: str | None = None
    api_type: Literal["auto", "chat_completions", "responses"] = "auto"  # Request API surface
    extra_headers: dict[str, str] | None = None  # Custom headers (e.g. APP-Code for AiHubMix)
    extra_body: dict[str, Any] | None = None  # Extra provider request fields; shape depends on provider/API surface
    extra_query: dict[str, str] | None = None  # Extra query params (e.g. api-version for Azure-style gateways)
    proxy: str | None = None  # Explicit HTTP proxy; image downloads trust its DNS and egress
    thinking_style: str | None = None  # Thinking/reasoning style for custom providers

    # Valid values mirror the keys of _THINKING_STYLE_MAP in
    # nanobot/providers/openai_compat_provider.py. Kept duplicated here to
    # avoid an import cycle (schema.py must not import from providers/).
    _VALID_THINKING_STYLES: ClassVar[tuple[str, ...]] = (
        "thinking_type",
        "enable_thinking",
        "reasoning_split",
    )

    @field_validator("thinking_style")
    @classmethod
    def _validate_thinking_style(cls, v: str | None) -> str | None:
        if not v:  # None or "" -> no injection, valid (backwards compatible)
            return v
        if v not in cls._VALID_THINKING_STYLES:
            raise ValueError(
                f"Invalid thinking_style {v!r}. "
                f"Must be one of: {', '.join(repr(s) for s in cls._VALID_THINKING_STYLES)} "
                f"(or empty/omitted)."
            )
        return v


class BedrockProviderConfig(ProviderConfig):
    """AWS Bedrock Runtime provider configuration."""

    region: str | None = None  # AWS region, falls back to AWS_REGION/AWS_DEFAULT_REGION/profile
    profile: str | None = None  # Optional AWS shared config profile


class ProvidersConfig(Base):
    """Configuration for LLM providers.

    Supports custom providers via extra fields — any additional field
    becomes an OpenAI-compatible custom provider.
    """

    model_config = ConfigDict(extra="allow")

    custom: ProviderConfig = Field(default_factory=ProviderConfig)  # Any OpenAI-compatible endpoint
    azure_openai: ProviderConfig = Field(default_factory=ProviderConfig)  # Azure OpenAI (model = deployment name)
    bedrock: BedrockProviderConfig = Field(default_factory=BedrockProviderConfig)  # AWS Bedrock Converse
    anthropic: ProviderConfig = Field(default_factory=ProviderConfig)
    openai: ProviderConfig = Field(default_factory=ProviderConfig)
    openrouter: ProviderConfig = Field(default_factory=ProviderConfig)
    orcarouter: ProviderConfig = Field(default_factory=ProviderConfig)  # OrcaRouter API gateway
    assemblyai: ProviderConfig = Field(default_factory=ProviderConfig)  # AssemblyAI voice transcription
    huggingface: ProviderConfig = Field(default_factory=ProviderConfig)
    skywork: ProviderConfig = Field(default_factory=ProviderConfig)  # Skywork / APIFree API gateway
    deepseek: ProviderConfig = Field(default_factory=ProviderConfig)
    groq: ProviderConfig = Field(default_factory=ProviderConfig)
    zhipu: ProviderConfig = Field(default_factory=ProviderConfig)
    dashscope: ProviderConfig = Field(default_factory=ProviderConfig)
    modelscope: ProviderConfig = Field(default_factory=ProviderConfig)
    vllm: ProviderConfig = Field(default_factory=ProviderConfig)
    ollama: ProviderConfig = Field(default_factory=ProviderConfig)  # Ollama local models
    lm_studio: ProviderConfig = Field(default_factory=ProviderConfig)  # LM Studio local models
    atomic_chat: ProviderConfig = Field(default_factory=ProviderConfig)  # Atomic Chat local models
    ovms: ProviderConfig = Field(default_factory=ProviderConfig)  # OpenVINO Model Server (OVMS)
    gemini: ProviderConfig = Field(default_factory=ProviderConfig)
    moonshot: ProviderConfig = Field(default_factory=ProviderConfig)
    kimi_coding: ProviderConfig = Field(default_factory=ProviderConfig)  # Kimi Coding Plan (Anthropic Messages API)
    minimax: ProviderConfig = Field(default_factory=ProviderConfig)
    minimax_anthropic: ProviderConfig = Field(default_factory=ProviderConfig)  # MiniMax Anthropic endpoint (thinking)
    mistral: ProviderConfig = Field(default_factory=ProviderConfig)
    stepfun: ProviderConfig = Field(default_factory=ProviderConfig)  # Step Fun (阶跃星辰) — LLM + ASR (set apiBase to Plan URL for ASR)
    xiaomi_mimo: ProviderConfig = Field(default_factory=ProviderConfig)  # Xiaomi MIMO (小米)
    longcat: ProviderConfig = Field(default_factory=ProviderConfig)  # LongCat
    ant_ling: ProviderConfig = Field(default_factory=ProviderConfig)  # Ant Ling
    aihubmix: ProviderConfig = Field(default_factory=ProviderConfig)  # AiHubMix API gateway
    siliconflow: ProviderConfig = Field(default_factory=ProviderConfig)  # SiliconFlow (硅基流动)
    edenai: ProviderConfig = Field(default_factory=ProviderConfig)  # Eden AI API gateway
    novita: ProviderConfig = Field(default_factory=ProviderConfig)  # Novita AI
    volcengine: ProviderConfig = Field(default_factory=ProviderConfig)  # VolcEngine (火山引擎)
    volcengine_coding_plan: ProviderConfig = Field(default_factory=ProviderConfig)  # VolcEngine Coding Plan
    byteplus: ProviderConfig = Field(default_factory=ProviderConfig)  # BytePlus (VolcEngine international)
    byteplus_coding_plan: ProviderConfig = Field(default_factory=ProviderConfig)  # BytePlus Coding Plan
    openai_codex: ProviderConfig = Field(default_factory=ProviderConfig, exclude=True)  # OpenAI Codex (OAuth)
    xai_grok: ProviderConfig = Field(default_factory=ProviderConfig, exclude=True)  # xAI Grok (OAuth)
    github_copilot: ProviderConfig = Field(default_factory=ProviderConfig, exclude=True)  # Github Copilot (OAuth)
    qianfan: ProviderConfig = Field(default_factory=ProviderConfig)  # Qianfan (百度千帆)
    nvidia: ProviderConfig = Field(default_factory=ProviderConfig)  # NVIDIA NIM (nvapi- keys)
    opencode: ProviderConfig = Field(default_factory=ProviderConfig)  # OpenCode Zen (canonical provider id)
    opencode_zen: ProviderConfig = Field(default_factory=ProviderConfig)  # OpenCode Zen (curated coding models)
    opencode_go: ProviderConfig = Field(default_factory=ProviderConfig)  # OpenCode Go (low-cost coding models)
    moeka_gpu: ProviderConfig = Field(default_factory=ProviderConfig)  # Dedicated Moeka Ollama GPU endpoint

    @model_validator(mode="after")
    def convert_extra_providers(self):
        """Convert extra fields (custom providers) to ProviderConfig objects."""
        if self.model_extra:
            from nanobot.providers.registry import find_by_name

            for key, value in self.model_extra.items():
                if spec := find_by_name(key):
                    raise ValueError(
                        f"providers.{key} conflicts with built-in provider {spec.name!r}; "
                        "use the built-in provider key or choose a different custom provider name"
                    )
                if isinstance(value, dict):
                    self.model_extra[key] = ProviderConfig.model_validate(value)
        return self

    @model_validator(mode="after")
    def _validate_api_type_scope(self) -> "ProvidersConfig":
        for name in self.__class__.model_fields:
            if name == "openai":
                continue
            provider = getattr(self, name, None)
            if isinstance(provider, ProviderConfig) and provider.api_type != "auto":
                raise ValueError("providers.<name>.api_type is only supported for providers.openai")
        for provider in (self.model_extra or {}).values():
            if isinstance(provider, ProviderConfig) and provider.api_type != "auto":
                raise ValueError("providers.<name>.api_type is only supported for providers.openai")
        return self


class HeartbeatConfig(Base):
    """Heartbeat service configuration (now backed by cron)."""

    enabled: bool = True
    interval_s: int = 30 * 60  # 30 minutes
    unsolicited_max_per_day: int = Field(default=1, ge=0, le=10)
    unsolicited_start_hour: int = Field(default=9, ge=0, le=23)
    unsolicited_end_hour: int = Field(default=21, ge=1, le=24)

    @model_validator(mode="after")
    def validate_unsolicited_window(self) -> "HeartbeatConfig":
        if self.unsolicited_start_hour >= self.unsolicited_end_hour:
            raise ValueError("gateway.heartbeat unsolicited hours must be a same-day window")
        return self


class ApiConfig(Base):
    """OpenAI-compatible API server configuration."""

    host: str = "127.0.0.1"  # Safer default: local-only bind.
    port: int = 8900
    timeout: float = 120.0  # Per-request timeout in seconds.
    api_key: str = Field(default="", repr=False)

    @model_validator(mode="after")
    def wildcard_host_requires_auth(self) -> "ApiConfig":
        if self.host not in ("0.0.0.0", "::"):
            return self
        if self.api_key.strip():
            return self
        raise ValueError(
            "host is 0.0.0.0 (all interfaces) but api_key is not set "
            "- set api.api_key to prevent unauthenticated access"
        )


class GatewayConfig(Base):
    """Gateway/server configuration."""

    host: str = "127.0.0.1"  # Safer default: local-only bind.
    port: int = 18790
    restart_mode: Literal["auto", "exec", "spawn", "exit"] = "auto"
    heartbeat: HeartbeatConfig = Field(default_factory=HeartbeatConfig)


class MCPServerConfig(Base):
    """MCP server connection configuration (stdio or HTTP)."""

    type: Literal["stdio", "sse", "streamableHttp"] | None = None  # auto-detected if omitted
    auth: Literal["oauth"] | None = None  # Remote MCP OAuth; tokens are stored outside config
    command: str = ""  # Stdio: command to run (e.g. "npx")
    args: list[str] = Field(default_factory=list)  # Stdio: command arguments
    env: dict[str, str] = Field(default_factory=dict)  # Stdio: extra env vars
    cwd: str = ""  # Stdio: working directory for MCP server runtime artifacts
    url: str = ""  # HTTP/SSE: endpoint URL
    headers: dict[str, str] = Field(default_factory=dict)  # HTTP/SSE: custom headers
    forward_creative_context: bool = False  # Owner opt-in: wonhee provenance metadata, local stdio only.
    tool_timeout: int = 30  # seconds before a tool call is cancelled
    enabled_tools: list[str] = Field(default_factory=lambda: ["*"])  # Only register these tools; accepts raw MCP names or wrapped mcp_<server>_<tool> names; ["*"] = all capabilities (tools, resources, prompts); any restriction = only listed tools, no resources/prompts

    @model_validator(mode="after")
    def validate_creative_context_transport(self) -> "MCPServerConfig":
        effective_transport = self.type or ("stdio" if self.command else None)
        if self.forward_creative_context and effective_transport != "stdio":
            raise ValueError("forward_creative_context is supported only for owner-configured stdio MCP servers")
        return self


def _lazy_default(module_path: str, class_name: str) -> Any:
    """Deferred import helper for ToolsConfig default factories."""
    import importlib
    module = importlib.import_module(module_path)
    return getattr(module, class_name)()


class ScriptToolsConfig(Base):
    """Script tools (spec 012 FR-009/FR-010): ``<workspace>/tools-script/<name>/``.

    ``enabled`` registers each valid bundle as the tool ``script_<name>`` (and, when
    ``capabilities.enforce_certs`` is on, only certified ones). Off by default.
    """

    enabled: bool = False


class CreativeBridgeConfig(Base):
    """Owner-configured local wonhee adapter; disabled unless explicitly enabled."""

    enabled: bool = False
    mode: Literal['peer','direct'] = 'peer'
    peer_id: str = ""
    python: str = ""
    cwd: str = ""
    home: str = ""
    poll_s: float = Field(default=2.0, ge=0.2, le=60)
    # A finished output is expected delivered this long after it is ready, unless the wonhee
    # delivery row names its own ``expected_by``. Later than that, the owner is told once.
    delivery_due_s: float = Field(default=900.0, ge=30, le=86_400)

    @model_validator(mode="after")
    def validate_paths(self) -> "CreativeBridgeConfig":
        if self.enabled:
            from pathlib import Path

            if self.mode=='peer' and not self.peer_id:
                raise ValueError("creative bridge requires an owner-paired peer_id")
            for name in ("python", "cwd", "home"):
                if not Path(getattr(self, name)).is_absolute():
                    raise ValueError(f"creative bridge {name} must be an absolute path")
        return self


class ViewMediaToolConfig(Base):
    """``view_media``: look at an image or video through a separate vision preset."""

    enable: bool = True  # still needs a configured ``preset`` and a host loop to register
    preset: str = "viewer"  # name in ``modelPresets`` (for example a flash-lite model)
    max_frames: int = Field(default=8, ge=1, le=16)
    frame_long_edge: int = Field(default=768, ge=128, le=2048)
    max_file_mb: int = Field(default=500, ge=1, le=4096)
    max_answer_tokens: int = Field(default=1024, ge=64, le=4096)


class TmuxToolConfig(Base):
    """Explicit host-terminal capability, independent of sandboxed shell execution."""

    enable: bool = False
    socket_path: str = ""
    allowed_sessions: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_host_socket(self) -> TmuxToolConfig:
        if self.enable and (not self.socket_path or not Path(self.socket_path).is_absolute()):
            raise ValueError("enabled tmux requires an absolute socket_path")
        if self.enable and not self.allowed_sessions:
            raise ValueError("enabled tmux requires allowed_sessions (or ['*'] for all sessions)")
        return self


class WorkerBackendConfig(Base):
    """One coding-agent backend moeka may delegate to (spec 015). Opt-in per backend.

    Backends are separate accounts with separate usage: moeka never falls back from one to
    the other, so each carries its own limits and login directory.
    """

    enable: bool = False
    binary: str = ""  # empty: look on PATH, then ~/.local/bin
    home: str = ""  # login and session directory; empty: ~/.claude or ~/.codex
    max_concurrent: int = Field(default=2, ge=1, le=8)
    timeout_s: int = Field(default=3600, ge=60, le=86_400)
    extra_args: list[str] = Field(default_factory=list)


class WorkersToolConfig(Base):
    """Delegation to Claude Code / Codex sessions (spec 015 phase 5)."""

    claude: WorkerBackendConfig = Field(default_factory=WorkerBackendConfig)
    codex: WorkerBackendConfig = Field(default_factory=WorkerBackendConfig)
    sandbox: bool = True  # run workers under bwrap; false lets them run unsandboxed
    idle_warn_s: int = Field(default=600, ge=30)
    # Claude Code tools denied to every worker: delivery and merging stay with the owner.
    claude_disallowed_tools: list[str] = Field(default_factory=lambda: [
        "Bash(git push:*)", "Bash(git merge:*)", "Bash(gh pr merge:*)", "Bash(gh release:*)",
    ])


class ToolsConfig(Base):
    """Tools configuration.

    Field types for tool-specific sub-configs are resolved via model_rebuild()
    at the bottom of this file so tool config classes can stay next to their
    tool implementations.
    """

    web: WebToolsConfig = Field(default_factory=lambda: _lazy_default("nanobot.agent.tools.web", "WebToolsConfig"))
    exec: ExecToolConfig = Field(default_factory=lambda: _lazy_default("nanobot.agent.tools.shell", "ExecToolConfig"))
    file: FileToolsConfig = Field(default_factory=lambda: _lazy_default("nanobot.agent.tools.filesystem", "FileToolsConfig"))
    cli_apps: CliAppsToolConfig = Field(default_factory=lambda: _lazy_default("nanobot.agent.tools.cli_apps", "CliAppsToolConfig"))
    my: MyToolConfig = Field(default_factory=lambda: _lazy_default("nanobot.agent.tools.self", "MyToolConfig"))
    image_generation: ImageGenerationToolConfig = Field(
        default_factory=lambda: _lazy_default("nanobot.agent.tools.image_generation", "ImageGenerationToolConfig"),
    )
    tmux: TmuxToolConfig = Field(default_factory=TmuxToolConfig)
    workers: WorkersToolConfig = Field(default_factory=WorkersToolConfig)
    view_media: ViewMediaToolConfig = Field(default_factory=ViewMediaToolConfig)
    max_session_messages_per_minute: int = Field(default=6, ge=1)
    restrict_to_workspace: bool = False  # policy intent: keep tool access inside workspace when possible
    webui_allow_local_service_access: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "webuiAllowLocalServiceAccess",
            "webui_allow_local_service_access",
            "allowLocalPreviewAccess",
            "allow_local_preview_access",
        ),
    )  # allow WebUI Full Access shell checks against localhost services; legacy allowLocalPreviewAccess still reads
    webui_allow_remote_package_install: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "webuiAllowRemotePackageInstall",
            "webui_allow_remote_package_install",
        ),
    )  # allow non-local WebUI clients to install optional packages and agent skills
    script: ScriptToolsConfig = Field(default_factory=lambda: ScriptToolsConfig())
    mcp_servers: dict[str, MCPServerConfig] = Field(default_factory=dict)
    ssrf_whitelist: list[str] = Field(default_factory=list)  # CIDR ranges to exempt from SSRF blocking (e.g. ["100.64.0.0/10"] for Tailscale)


_CAPABILITY_EFFECTS = (
    "none", "read-workspace", "write-workspace", "network", "exec", "sudo",
)


class CapabilitiesConfig(Base):
    """Capability selection for the skills summary (spec 011 FR-010).

    - ``selection``: ``"all"`` (default) lists every skill, byte-identical to the prompt
      before spec 011; ``"filtered"`` types the turn (``nanobot.capabilities``) and lists
      only the ``top_k`` best skills that pass the type/effect filter.
    - ``ambient_types``: types every task has besides ``text/query`` (the gateway also
      adds ``host``).
    - ``allowed_effects``: effects a selected capability may declare.
    - ``enforce_certs`` (spec 012 FR-005/FR-006): workspace skills and script tools load
      only with a certificate that verifies against the trust store. Off by default:
      nothing is refused for lack of a certificate.
    - ``trust_dirs``: extra trust directories (``*.pub`` keys, ``revoked.jsonl``) read
      after the package's own (empty) one; ``~`` is expanded.
    - ``certified_boost`` (FR-007): the default ranker multiplies a certified
      capability's score by ``1 + certified_boost``.
    """

    selection: Literal["all", "filtered"] = "all"
    # Spec 010 FR-002: lint workspace skills at load. "warn" logs once per skill and finding
    # code; "refuse" skips a skill with any finding; "off" does not lint.
    lint: Literal["off", "warn", "refuse"] = "warn"
    top_k: int = Field(default=8, ge=1, le=64)
    ambient_types: list[str] = Field(default_factory=lambda: ["workspace"])
    allowed_effects: list[str] = Field(default_factory=lambda: list(_CAPABILITY_EFFECTS))
    enforce_certs: bool = False
    trust_dirs: list[str] = Field(default_factory=list)
    certified_boost: float = Field(default=0.10, ge=0.0, le=1.0)

    @field_validator("trust_dirs")
    @classmethod
    def _expand_trust_dirs(cls, value: list[str]) -> list[str]:
        return [str(Path(item).expanduser()) for item in value]

    @field_validator("ambient_types")
    @classmethod
    def _known_types(cls, value: list[str]) -> list[str]:
        from nanobot.capabilities.types import is_type

        unknown = [item for item in value if not is_type(item)]
        if unknown:
            raise ValueError(f"unknown capability type(s) {unknown}")
        return value

    @field_validator("allowed_effects")
    @classmethod
    def _known_effects(cls, value: list[str]) -> list[str]:
        unknown = [item for item in value if item not in _CAPABILITY_EFFECTS]
        if unknown:
            raise ValueError(f"unknown effect(s) {unknown}; expected {list(_CAPABILITY_EFFECTS)}")
        return value


class SlotRouteConfig(Base):
    """Routing limits for one schema slot (kernel router, I6).

    - ``ceiling``: the highest tier the slot may dispatch to without a recorded
      verification failure. Above it, the dispatch is a ``model.dispatch``
      capability request the host policy decides. ``None`` = no ceiling: any tier,
      no ``model.dispatch`` check.
    - ``start``: the tier the cascade tries first (after the solvers). ``None`` =
      ``"fast"`` clamped to the ceiling. An explicit ``start`` above the ceiling is
      checked like any other over-ceiling dispatch.
    """

    ceiling: ModelTier | None = None
    start: ModelTier | None = None


class RouterConfig(Base):
    """Per-slot routing limits. Empty (the default) = no ceilings anywhere."""

    slots: dict[str, SlotRouteConfig] = Field(default_factory=dict)


class PersonalityConfig(Base):
    """Owner-controlled personality permission; never editable by agent tools."""

    name: str = "Moeka"
    allow_self_edit: bool = False
    max_words: int = Field(default=150, ge=1, le=150)


class PeerConfig(Base):
    """Owner-paired peer endpoint; the secret must be supplied by the owner."""

    id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
    socket_path: str | None = None
    url: str | None = None
    secret: str = Field(repr=False)

    @field_validator("secret")
    @classmethod
    def validate_secret(cls, value: str) -> str:
        # Keep env references intact until the runtime config loader resolves
        # them; the peer transport performs the fail-closed strength check.
        if len(value) >= 32 or _ENV_REF_RE.fullmatch(value):
            return value
        raise ValueError("peer secret must be at least 32 characters or an environment reference")

    @model_validator(mode="after")
    def validate_endpoint(self) -> "PeerConfig":
        if bool(self.socket_path) == bool(self.url):
            raise ValueError("each peer requires exactly one of socket_path or url")
        if self.url and not self.url.startswith("https://"):
            raise ValueError("peer URLs must use https")
        return self


class PeerListenerConfig(Base):
    """Optional HTTPS inbox listener for peers outside the local machine."""

    host: str = "127.0.0.1"
    port: int = Field(default=11439, ge=1024, le=65535)
    cert_file: str
    key_file: str


class Config(BaseSettings):
    """Root configuration for nanobot."""

    _source_path: Path | None = PrivateAttr(default=None)

    personality: PersonalityConfig = Field(default_factory=PersonalityConfig)
    agents: AgentsConfig = Field(default_factory=AgentsConfig)
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    transcription: TranscriptionConfig = Field(default_factory=TranscriptionConfig)
    display: DisplayConfig = Field(default_factory=DisplayConfig)
    providers: ProvidersConfig = Field(default_factory=ProvidersConfig)
    model_routing: ModelRoutingConfig = Field(
        default_factory=ModelRoutingConfig,
        validation_alias=AliasChoices("modelRouting", "model_routing"),
        serialization_alias="modelRouting",
    )
    route_policy: RoutePolicyConfig = Field(
        default_factory=RoutePolicyConfig,
        validation_alias=AliasChoices("routePolicy", "route_policy"),
        serialization_alias="routePolicy",
    )
    api: ApiConfig = Field(default_factory=ApiConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    model_presets: dict[str, ModelPresetConfig] = Field(
        default_factory=dict,
        validation_alias=AliasChoices("modelPresets", "model_presets"),
        serialization_alias="modelPresets",
    )
    profiles: dict[str, AgentProfileConfig] = Field(default_factory=dict)
    router: RouterConfig = Field(default_factory=RouterConfig)
    capabilities: CapabilitiesConfig = Field(default_factory=CapabilitiesConfig)
    peers: list[PeerConfig] = Field(default_factory=list)
    peer_listener: PeerListenerConfig | None = None
    creative_bridge: CreativeBridgeConfig = Field(
        default_factory=CreativeBridgeConfig,
        validation_alias=AliasChoices("creativeBridge", "creative_bridge"),
        serialization_alias="creativeBridge",
    )

    def __init__(self, **values: Any) -> None:
        if not type(self).__pydantic_complete__:
            _resolve_tool_config_refs()
        super().__init__(**values)

    def bind_source_path(self, path: Path) -> None:
        """Record the config file that owns instance-level runtime data."""
        self._source_path = path.expanduser().resolve(strict=False)

    @property
    def source_path(self) -> Path | None:
        """The ``config.json`` this config was loaded from (``None`` = in-memory)."""
        return self._source_path

    @property
    def runtime_data_dir(self) -> Path | None:
        """Return the active instance data directory when loaded from a config path."""
        return self._source_path.parent if self._source_path is not None else None

    @model_validator(mode="after")
    def _validate_model_preset(self) -> "Config":
        # Keep persisted names accepted by previous releases loadable. New
        # names are normalized and checked case-insensitively at mutation
        # boundaries, where conflicts can be reported without breaking startup.
        if "default" in self.model_presets:
            raise ValueError("model_preset name 'default' is reserved for agents.defaults")
        name = self.agents.defaults.model_preset
        if name and name != "default" and name not in self.model_presets:
            raise ValueError(f"model_preset {name!r} not found in model_presets")
        dream_name = self.agents.defaults.dream.model_override
        if dream_name and dream_name != "default" and dream_name not in self.model_presets:
            raise ValueError(f"Dream model preset {dream_name!r} not found in model_presets")
        for fallback in self.agents.defaults.fallback_models:
            if isinstance(fallback, str) and fallback not in self.model_presets:
                raise ValueError(f"fallback_models entry {fallback!r} not found in model_presets")
        for profile_name, profile in self.profiles.items():
            preset = profile.model_preset
            if preset and preset != "default" and preset not in self.model_presets:
                raise ValueError(
                    f"profile {profile_name!r} references unknown model_preset {preset!r}"
                )
        return self

    def resolve_profile(self, name: str) -> AgentProfileConfig:
        """Return the named agent profile, raising ``KeyError`` when missing."""
        if name not in self.profiles:
            raise KeyError(f"profile {name!r} not found in profiles")
        return self.profiles[name]

    def resolve_default_preset(self) -> ModelPresetConfig:
        """Return the implicit `default` preset from agents.defaults fields."""
        d = self.agents.defaults
        return ModelPresetConfig(
            model=d.model, provider=d.provider, max_tokens=d.max_tokens,
            context_window_tokens=d.context_window_tokens,
            temperature=d.temperature, reasoning_effort=d.reasoning_effort,
        )

    def resolve_preset(self, name: str | None = None) -> ModelPresetConfig:
        """Return effective model params from a named preset or the implicit default."""
        name = self.agents.defaults.model_preset if name is None else name
        if not name or name == "default":
            return self.resolve_default_preset()
        if name not in self.model_presets:
            raise KeyError(f"model_preset {name!r} not found in model_presets")
        return self.model_presets[name]

    @property
    def workspace_path(self) -> Path:
        """Get expanded workspace path.

        Raises :class:`UnexpandedWorkspaceError` when the workspace string still
        contains an unexpanded ``${VAR}`` placeholder (e.g. ``MOEKA_WORKSPACE`` was
        not set in the environment). There is no fallback to the state home: a
        guessed instance root would put one instance's files into another's
        directory (spec 005 FR-025).
        """
        raw = self.agents.defaults.workspace
        ws = _expand_set_env_refs(raw)
        if "${" in ws:
            raise UnexpandedWorkspaceError(ws)
        if not ws.strip():
            # ``${MOEKA_WORKSPACE}`` expanded from an empty variable: the same failure.
            raise UnexpandedWorkspaceError(raw or "${MOEKA_WORKSPACE}")
        return Path(ws).expanduser()

    def match_provider(
        self,
        model: str | None = None,
        *,
        preset: ModelPresetConfig | None = None,
        has_credential: Callable[[str], bool] | None = None,
    ) -> tuple["ProviderConfig | None", str | None]:
        """Match provider config and its registry name. Returns (config, spec_name).

        A provider slot counts as keyed when its ``api_key`` is set in config or,
        with *has_credential*, when the host credential resolver has a key for
        that slot name (kernel hosts that keep keys out of config). ``None``
        keeps the config-only rule.
        """
        return self._match_provider(model, preset=preset, has_credential=has_credential)

    def _match_provider(
        self, model: str | None = None,
        *,
        preset: ModelPresetConfig | None = None,
        has_credential: Callable[[str], bool] | None = None,
    ) -> tuple["ProviderConfig | None", str | None]:
        """Match provider config and its registry name. Returns (config, spec_name)."""
        from nanobot.providers.registry import (
            PROVIDERS,
            find_by_name,
        )

        resolved = preset or self.resolve_preset()
        forced = resolved.provider

        def _keyed(p: ProviderConfig, name: str) -> bool:
            return bool(p.api_key) or (has_credential is not None and has_credential(name))

        def _custom_provider_by_name(name: str) -> tuple[ProviderConfig, str] | None:
            normalized = name.replace("-", "_").lower()
            for attr_name, provider in (self.providers.model_extra or {}).items():
                if not isinstance(provider, ProviderConfig):
                    continue
                if attr_name.replace("-", "_").lower() == normalized:
                    return provider, attr_name
            return None

        if forced != "auto":
            spec = find_by_name(forced)
            if spec:
                p = getattr(self.providers, spec.name, None)
                return (p, spec.name) if p else (None, None)
            custom = _custom_provider_by_name(forced)
            if custom is not None:
                return custom
            return None, None

        model_lower = (model or resolved.model).lower()
        model_normalized = model_lower.replace("-", "_")
        model_prefix = model_lower.split("/", 1)[0] if "/" in model_lower else ""
        normalized_prefix = model_prefix.replace("-", "_")
        prefixed_provider = find_by_name(model_prefix) if model_prefix else None

        def _kw_matches(kw: str) -> bool:
            kw = kw.lower()
            return kw in model_lower or kw.replace("-", "_") in model_normalized

        # Explicit provider prefix wins — prevents `github-copilot/...codex` matching openai_codex.
        for spec in PROVIDERS:
            if spec.is_transcription_only:
                continue
            p = getattr(self.providers, spec.name, None)
            if p and model_prefix and normalized_prefix == spec.name:
                if spec.is_oauth or spec.is_local or spec.is_direct or _keyed(p, spec.name):
                    return p, spec.name

        # Check for custom provider by prefix (e.g., "companyProxy/gpt-4").
        # Return the matching provider even when apiBase is missing, so a
        # malformed explicit prefix fails instead of falling through to a
        # different custom provider.
        if model_prefix:
            custom = _custom_provider_by_name(normalized_prefix)
            if custom is not None:
                return custom

        # Match by keyword (order follows PROVIDERS registry)
        for spec in PROVIDERS:
            if spec.is_transcription_only:
                continue
            p = getattr(self.providers, spec.name, None)
            if p and any(_kw_matches(kw) for kw in spec.keywords):
                # Local providers (Ollama, vLLM, …) keep model-family keywords
                # like "nemotron" or "llama" to enable bare-model auto-routing,
                # but those keywords collide with cloud-hosted variants of the
                # same family (e.g. `nvidia/nemotron-...` via OpenRouter). Only
                # honor a local keyword match when the user has actually
                # configured that local endpoint via `api_base` — mirrors the
                # gate already used by the local-fallback loop below.
                if spec.is_local:
                    # A qualified model belongs to its explicit provider or a
                    # gateway fallback, never to a different local provider
                    # whose model-family keyword happens to match.
                    foreign_prefix = bool(
                        prefixed_provider is not None and prefixed_provider.name != spec.name
                    )
                    if not p.api_base or foreign_prefix:
                        continue
                if spec.is_oauth or spec.is_local or spec.is_direct or _keyed(p, spec.name):
                    return p, spec.name

        # Fallback: configured local providers can route models without
        # provider-specific keywords (for example plain "llama3.2" on Ollama).
        # Prefer providers whose detect_by_base_keyword matches the configured api_base
        # (e.g. Ollama's "11434" in "http://localhost:11434") over plain registry order.
        local_fallback: tuple[ProviderConfig, str] | None = None
        if prefixed_provider is None:
            for spec in PROVIDERS:
                if not spec.is_local:
                    continue
                p = getattr(self.providers, spec.name, None)
                if not (p and p.api_base):
                    continue
                if spec.detect_by_base_keyword and spec.detect_by_base_keyword in p.api_base:
                    return p, spec.name
                if local_fallback is None:
                    local_fallback = (p, spec.name)
        if local_fallback:
            return local_fallback

        # Fallback: gateways first, then others (follows registry order)
        # OAuth providers are NOT valid fallbacks — they require explicit model selection
        for spec in PROVIDERS:
            if spec.is_oauth or spec.is_transcription_only:
                continue
            p = getattr(self.providers, spec.name, None)
            if p and _keyed(p, spec.name):
                return p, spec.name

        # Final fallback: check for any configured custom provider
        for attr_name, p in (self.providers.model_extra or {}).items():
            if isinstance(p, ProviderConfig) and p.api_base:
                return p, attr_name

        return None, None

    def get_provider(
        self,
        model: str | None = None,
        *,
        preset: ModelPresetConfig | None = None,
        has_credential: Callable[[str], bool] | None = None,
    ) -> ProviderConfig | None:
        """Get matched provider config (api_key, api_base, extra_headers). Falls back to first available."""
        p, _ = self._match_provider(model, preset=preset, has_credential=has_credential)
        return p

    def get_provider_name(
        self,
        model: str | None = None,
        *,
        preset: ModelPresetConfig | None = None,
        has_credential: Callable[[str], bool] | None = None,
    ) -> str | None:
        """Get the registry name of the matched provider (e.g. "deepseek", "openrouter")."""
        _, name = self._match_provider(model, preset=preset, has_credential=has_credential)
        return name

    def get_api_key(
        self,
        model: str | None = None,
        *,
        preset: ModelPresetConfig | None = None,
        has_credential: Callable[[str], bool] | None = None,
    ) -> str | None:
        """Get API key for the given model. Falls back to first available key."""
        p = self.get_provider(model, preset=preset, has_credential=has_credential)
        return p.api_key if p else None

    def get_api_base(
        self,
        model: str | None = None,
        *,
        preset: ModelPresetConfig | None = None,
        has_credential: Callable[[str], bool] | None = None,
    ) -> str | None:
        """Get API base URL for the given model, falling back to the provider default when present."""
        from nanobot.providers.registry import find_by_name

        p, name = self._match_provider(model, preset=preset, has_credential=has_credential)
        if p and p.api_base:
            return p.api_base
        if name == "moeka_gpu" and self.model_routing.enabled:
            return self.model_routing.gpu_api_base
        if name:
            spec = find_by_name(name)
            if spec and spec.default_api_base:
                return spec.default_api_base
        return None

    model_config = SettingsConfigDict(
        env_prefix="NANOBOT_",
        env_nested_delimiter="__",
    )


def _resolve_tool_config_refs() -> None:
    """Resolve forward references in ToolsConfig by importing tool config classes.

    Must be called after all modules are loaded (breaks circular imports).
    Re-exports the classes into this module's namespace so existing imports
    like ``from nanobot.config.schema import ExecToolConfig`` continue to work.
    """
    import sys

    from nanobot.agent.runner import RunnerLimits
    from nanobot.agent.tools.cli_apps import CliAppsToolConfig
    from nanobot.agent.tools.filesystem import FileToolsConfig
    from nanobot.agent.tools.image_generation import ImageGenerationToolConfig
    from nanobot.agent.tools.self import MyToolConfig
    from nanobot.agent.tools.shell import ExecToolConfig
    from nanobot.agent.tools.web import WebFetchConfig, WebSearchConfig, WebToolsConfig

    # Re-export into this module's namespace
    mod = sys.modules[__name__]
    mod.ExecToolConfig = ExecToolConfig  # type: ignore[attr-defined]
    mod.FileToolsConfig = FileToolsConfig  # type: ignore[attr-defined]
    mod.CliAppsToolConfig = CliAppsToolConfig  # type: ignore[attr-defined]
    mod.WebToolsConfig = WebToolsConfig  # type: ignore[attr-defined]
    mod.WebSearchConfig = WebSearchConfig  # type: ignore[attr-defined]
    mod.WebFetchConfig = WebFetchConfig  # type: ignore[attr-defined]
    mod.MyToolConfig = MyToolConfig  # type: ignore[attr-defined]
    mod.ImageGenerationToolConfig = ImageGenerationToolConfig  # type: ignore[attr-defined]
    mod.RunnerLimits = RunnerLimits  # type: ignore[attr-defined]

    AgentDefaults.model_rebuild()
    AgentProfileConfig.model_rebuild()
    ToolsConfig.model_rebuild()
    Config.model_rebuild()


# Eagerly resolve when the import chain allows it (no circular deps at this
# point).  If it fails (first import triggers a cycle), the rebuild will
# happen lazily when Config/ToolsConfig is first used at runtime.
_tool_refs_resolved = False


def _ensure_tool_config_refs_resolved() -> None:
    """Lazy retry hook for the rebuild — call before instantiating Config."""
    global _tool_refs_resolved
    if _tool_refs_resolved:
        return
    try:
        _resolve_tool_config_refs()
        _tool_refs_resolved = True
    except ImportError:
        pass


try:
    _resolve_tool_config_refs()
    _tool_refs_resolved = True
except ImportError:
    pass


_orig_config_init = Config.__init__
_orig_tools_init = ToolsConfig.__init__
_orig_agent_defaults_init = AgentDefaults.__init__
_orig_agent_profile_init = AgentProfileConfig.__init__


def _config_init_with_lazy_rebuild(self: Config, *args: Any, **kwargs: Any) -> None:
    _ensure_tool_config_refs_resolved()
    _orig_config_init(self, *args, **kwargs)


def _tools_init_with_lazy_rebuild(self: ToolsConfig, *args: Any, **kwargs: Any) -> None:
    _ensure_tool_config_refs_resolved()
    _orig_tools_init(self, *args, **kwargs)


def _agent_defaults_init_with_lazy_rebuild(self: AgentDefaults, *args: Any, **kwargs: Any) -> None:
    _ensure_tool_config_refs_resolved()
    _orig_agent_defaults_init(self, *args, **kwargs)


def _agent_profile_init_with_lazy_rebuild(self: AgentProfileConfig, *args: Any, **kwargs: Any) -> None:
    _ensure_tool_config_refs_resolved()
    _orig_agent_profile_init(self, *args, **kwargs)


Config.__init__ = _config_init_with_lazy_rebuild  # type: ignore[method-assign]
ToolsConfig.__init__ = _tools_init_with_lazy_rebuild  # type: ignore[method-assign]
AgentDefaults.__init__ = _agent_defaults_init_with_lazy_rebuild  # type: ignore[method-assign]
AgentProfileConfig.__init__ = _agent_profile_init_with_lazy_rebuild  # type: ignore[method-assign]
