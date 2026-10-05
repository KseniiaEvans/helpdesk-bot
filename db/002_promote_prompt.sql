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
DECLARE
    v_prev text;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('prompt:' || p_name));

    IF NOT EXISTS (SELECT 1 FROM prompts WHERE name = p_name AND version = p_version) THEN
        RETURN QUERY SELECT 'not_found'::text, NULL::text;
        RETURN;
    END IF;

    SELECT version INTO v_prev FROM prompts WHERE name = p_name AND active;

    IF v_prev = p_version THEN
        RETURN QUERY SELECT 'noop'::text, v_prev;
        RETURN;
    END IF;

    -- порядок важливий: idx_prompts_one_active перевіряється після кожного рядка
    UPDATE prompts SET active = false WHERE name = p_name AND active;
    UPDATE prompts SET active = true  WHERE name = p_name AND version = p_version;

    INSERT INTO prompt_activations (name, from_version, to_version, action, actor, activated_at)
    VALUES (p_name, v_prev, p_version, p_action, p_actor, now());

    RETURN QUERY SELECT 'activated'::text, v_prev;
END;
$$;