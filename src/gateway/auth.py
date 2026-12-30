"""Gateway API keys: `gw_<key ID>_<secret>`."""

import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from gateway.domain.errors import GatewayError
from gateway.domain.team import Principal
from gateway.ledger.repository import KeyRecord, Repository

log = logging.getLogger(__name__)

_CHANNEL = "keys:changed"
_FRESH_S = 30.0
_STALE_S = 300.0  # how long a known key keeps working while Postgres is down
_MAX_CACHED = 10_000


def generate_key() -> tuple[str, str, bytes]:
    """Return a key's ID, the full key to show once, and the hash to store."""
    key_id, secret = secrets.token_hex(8), secrets.token_hex(32)
    return key_id, f"gw_{key_id}_{secret}", _hash(secret)


def _hash(secret: str) -> bytes:
    # Fast on purpose. Slow hashes protect guessable passwords, not 256 random bits.
    return hashlib.sha256(secret.encode()).digest()


def _denied() -> GatewayError:
    return GatewayError(401, "invalid_api_key", "The API key is missing, wrong or expired.")


class Authenticator:
    def __init__(self, repository: Repository, redis: Redis) -> None:
        self._repository = repository
        self._redis = redis
        self._cache: OrderedDict[str, tuple[float, KeyRecord | None]] = OrderedDict()

    async def authenticate(self, token: str | None) -> Principal:
        prefix, _, rest = (token or "").partition("_")
        key_id, _, secret = rest.partition("_")
        if prefix != "gw" or not secret or len(key_id) > 32:
            raise _denied()
        record = await self._find(key_id)
        if record is None or not hmac.compare_digest(record.secret_hash, _hash(secret)):
            raise _denied()
        if record.expires_at and record.expires_at <= datetime.now(UTC):
            raise _denied()
        return Principal(key_id, record.team)

    async def announce_change(self) -> None:
        """Make every replica reload keys and teams."""
        self._cache.clear()
        try:
            await cast(Any, self._redis).publish(_CHANNEL, "1")
        except (RedisError, OSError) as exc:
            log.warning("replicas will notice this change within %ss: %s", _FRESH_S, exc)

    async def run(self) -> None:
        """Listen for changes made through other replicas. Runs until cancelled."""
        while True:
            try:
                async with cast(Any, self._redis).pubsub() as pubsub:
                    await pubsub.subscribe(_CHANNEL)
                    while True:
                        message = await pubsub.get_message(
                            ignore_subscribe_messages=True, timeout=10.0
                        )
                        if message:
                            self._cache.clear()
            except (RedisError, OSError) as exc:
                log.warning("not hearing about key changes: %s", exc)
                await asyncio.sleep(1)

    async def _find(self, key_id: str) -> KeyRecord | None:
        now = time.monotonic()
        cached = self._cache.get(key_id)
        if cached and now - cached[0] < _FRESH_S:
            return cached[1]
        try:
            record = await self._repository.find_key(key_id)
        except (SQLAlchemyError, OSError) as exc:
            if cached and now - cached[0] < _STALE_S:
                return cached[1]
            raise GatewayError(
                503, "keys_unavailable", "API keys cannot be checked right now.", "server_error"
            ) from exc
        # Unknown keys are remembered too, so guessing does not load the database.
        self._cache[key_id] = (now, record)
        self._cache.move_to_end(key_id)
        if len(self._cache) > _MAX_CACHED:
            self._cache.popitem(last=False)
        return record
