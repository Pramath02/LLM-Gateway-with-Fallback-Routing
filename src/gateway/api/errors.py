"""Turns GatewayError into an OpenAI-style error response."""

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from gateway.domain.errors import GatewayError


def install(app: FastAPI) -> None:
    async def render(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, GatewayError)  # noqa: S101
        headers = dict(exc.headers)
        if request_id := getattr(request.state, "request_id", None):
            headers["x-gateway-request-id"] = request_id
        return JSONResponse(exc.body(), status_code=exc.status, headers=headers)

    app.add_exception_handler(GatewayError, render)
