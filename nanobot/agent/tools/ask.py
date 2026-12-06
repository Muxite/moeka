"""Tool for pausing a turn until the user answers."""

import json
from typing import Any, cast

from nanobot.agent.tools.base import Tool, description_from_file, tool_parameters
from nanobot.agent.tools.schema import ArraySchema, StringSchema, tool_parameters_schema

STRUCTURED_BUTTON_CHANNELS = frozenset({"telegram", "websocket"})


class AskUserInterrupt(BaseException):
    """Internal signal: the runner should stop and wait for user input."""

    def __init__(self, question: str, options: list[str] | None = None) -> None:
        self.question = question
        self.options = [str(option) for option in (options or []) if str(option)]
        super().__init__(question)


@tool_parameters(
    tool_parameters_schema(
        question=StringSchema(
            "The question to ask before continuing. Use this only when the task needs the user's answer."
        ),
        options=ArraySchema(
            StringSchema("A possible answer label"),
            description="Optional choices. The user may still reply with free text.",
        ),
        required=["question"],
    )
)
class AskUserTool(Tool):
    """Ask the user a blocking question."""

    @property
    def name(self) -> str:
        return "ask_user"

    description = description_from_file("ask_user")  # pyright: ignore[reportAssignmentType, reportIncompatibleMethodOverride]

    @property
    def exclusive(self) -> bool:
        return True

    async def execute(  # pyright: ignore[reportIncompatibleMethodOverride]
        self, question: str, options: list[str] | None = None, **_: Any
    ) -> Any:
        raise AskUserInterrupt(question=question, options=options)


def _tool_call_name(tool_call: dict[str, Any]) -> str:
    function: object = tool_call.get("function")
    if isinstance(function, dict):
        fn_name = cast("dict[str, Any]", function).get("name")
        if isinstance(fn_name, str):
            return fn_name
    name = tool_call.get("name")
    return name if isinstance(name, str) else ""


def _tool_call_arguments(tool_call: dict[str, Any]) -> dict[str, Any]:
    function: object = tool_call.get("function")
    raw: object = (
        cast("dict[str, Any]", function).get("arguments")
        if isinstance(function, dict)
        else tool_call.get("arguments")
    )
    if isinstance(raw, dict):
        return cast("dict[str, Any]", raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return cast("dict[str, Any]", parsed) if isinstance(parsed, dict) else {}
    return {}


def pending_ask_user_id(history: list[dict[str, Any]]) -> str | None:
    pending: dict[str, str] = {}
    for message in history:
        if message.get("role") == "assistant":
            calls = cast("list[object]", message.get("tool_calls") or [])
            for call in calls:
                if isinstance(call, dict):
                    tool_call = cast("dict[str, Any]", call)
                    call_id = tool_call.get("id")
                    if isinstance(call_id, str):
                        pending[call_id] = _tool_call_name(tool_call)
        elif message.get("role") == "tool":
            tool_call_id = message.get("tool_call_id")
            if isinstance(tool_call_id, str):
                pending.pop(tool_call_id, None)
    for tool_call_id, name in reversed(pending.items()):
        if name == "ask_user":
            return tool_call_id
    return None


def ask_user_tool_result_messages(
    system_prompt: str,
    history: list[dict[str, Any]],
    tool_call_id: str,
    content: str,
) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": system_prompt},
        *history,
        {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "name": "ask_user",
            "content": content,
        },
    ]


def ask_user_options_from_messages(messages: list[dict[str, Any]]) -> list[str]:
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        for call in reversed(cast("list[object]", message.get("tool_calls") or [])):
            if not isinstance(call, dict):
                continue
            tool_call = cast("dict[str, Any]", call)
            if _tool_call_name(tool_call) != "ask_user":
                continue
            options = _tool_call_arguments(tool_call).get("options")
            if isinstance(options, list):
                return [str(option) for option in cast("list[object]", options) if isinstance(option, str)]
    return []


def ask_user_outbound(
    content: str | None,
    options: list[str],
    channel: str,
) -> tuple[str | None, list[list[str]]]:
    if not options:
        return content, []
    if channel in STRUCTURED_BUTTON_CHANNELS:
        return content, [options]
    option_text = "\n".join(f"{index}. {option}" for index, option in enumerate(options, 1))
    return f"{content}\n\n{option_text}" if content else option_text, []
