CREATE OR REPLACE FUNCTION promote_prompt(
    p_name    text,
    p_version text,
    p_actor   text DEFAULT NULL,
    p_action  text DEFAULT 'promote'
)
RETURNS TABLE (status text, from_version text)
LANGUAGE plpgsql
AS $$
#variable_conflict use_column
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('prompt:' || p_name));

    RETURN QUERY
    WITH target AS (
        SELECT 1 FROM prompts
        WHERE name = p_name AND version = p_version
    ),
    previous AS (
        SELECT version FROM prompts
        WHERE name = p_name AND active
    ),
    updated AS (
        UPDATE prompts p
        SET active = (p.version = p_version)
        WHERE p.name = p_name
          AND EXISTS (SELECT 1 FROM target)
          AND p.active IS DISTINCT FROM (p.version = p_version)
        RETURNING p.version, p.active
    ),
    logged AS (
        INSERT INTO prompt_activations (name, from_version, to_version, action, actor, activated_at)
        SELECT p_name, (SELECT version FROM previous LIMIT 1), p_version,
               p_action, p_actor, now()
        WHERE EXISTS (SELECT 1 FROM updated)
          AND NOT EXISTS (SELECT 1 FROM previous WHERE version = p_version)
        RETURNING to_version
    )
    SELECT CASE
             WHEN NOT EXISTS (SELECT 1 FROM target) THEN 'not_found'
             WHEN EXISTS (SELECT 1 FROM logged)     THEN 'activated'
             ELSE 'noop'
           END,
           (SELECT version FROM previous LIMIT 1);
END;
$$;