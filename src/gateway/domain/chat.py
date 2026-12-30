"""The chat request the gateway accepts, and the events every provider is reduced to."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, model_validator


class _Closed(BaseModel):
    """Unknown fields are errors: a parameter the gateway ignores is worse than one it refuses."""

    model_config = ConfigDict(extra="forbid")


class TextPart(_Closed):
    type: Literal["text"] = "text"
    text: str


class ImageUrl(_Closed):
    url: str
    detail: Literal["auto", "low", "high", "original"] | None = None


class ImagePart(_Closed):
    type: Literal["image_url"] = "image_url"
    image_url: ImageUrl


type TextContent = str | list[TextPart]
type UserContent = str | list[Annotated[TextPart | ImagePart, Field(discriminator="type")]]


class FunctionCall(_Closed):
    name: str
    arguments: str


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="ignore")  # SDKs echo back stream-only fields such as index

    id: str
    type: Literal["function"] = "function"
    function: FunctionCall


class SystemMessage(_Closed):
    role: Literal["system", "developer"]
    content: TextContent
    name: str | None = None


class UserMessage(_Closed):
    role: Literal["user"]
    content: UserContent
    name: str | None = None


class AssistantMessage(BaseModel):
    # Clients send back what the API returned, including response-only fields.
    model_config = ConfigDict(extra="ignore")

    role: Literal["assistant"]
    content: TextContent | None = None
    refusal: str | None = None
    tool_calls: list[ToolCall] | None = None


class ToolMessage(_Closed):
    role: Literal["tool"]
    content: TextContent
    tool_call_id: str


type Message = Annotated[
    SystemMessage | UserMessage | AssistantMessage | ToolMessage, Field(discriminator="role")
]


class FunctionSpec(_Closed):
    name: str
    description: str | None = None
    parameters: dict[str, Any] | None = None
    strict: bool | None = None


class Tool(_Closed):
    type: Literal["function"]
    function: FunctionSpec


class NamedFunction(_Closed):
    name: str


class NamedToolChoice(_Closed):
    type: Literal["function"]
    function: NamedFunction


class JsonSchemaSpec(_Closed):
    name: str
    description: str | None = None
    schema_: Annotated[dict[str, Any], Field(alias="schema")]
    strict: bool | None = None


class TextFormat(_Closed):
    type: Literal["text"]


class JsonObjectFormat(_Closed):
    type: Literal["json_object"]


class JsonSchemaFormat(_Closed):
    type: Literal["json_schema"]
    json_schema: JsonSchemaSpec


class StreamOptions(_Closed):
    include_usage: bool = False


class ChatRequest(_Closed):
    model: str
    messages: Annotated[list[Message], Field(min_length=1)]
    stream: bool = False
    stream_options: StreamOptions | None = None
    max_tokens: PositiveInt | None = None
    max_completion_tokens: PositiveInt | None = None
    n: Literal[1] | None = None
    stop: str | list[str] | None = None
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    top_p: Annotated[float, Field(ge=0, le=1)] | None = None
    presence_penalty: Annotated[float, Field(ge=-2, le=2)] | None = None
    frequency_penalty: Annotated[float, Field(ge=-2, le=2)] | None = None
    seed: int | None = None
    reasoning_effort: str | None = None
    user: str | None = None
    tools: list[Tool] | None = None
    tool_choice: Literal["none", "auto", "required"] | NamedToolChoice | None = None
    parallel_tool_calls: bool | None = None
    response_format: (
        Annotated[
            TextFormat | JsonObjectFormat | JsonSchemaFormat,
            Field(discriminator="type"),
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def _one_output_limit(self) -> Self:
        if self.max_tokens is not None and self.max_completion_tokens is not None:
            raise ValueError("set only one of max_tokens and max_completion_tokens")
        return self

    @property
    def output_limit(self) -> int | None:
        return self.max_completion_tokens or self.max_tokens

    @property
    def has_images(self) -> bool:
        return self.image_count > 0

    @property
    def image_count(self) -> int:
        return sum(
            isinstance(part, ImagePart)
            for message in self.messages
            if isinstance(message, UserMessage) and isinstance(message.content, list)
            for part in message.content
        )


def text_of(content: TextContent | None) -> str:
    if content is None:
        return ""
    return content if isinstance(content, str) else "".join(part.text for part in content)


class FinishReason(StrEnum):
    STOP = "stop"
    LENGTH = "length"
    TOOL_CALLS = "tool_calls"
    CONTENT_FILTER = "content_filter"


@dataclass(frozen=True, slots=True)
class Usage:
    """Token counts that never overlap, whatever the provider's own convention."""

    input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0

    @property
    def prompt(self) -> int:
        return self.input + self.cache_read + self.cache_write

    @property
    def total(self) -> int:
        return self.prompt + self.output


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str


@dataclass(frozen=True, slots=True)
class RefusalDelta:
    text: str


@dataclass(frozen=True, slots=True)
class ToolCallDelta:
    """A piece of a tool call. `id` and `name` arrive only with the first piece."""

    index: int
    id: str | None = None
    name: str | None = None
    arguments: str = ""


@dataclass(frozen=True, slots=True)
class Finish:
    reason: FinishReason


type Event = TextDelta | RefusalDelta | ToolCallDelta | Finish | Usage
