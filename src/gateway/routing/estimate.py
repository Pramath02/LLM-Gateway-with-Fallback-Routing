"""Fast token estimates for admission control.

Exact tokenizers cost CPU time on the event loop and do not exist for every provider.
An estimate is enough, because settlement replaces it with the provider's real count.
"""

import json

from gateway.domain.chat import ChatRequest

_INITIAL_BYTES_PER_TOKEN = 3.5
_LEARNING_RATE = 0.05
_SAFETY_MARGIN = 1.15
_TOKENS_PER_MESSAGE = 6
_INITIAL_OUTPUT_TOKENS = 300.0


def text_bytes(request: ChatRequest) -> int:
    """Measure everything the model reads as text. Bytes track tokens across languages."""
    total = 0
    for message in request.messages:
        content = message.content
        if isinstance(content, str):
            total += len(content.encode())
        elif content:
            total += sum(len(part.text.encode()) for part in content if part.type == "text")
        if message.role == "assistant":
            for call in message.tool_calls or []:
                total += len(call.function.name) + len(call.function.arguments.encode())
    for tool in request.tools or []:
        total += len(json.dumps(tool.model_dump(exclude_none=True)))
    if request.response_format:
        total += len(request.response_format.model_dump_json(by_alias=True))
    return total


class TokenEstimator:
    """Learns each model's bytes-per-token ratio from the usage it reports."""

    def __init__(self) -> None:
        self._ratios: dict[str, float] = {}
        self._outputs: dict[str, float] = {}

    def _ratio(self, model: str) -> float:
        return self._ratios.get(model, _INITIAL_BYTES_PER_TOKEN)

    def input_tokens(self, model: str, size: int, messages: int, images: int) -> int:
        text = size / self._ratio(model) * _SAFETY_MARGIN
        return int(text) + messages * _TOKENS_PER_MESSAGE + images

    def output_tokens(self, model: str, size: int) -> int:
        return round(size / self._ratio(model))

    def expected_output(self, model: str) -> int:
        """Typical answer length, for rate limits that may overshoot and recover."""
        return round(self._outputs.get(model, _INITIAL_OUTPUT_TOKENS))

    def learn_output(self, model: str, tokens: int) -> None:
        average = self._outputs.get(model, _INITIAL_OUTPUT_TOKENS)
        self._outputs[model] = average + _LEARNING_RATE * (tokens - average)

    def learn(self, model: str, size: int, actual_tokens: int) -> None:
        if size < 200 or actual_tokens <= 0:
            return  # fixed overhead dominates short prompts
        observed = min(8.0, max(1.0, size / actual_tokens))
        ratio = self._ratio(model)
        self._ratios[model] = ratio + _LEARNING_RATE * (observed - ratio)
