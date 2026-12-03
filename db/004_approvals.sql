-- HITL-черга підтверджень (тема 8).
-- Стани:
--   pending   — чекає рішення оператора;
--   executing — оператор натиснув approve, інструмент виконується (проміжний стан
--               атомарного захоплення: другий approve сюди вже не потрапить);
--   approved  — інструмент виконано, result = номер тікета;
--   failed    — інструмент не повернув OK (помилка / таймаут), result = текст для оператора;
--   expired   — ніхто не підтвердив за APPROVAL_TTL_S (опційно).
-- Оригінальне повідомлення користувача тут НЕ зберігаємо: лише вже замасковані
-- args і request_id, за яким подію знайти в логах.

CREATE TABLE IF NOT EXISTS approvals (
    id          TEXT PRIMARY KEY,
    action      TEXT NOT NULL,
    args        JSONB NOT NULL DEFAULT '{}'::jsonb,
    action_key  TEXT NOT NULL,
    request_id  UUID,
    conversation_id UUID,
    state       TEXT NOT NULL DEFAULT 'pending'
                CHECK (state IN ('pending', 'executing', 'approved', 'failed', 'expired', 'rejected')),
    result      TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_at  TIMESTAMPTZ,
    decided_by  TEXT,
    reject_reason TEXT
);

-- Один спільний HITL-гейт: на той самий намір (action_key з теми 6) може бути
-- лише ОДНА відкрита заявка. Повтор того самого запиту не плодить дублікати.
CREATE UNIQUE INDEX IF NOT EXISTS uq_approvals_pending_action
    ON approvals (action_key) WHERE state = 'pending';

CREATE INDEX IF NOT EXISTS idx_approvals_state_created
    ON approvals (state, created_at);

CREATE INDEX IF NOT EXISTS idx_approvals_conversation
    ON approvals (conversation_id)
    WHERE conversation_id IS NOT NULL;