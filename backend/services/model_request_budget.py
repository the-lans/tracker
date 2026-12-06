"""
Лимит обращений к модели, проверяемый шлюзом до отправки провайдеру.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from redis.asyncio import Redis

from clients.agent_types import AgentError
from services.redis_connection import redis_connection
from services.session_timing import HEARTBEAT_TTL_SECONDS

# Лимит живёт дольше токена: при задержке пульса не возникает окна
# с действующим токеном и уже исчезнувшим ограничением.
BUDGET_TTL_SECONDS = 2 * HEARTBEAT_TTL_SECONDS

_CONSUME = """
local remaining = redis.call('GET', KEYS[1])
if not remaining then return 1 end
if tonumber(remaining) <= 0 then
    redis.call('SET', KEYS[1], -1, 'KEEPTTL')
    return 0
end
redis.call('DECR', KEYS[1])
return 1
"""


def budget_key(token: str) -> str:
    return f"llm:budget:{hashlib.sha256(token.encode()).hexdigest()}"


async def consume_request(redis: Redis, token: str) -> bool:
    return bool(await redis.eval(_CONSUME, 1, budget_key(token)))


@dataclass
class ModelRequestBudget:
    redis: Redis
    key: str

    async def exceeded(self) -> bool:
        return await self.redis.get(self.key) == b"-1"


@asynccontextmanager
async def model_request_budget(token: str, limit: int) -> AsyncIterator[ModelRequestBudget]:
    if not token or limit < 1:
        raise AgentError("Не настроен токен или лимит обращений к модели")
    async with redis_connection() as redis:
        key = budget_key(token)
        await redis.set(key, limit, ex=BUDGET_TTL_SECONDS)
        try:
            yield ModelRequestBudget(redis, key)
        finally:
            await redis.delete(key)
