import asyncio
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Awaitable, Callable
import json
import hashlib
from app.observability.logger import log_event
from app.observability.stats import incr_failure
import re

IDEM_TTL_S = 24 * 3600         # скільки пам'ятаємо результат виконаної дії
IDEM_PENDING_TTL_S = 15 * 60   # скільки блокуємо повтор, якщо результат дії невідомий (таймаут)
PENDING = "__pending__"        # маркер «дію захоплено, результату ще немає»

_JSON_TYPES = {"string": str, "integer": int, "number": (int, float),
               "boolean": bool, "object": dict, "array": list}
ORDER_ID_RE = re.compile(r"#\s*(\d{1,12})\b")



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
    requires_approval: bool
    timeout_message: str = "не вдалося виконати дію вчасно, спробуйте пізніше"
    busy_message: str = "така сама дія вже виконується, зачекайте"
    unavailable_message: str = "зараз не можу безпечно виконати дію, підключаю оператора"
    invalid_args_message: str = "не вистачає даних для дії, уточніть, будь ласка"
    error_message: str = "не вдалося виконати дію, спробуйте пізніше"


class ToolStatus(str, Enum):
    OK = "ok"
    TIMEOUT = "timeout"
    IN_PROGRESS = "in_progress"
    UNAVAILABLE = "unavailable"
    INVALID_ARGS = "invalid_args"
    UNKNOWN_TOOL = "unknown_tool"
    NEEDS_APPROVAL = "needs_approval"
    ERROR = "error"


@dataclass(frozen=True)
class ToolResult:
    status: ToolStatus
    text: str | None = None   # що дописати у відповідь користувачу


async def _lookup_order(args: dict) -> str:
    return f"замовлення #{args['order_id']}, статус: оплачено, доставку призначено"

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
            requires_approval=False,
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
            requires_approval=True,
            timeout_message="не вдалося підтвердити створення тікета — не повторюйте запит, оператор перевірить",
            busy_message="тікет уже створюється або його перевіряє оператор — не повторюйте запит"
        ),
    ]
}



def fill_missing_args(tool_name: str, args, user_message: str):
    """Mock шле порожні arguments → доповнюємо ЛИШЕ відсутні поля з тексту користувача."""
    if not isinstance(args, dict):
        return args
    args = dict(args)
    if tool_name == "lookup_order" and not args.get("order_id"):
        m = ORDER_ID_RE.search(user_message)
        if m:
            args["order_id"] = m.group(1)
    elif tool_name == "create_ticket" and not args.get("subject"):
        args["subject"] = " ".join(user_message.split())[:120]
    return args

def validate_args(spec: ToolSpec, args) -> str | None:
    """None = аргументи валідні, інакше текст помилки для логу."""
    if not isinstance(args, dict):
        return "arguments must be a JSON object"
    for name in spec.schema.get("required", []):
        if args.get(name) in (None, ""):
            return f"missing required argument: {name}"
    for name, prop in spec.schema.get("properties", {}).items():
        expected = _JSON_TYPES.get(prop.get("type"))
        if name in args and expected and not isinstance(args[name], expected):
            return f"argument {name} must be {prop['type']}"
    return None
 
 
def action_key(conversation_id, tool_name: str, args, user_message: str = "") -> str:
    payload = {"conversation_id": str(conversation_id), "tool": tool_name, "args": args}
    # Порожні args → без тексту всі дії однієї розмови злипнуться в одну.
    # Якщо args є — текст НЕ додаємо: повтор моделі іншими словами з тими самими args
    # має дедуплікуватись.
    if not args:
        payload["message"] = " ".join(user_message.split()).lower()
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()



async def run_tool(name: str, args, idem_key: str | None = None, redis=None,
                   approved: bool = False) -> ToolResult:
    spec = TOOLS.get(name)
    if spec is None:
        log_event("tool_unknown", tool=name)
        return ToolResult(ToolStatus.UNKNOWN_TOOL)

    if spec.requires_approval and not approved:
        log_event("tool_needs_approval", tool=name)
        return ToolResult(ToolStatus.NEEDS_APPROVAL)

    problem = validate_args(spec, args)
    if problem:
        log_event("tool_args_invalid", tool=name, error=problem)
        return ToolResult(ToolStatus.INVALID_ARGS, spec.invalid_args_message)
 
    if spec.category is ToolCategory.READ:
        return await _execute(spec, args, redis)
    return await _execute_once(spec, args, idem_key, redis)
 
 
async def _execute(spec: ToolSpec, args: dict, redis=None) -> ToolResult:
    try:
        text = await asyncio.wait_for(spec.handler(args), timeout=spec.timeout_s)
    except asyncio.TimeoutError:
        log_event("tool_timeout", tool=spec.name, timeout_s=spec.timeout_s)
        if redis is not None:
            await incr_failure(redis, "tool_timeout")
        return ToolResult(ToolStatus.TIMEOUT, spec.timeout_message)
    except Exception as e:
        log_event("tool_error", tool=spec.name, error=repr(e))
        return ToolResult(ToolStatus.ERROR, spec.error_message)
    return ToolResult(ToolStatus.OK, text)
 
 
async def _execute_once(spec: ToolSpec, args: dict, idem_key: str | None, redis) -> ToolResult:
    # fail-closed: без сховища ключів не можемо гарантувати «рівно один раз» → не виконуємо
    if redis is None or not idem_key:
        log_event("idem_unavailable", tool=spec.name, reason="no store or key")
        return ToolResult(ToolStatus.UNAVAILABLE, spec.unavailable_message)
 
    key = f"idem:{spec.name}:{idem_key}"
    try:
        # атомарне захоплення: створить ключ лише якщо його ще немає
        claimed = await redis.set(key, PENDING, nx=True, ex=IDEM_PENDING_TTL_S)
        previous = None if claimed else await redis.get(key)
    except Exception as e:
        log_event("idem_error", op="claim", tool=spec.name, error=repr(e))
        return ToolResult(ToolStatus.UNAVAILABLE, spec.unavailable_message)
 
    if not claimed:
        if previous is None or previous == PENDING:
            # хтось інший зараз виконує цю дію (або вона зависла після таймауту)
            log_event("idem_busy", tool=spec.name)
            return ToolResult(ToolStatus.IN_PROGRESS, spec.busy_message)
        log_event("idem_replay", tool=spec.name)
        return ToolResult(ToolStatus.OK, previous)   # повтор → старий результат, без виконання
 
    outcome = await _execute(spec, args, redis)
 
    try:
        if outcome.status is ToolStatus.OK:
            await redis.set(key, outcome.text, ex=IDEM_TTL_S)
        elif outcome.status is ToolStatus.ERROR:
            # handler упав ДО дії → звільняємо ключ, повтор дозволено.
            # (Припущення: виняток = дія не відбулась. Для реального API це треба перевіряти.)
            await redis.delete(key)
        # TIMEOUT: ключ лишається PENDING на IDEM_PENDING_TTL_S — дія могла
        # відбутися, тому повтор заблоковано, поки оператор не перевірить.
    except Exception as e:
        log_event("idem_error", op="finalize", tool=spec.name, error=repr(e))
    return outcome