-- create_approval — єдина точка створення заявки HITL (тема 8).
--
-- Під advisory lock на action_key (як promote_prompt на назву промпта):
--   1) прострочені pending ЦЬОГО наміру → expired;
--   2) якщо той самий намір уже чекає / виконується / виконаний / впав за p_dedup_window_s —
--      повертаємо ту заявку з її станом, нову не створюємо;
--   3) інакше вставляємо нову.
--
-- status: created | pending | executing | approved | failed | rejected
-- failed НЕ створює нову заявку: після таймауту дія могла відбутися,
-- тож повтор вирішує людина, а не автоматика.
-- rejected повертаємо (з причиною в result): оператор уже сказав «ні»,
-- повтор того самого прохання не має знову падати йому в чергу.
-- expired у дедуплікацію не входить: оператор нічого не робив, дія точно не сталась.
--
-- Частковий унікальний індекс uq_approvals_pending_action лишається страховкою
-- для вставок повз цю функцію.

-- expire_stale_approvals — pending старші за p_ttl_s → expired.
-- p_action_key = NULL → по всій черзі (GET /approvals);
-- p_action_key задано → лише цей намір (create_approval: не чіпаємо чужі рядки).
-- Повертає протерміновані заявки, щоб сервіс записав їх у лог і метрики.

CREATE OR REPLACE FUNCTION expire_stale_approvals(
    p_ttl_s       integer,
    p_action_key  text DEFAULT NULL
)
RETURNS TABLE (approval_id text, action text, request_id uuid)
LANGUAGE plpgsql
AS $$
#variable_conflict use_column
BEGIN
    RETURN QUERY
    UPDATE approvals a
    SET state = 'expired', decided_at = now(), decided_by = 'system:ttl'
    WHERE a.state = 'pending'
      AND a.created_at <= now() - make_interval(secs => p_ttl_s)
      AND (p_action_key IS NULL OR a.action_key = p_action_key)
    RETURNING a.id, a.action, a.request_id;
END;
$$;


CREATE OR REPLACE FUNCTION create_approval(
    p_id              text,
    p_action          text,
    p_args            jsonb,
    p_action_key      text,
    p_request_id      uuid,
    p_ttl_s           integer,
    p_dedup_window_s  integer DEFAULT 86400
)
RETURNS TABLE (approval_id text, status text, result text)
LANGUAGE plpgsql
AS $$
#variable_conflict use_column
DECLARE
    v_row approvals%ROWTYPE;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('approval:' || p_action_key));

    PERFORM expire_stale_approvals(p_ttl_s, p_action_key);

    SELECT * INTO v_row
    FROM approvals
    WHERE action_key = p_action_key
      AND (state IN ('pending', 'executing')
           OR (state IN ('approved', 'failed', 'rejected')
               AND decided_at > now() - make_interval(secs => p_dedup_window_s)))
    ORDER BY created_at DESC
    LIMIT 1;

    IF FOUND THEN
        RETURN QUERY SELECT v_row.id, v_row.state,
                            coalesce(v_row.result, v_row.reject_reason);
        RETURN;
    END IF;

    INSERT INTO approvals (id, action, args, action_key, request_id)
    VALUES (p_id, p_action, p_args, p_action_key, p_request_id);

    RETURN QUERY SELECT p_id, 'created'::text, NULL::text;
END;
$$;