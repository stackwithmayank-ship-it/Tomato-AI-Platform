# Pydantic request schemas for the OpenAI-compatible /v1/chat/completions endpoint.
# Validates messages, tool definitions, generation options, and Tomato's prompt extension.

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Function(BaseModel):
    name: str
    arguments: str


class ToolCall(BaseModel):
    id: str
    type: Literal["function"] = "function"
    function: Function


class Message(BaseModel):
    model_config = ConfigDict(extra="ignore")  # SDKs echo fields such as refusal and audio
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[dict] | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None


class PromptRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(pattern=r"^[a-z0-9-]{1,80}$")
    alias: Literal["development", "staging", "production"] = "production"
    version: int | None = None
    variables: dict[str, str] = Field(default_factory=dict)


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str = Field(min_length=1, max_length=80)  # unknown names follow the team policy
    messages: list[Message] = Field(min_length=1, max_length=100)
    temperature: float | None = Field(None, ge=0, le=2)
    max_tokens: int | None = Field(None, ge=1, le=8192)
    max_completion_tokens: int | None = Field(None, ge=1, le=8192)
    stream: bool = False
    stream_options: dict | None = None
    tools: list[dict] | None = None
    tool_choice: str | dict | None = None
    response_format: dict | None = None
    n: Literal[1] = 1
    prompt: PromptRef | None = None  # Tomato extension
