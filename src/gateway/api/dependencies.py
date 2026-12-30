"""What endpoints need: shared services and the caller's identity."""

import hmac
from dataclasses import dataclass
from typing import Annotated, cast

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import SecretStr

from gateway.auth import Authenticator
from gateway.domain.errors import GatewayError
from gateway.domain.team import Principal
from gateway.ledger.repository import Repository
from gateway.service import ChatService


@dataclass(frozen=True, slots=True)
class Services:
    """Everything built at startup."""

    chat: ChatService
    authenticator: Authenticator
    repository: Repository
    admin_token: SecretStr | None
    max_body_bytes: int


def _services(request: Request) -> Services:
    return cast(Services, request.app.state.services)


ServicesDep = Annotated[Services, Depends(_services)]
_key = HTTPBearer(auto_error=False, scheme_name="Gateway key")
_admin = HTTPBearer(auto_error=False, scheme_name="Admin token")


async def _principal(
    services: ServicesDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_key)],
) -> Principal:
    return await services.authenticator.authenticate(
        credentials.credentials if credentials else None
    )


PrincipalDep = Annotated[Principal, Depends(_principal)]


async def require_admin(
    services: ServicesDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_admin)],
) -> None:
    if services.admin_token is None:
        raise GatewayError(404, "not_found", "The admin API is turned off.")
    expected = services.admin_token.get_secret_value().encode()
    given = credentials.credentials.encode() if credentials else b""
    if not hmac.compare_digest(given, expected):
        raise GatewayError(401, "invalid_admin_token", "The admin token is missing or wrong.")
