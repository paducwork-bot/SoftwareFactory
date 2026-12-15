-- One outcome per selected repository and completed Mission. No duplicated source or customer data.
CREATE VIEW IF NOT EXISTS mission_backend_outcomes AS
SELECT m.id AS mission_id, m.completed_at, m.total_tokens, m.iteration_count,
       json_extract(m.summary_json, '$.backend_reuse.archetype') AS archetype,
       json_extract(m.summary_json, '$.backend_reuse.terms') AS terms,
       json_extract(s.value,'$.repo') AS repo, json_extract(s.value,'$.sha') AS sha,
       json_extract(s.value,'$.license') AS license, json_extract(s.value,'$.decision') AS kind,
       json_extract(s.value,'$.service.runtime') AS runtime, json_extract(s.value,'$.score') AS score,
       json_extract(s.value,'$.benchmarks[0].elapsed_ms') AS trial_ms,
       json_extract(s.value,'$.benchmarks[0].routes') AS routes,
       json_extract(s.value,'$.benchmarks[0].field_map') AS field_map,
       CASE WHEN json_extract(s.value,'$.fallback') = 1 THEN 'fallback'
            WHEN json_extract(s.value,'$.integrated') = 1 THEN 'integrated' ELSE 'pending' END AS outcome
FROM missions m, json_each(CASE WHEN json_valid(m.summary_json) THEN m.summary_json ELSE '{}' END,
                           '$.backend_reuse.selected') s
WHERE m.status = 'completed';

CREATE TABLE IF NOT EXISTS mission_backend_upstream (
    repo TEXT PRIMARY KEY COLLATE NOCASE,
    head_sha TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    status TEXT NOT NULL
);
