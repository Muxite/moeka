"""Adapt a plain Python callable into a moeka :class:`Tool`.

This is the bridge that lets a host application "connect actions in code" to the
agent: any sync or async function becomes a tool the LLM can call, with its JSON
Schema derived from type hints (or supplied explicitly).
"""

from __future__ import annotations

import asyncio
import contextvars
import enum
import functools
import inspect
import types
import typing
from collections.abc import Callable, Sequence
from concurrent.futures import Executor
from typing import Any, cast, get_args, get_origin, get_type_hints

from nanobot.agent.tools.base import Tool, ToolResult, capability_request

if typing.TYPE_CHECKING:
    from pydantic import BaseModel

    from nanobot.kernel.policy import CapabilityRequest

# Python annotation -> JSON Schema "type" string.
_PY_TO_JSON: dict[type[Any], str] = {
    str: "string",
    bool: "boolean",
    int: "integer",
    float: "number",
    list: "array",
    dict: "object",
}


def _json_type_for(annotation: Any) -> dict[str, Any]:
    """Map a Python annotation to a JSON Schema fragment.

    Handles bare builtins, ``Optional[X]`` / ``X | None`` (marks nullable), and
    parameterized ``list[T]`` (emits an ``items`` fragment). Unknown annotations
    fall back to an unconstrained schema (no ``type``), which validates anything.
    """
    if annotation is inspect.Parameter.empty or annotation is Any:
        return {}

    origin = get_origin(annotation)

    # Optional[X] / Union[X, None] / X | None -> nullable fragment of non-None arm.
    if origin is typing.Union or origin is types.UnionType:
        args = [a for a in get_args(annotation) if a is not type(None)]
        has_none = len(get_args(annotation)) != len(args)
        if len(args) == 1:
            frag = _json_type_for(args[0])
        else:
            frag = {}  # genuine multi-type union -> unconstrained
        if has_none and "type" in frag:
            frag["type"] = [frag["type"], "null"]
        return frag

    # Parameterized containers: list[T], dict[K, V].
    if origin in (list, set, tuple):
        frag: dict[str, Any] = {"type": "array"}
        item_args = get_args(annotation)
        if item_args:
            inner = _json_type_for(item_args[0])
            if inner:
                frag["items"] = inner
        return frag
    if origin is dict:
        return {"type": "object"}

    if isinstance(annotation, type):
        # Enum -> enum of member values.
        if issubclass(annotation, enum.Enum):
            return {"enum": [m.value for m in annotation]}
        json_type = _PY_TO_JSON.get(cast("type[Any]", annotation))
        if json_type:
            return {"type": json_type}

    return {}


def _schema_from_signature(fn: Callable[..., Any]) -> dict[str, Any]:
    """Build a JSON-Schema ``parameters`` object from a callable's signature.

    Required params are those without a default. ``*args``/``**kwargs`` and a
    leading ``self``/``cls`` are skipped. Untyped callables yield an empty
    properties object (the LLM may pass anything).
    """
    sig = inspect.signature(fn)
    try:
        hints = get_type_hints(fn)
    except Exception:
        hints = {}

    properties: dict[str, Any] = {}
    required: list[str] = []
    for name, param in sig.parameters.items():
        if name in ("self", "cls"):
            continue
        if param.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        annotation = hints.get(name, param.annotation)
        properties[name] = _json_type_for(annotation)
        if param.default is inspect.Parameter.empty:
            required.append(name)

    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _is_model_instance(value: Any) -> bool:
    """True for a pydantic model instance (not the class)."""
    return (
        not isinstance(value, type)
        and callable(getattr(value, "model_dump", None))
        and isinstance(getattr(value, "__dict__", None), dict)
    )


def _field_values(value: Any) -> Any:
    """Raw field values of a model instance, recursively, for re-validation by name.

    Nested model instances become dicts too, so they are re-validated rather than
    returned as is. Extra fields (``extra="allow"``) are included.
    """
    if _is_model_instance(value):
        data = {k: _field_values(v) for k, v in value.__dict__.items()}
        extra = getattr(value, "__pydantic_extra__", None)
        if isinstance(extra, dict):
            data.update({k: _field_values(v) for k, v in cast("dict[Any, Any]", extra).items()})
        return data
    if isinstance(value, (list, tuple)):
        return [_field_values(v) for v in cast("list[Any] | tuple[Any, ...]", value)]
    if isinstance(value, dict):
        return {k: _field_values(v) for k, v in cast("dict[Any, Any]", value).items()}
    return value


def _is_async_callable(fn: Any) -> bool:
    """A coroutine function (also behind ``functools.partial`` or as ``__call__``)."""
    while isinstance(fn, functools.partial):
        fn = fn.func
    return inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(
        getattr(fn, "__call__", None)
    )


# The executor sync callables run on; ``None`` = ``asyncio.to_thread`` (the loop's
# default executor). A kernel sets its own action pool for the duration of each
# agent run, so blocking host actions cannot starve the default executor that
# memory search and built-in tools share.
ACTION_EXECUTOR: contextvars.ContextVar[Executor | None] = contextvars.ContextVar(
    "moeka_action_executor", default=None,
)


class FunctionTool(Tool):
    """Adapts a plain (sync or async) Python callable into a moeka Tool.

    Instances are created dynamically by a host (not auto-discovered), so
    ``_plugin_discoverable`` is False. The callable is invoked with validated,
    cast keyword arguments and its return value is passed straight back to the
    agent loop (string or content blocks). A coroutine function is awaited on the
    caller's loop; any other callable runs in a worker thread (the running kernel's
    action pool, see :data:`ACTION_EXECUTOR`, else ``asyncio.to_thread``; either way
    in a copy of the context, so trace spans and budget attribution still apply), so
    a blocking action never stalls the loop and may itself call blocking ``*_sync``
    APIs of the kernel it runs on.

    ``output_model`` (optional, typed calls, design 5b): a pydantic model the return
    value must validate against. A dict, a model instance or JSON text is validated
    through ``nanobot.api.complete._coerce_json`` (the same path ``acomplete_json``
    uses) and returned as ``ToolResult(<model JSON>, structured=<model instance>)``;
    a mismatch returns ``ToolResult.error`` with ``RESULT_SCHEMA_MARKER`` and the field
    paths, never raises. ``output_schema`` is then the model's JSON Schema (it declares
    the tool as typed). A returned model instance is re-validated from its raw field
    values, by field name and recursively through nested models, lists and dicts
    (pydantic would otherwise return it unchecked; its serialized dump is not used, since
    aliases, ``exclude=True`` and serializers change it). So the instance attached is
    always freshly validated, and the kernel's ``validate_result`` trusts it (for this
    exact class only) rather than re-checking its dumped form.
    Without it the return value passes exactly as before.

    ``capabilities`` (optional): what every call needs, as ``CapabilityRequest``s or
    bare capability names (a name means that capability with an empty resource).
    ``capabilities(params)`` returns the whole declaration for every call, so the
    kernel gate evaluates it like any built-in tool's, and it is the tool's static
    ``capability_surface``. Default: none (the gate only runs its floors).
    """

    _plugin_discoverable = False
    # Per instance (set from ``capabilities``); declared here so ``capability_surface``
    # trusts it (it must sit on the class that overrides ``capabilities``).
    _capability_names: frozenset[str] | None = frozenset()

    def __init__(
        self,
        fn: Callable[..., Any],
        *,
        name: str | None = None,
        description: str | None = None,
        parameters: dict[str, Any] | None = None,
        read_only: bool = False,
        output_model: type[BaseModel] | None = None,
        capabilities: Sequence[CapabilityRequest | str] = (),
    ) -> None:
        if not callable(fn):
            raise TypeError(f"FunctionTool expects a callable, got {type(fn).__name__}")
        self._fn = fn
        self._name = name or getattr(fn, "__name__", None) or "anonymous_action"
        doc = inspect.getdoc(fn) or ""
        self._description = description or doc.split("\n\n")[0].strip() or self._name
        self._parameters = parameters if parameters is not None else _schema_from_signature(fn)
        self._read_only = read_only
        self._output_model = output_model
        if output_model is not None:
            self.output_schema = output_model.model_json_schema()
        if isinstance(capabilities, str):
            raise TypeError("FunctionTool capabilities must be a sequence, not a str")
        declared: list[CapabilityRequest] = []
        for item in capabilities:
            if isinstance(item, str):
                item = capability_request(item)
            elif not isinstance(getattr(item, "capability", None), str):
                raise TypeError(
                    f"FunctionTool capabilities items must be CapabilityRequest or str, "
                    f"got {item!r}"
                )
            declared.append(item)
        self._declared_capabilities: tuple[CapabilityRequest, ...] = tuple(declared)
        self._capability_names = frozenset(r.capability for r in declared)

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    @property
    def read_only(self) -> bool:
        return self._read_only

    def capabilities(self, params: dict[str, Any]) -> list[CapabilityRequest]:
        """The declared capabilities (the same for every call)."""
        return list(self._declared_capabilities)

    @property
    def output_model(self) -> type[BaseModel] | None:
        """The pydantic model results are validated with (``None``: untyped)."""
        return self._output_model

    async def execute(self, **kwargs: Any) -> Any:
        if _is_async_callable(self._fn):
            result = self._fn(**kwargs)
        elif (executor := ACTION_EXECUTOR.get()) is not None:
            call = functools.partial(contextvars.copy_context().run, self._fn, **kwargs)
            result = await asyncio.get_running_loop().run_in_executor(executor, call)
        else:
            result = await asyncio.to_thread(self._fn, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        if self._output_model is not None:
            return self._typed_result(result)
        return cast("str | list[Any]", result) if isinstance(result, (str, list)) else str(result)

    def _typed_result(self, result: Any) -> ToolResult:
        """Validate *result* against ``output_model`` (see the class docstring)."""
        import json

        from nanobot.api.complete import _coerce_json  # lazy: api imports core
        from nanobot.kernel.typed import pydantic_problems, result_schema_error

        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                return result_schema_error(self._name, [
                    "(value): not valid JSON, expected a value matching the declared "
                    "output schema",
                ])
        try:
            if _is_model_instance(result):
                # pydantic returns an existing instance as is (revalidate_instances=
                # "never"), so a model_construct()-ed or mutated instance would pass
                # unchecked. Validate its raw field VALUES (by field name), not its
                # serialized dump, which aliases, exclude=True and serializers change.
                model = cast("type[BaseModel]", self._output_model).model_validate(
                    _field_values(result), by_name=True,
                )
            else:
                model = _coerce_json(result, self._output_model)
        except Exception as exc:  # noqa: BLE001 - a bad return value is a tool error
            return result_schema_error(self._name, pydantic_problems(exc))
        return ToolResult(model.model_dump_json(), structured=model)
