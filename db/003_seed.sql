INSERT INTO prompts (name, version, body, active)
VALUES (
    'support-system',
    format('v1.0-%s', to_char(current_timestamp, 'YYYYMMDD-HH24MISS')),
    'You are an assistant.',
    false
);

INSERT INTO prompts (name, version, body, active)
VALUES (
    'support-system',
    format('v2.0-%s', to_char(current_timestamp, 'YYYYMMDD-HH24MISS')),
    'You are a support assistant. Be concise and helpful.',
    false
);