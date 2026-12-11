# Daily budget policy: picks the budget mode (normal / economy / hard_stop) from today's spend.
import logging
from dataclasses import dataclass

from psycopg_pool import AsyncConnectionPool

from app.llm.routing import BudgetMode
from app.observability.logger import log_event


@dataclass(frozen=True)
class BudgetDecision:
    mode: BudgetMode
    spent_usd: float
    budget_usd: float
    ratio: float
    reason: str


class BudgetPolicy:
    """Денна budget-політика.

    Очікує з'єднання з autocommit=True: INSERT в budget_alerts
    має зберігатися одразу, без явного commit.
    """

    def __init__(self, pool: AsyncConnectionPool, budget_usd: float,
                 soft: float, hard: float):
        if not 0 < soft <= hard:
            raise ValueError(f"expected 0 < soft <= hard, got soft={soft}, hard={hard}")
        self.pool = pool
        self.budget = budget_usd
        self.soft, self.hard = soft, hard

    async def _spent_today(self) -> float:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) AS spent_usd FROM requests "
                "WHERE created_at >= CURRENT_DATE"
            )
            row = await cur.fetchone()
        return float(row["spent_usd"])

    async def decide(self) -> BudgetDecision:
        # budget <= 0 трактуємо як "ліміт вимкнено"
        if self.budget <= 0:
            return BudgetDecision(BudgetMode.NORMAL, 0.0, self.budget, 0.0, "budget disabled")

        spent = await self._spent_today()
        ratio = spent / self.budget

        if ratio >= self.hard:
            await self._alert_once(self.hard, spent, ratio)
            return BudgetDecision(BudgetMode.HARD_STOP, spent, self.budget, ratio,
                                  f"daily budget exhausted ({ratio:.0%})")
        if ratio >= self.soft:
            await self._alert_once(self.soft, spent, ratio)
            return BudgetDecision(BudgetMode.ECONOMY, spent, self.budget, ratio,
                                  f"spent {ratio:.0%} of daily budget")
        return BudgetDecision(BudgetMode.NORMAL, spent, self.budget, ratio, "within budget")

    async def _alert_once(self, threshold: float, spent: float, ratio: float) -> None:
        # ON CONFLICT DO NOTHING = дедуплікація: один алерт на день на кожен поріг
        async with self.pool.connection() as conn:   # коміт автоматично при виході
            cur = await conn.execute(
                "INSERT INTO budget_alerts (day, threshold, spent_usd, budget_usd) "
                "VALUES (CURRENT_DATE, %s, %s, %s) "
                "ON CONFLICT (day, threshold) DO NOTHING RETURNING id",
                (threshold, spent, self.budget),
            )
            inserted = await cur.fetchone()

        if inserted:
            # log_event, not log.warning(extra=...): the "%(message)s" format drops extra fields
            log_event("budget_alert", level=logging.WARNING,
                      threshold=threshold, spent_usd=spent,
                      budget_usd=self.budget, ratio=round(ratio, 4))