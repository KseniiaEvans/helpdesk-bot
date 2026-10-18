import asyncio
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable
import json
import hashlib
from logger import log_event

IDEM_TTL_S = 24 * 3600


class ToolCategory(str, Enum):
    READ = "read"            # можна повторювати, без підтвердження
    SIDE_EFFECT = "side_effect"  # потребує ключа ідемпотентності; у W4 — approval


@dataclass(frozen=True)
class ToolSpec:
    name: str
    category: ToolCategory
    timeout_s: float
    schema: dict  # JSON Schema аргументів
    handler: Callable[[dict], Awaitable[str]]
    timeout_message: str = "не вдалося виконати дію вчасно, спробуйте пізніше"


async def _lookup_order(args: dict) -> str:
    return "статус: оплачено, доставку призначено"


async def _create_ticket(args: dict) -> str:
    return f"тікет #T-{uuid.uuid4().hex[:4]}"


TOOLS: dict[str, ToolSpec] = {
    spec.name: spec
    for spec in [
        ToolSpec(
            name="lookup_order",
            category=ToolCategory.READ,
            timeout_s=3.0,
            schema={"type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"]},
            handler=_lookup_order,
            timeout_message="не вдалося перевірити статус, спробуйте пізніше",
        ),
        ToolSpec(
            name="create_ticket",
            category=ToolCategory.SIDE_EFFECT,
            timeout_s=5.0,
            schema={"type": "object",
                    "properties": {"subject": {"type": "string"}},
                    "required": ["subject"]},
            handler=_create_ticket,
            # поки що не перевірить, проте далі буде реалізовано через /approvals
            timeout_message="не вдалося підтвердити створення тікета — не повторюйте запит, оператор перевірить",
        ),
    ]
}


def action_key(conversation_id, tool_name: str, args: dict, user_id: str | None = None) -> str:
    raw = f"{conversation_id}|{tool_name}|{json.dumps(args, sort_keys=True)}|{user_id}"
    return hashlib.sha256(raw.encode()).hexdigest()


async def run_tool(name: str, args: dict,
                   idem_key: str | None = None, redis=None) -> tuple[str | None, bool]:
    spec = TOOLS.get(name)
    if spec is None:
        return None, False

    use_idem = spec.category is ToolCategory.SIDE_EFFECT and idem_key and redis is not None
    redis_key = f"idem:{name}:{idem_key}"

        # повтор з тим самим ключем → повертаємо попередній результат, не виконуємо вдруге
    if use_idem:
        try:
            previous = await redis.get(redis_key)
        except Exception as e:
            # Redis недоступний → виконуємо БЕЗ захисту від дублів (fail-open), але фіксуємо в лозі
            log_event("idem_error", op="get", tool=name, error=repr(e))
            previous = None
        if previous is not None:
            return previous, False

    try:
        result = await asyncio.wait_for(spec.handler(args), timeout=spec.timeout_s)
    except asyncio.TimeoutError:
        return None, True

    if use_idem:
        try:
            await redis.set(redis_key, result, nx=True, ex=IDEM_TTL_S)
        except Exception as e:
            log_event("idem_error", op="set", tool=name, error=repr(e))
    return result, False