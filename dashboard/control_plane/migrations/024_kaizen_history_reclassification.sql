-- ============================================================================
-- SoftwareFactory Control Plane — Migration 024
-- Historical Kaizen Cycle Reclassification, Failure-Reason Backfill,
-- Opportunity `resolution_kind` & `root_cause_key` Backfill, and
-- `total_discarded_cycles` Counter Reconciliation.
-- ============================================================================

-- 1a. Reclassify historical REJECTED cycles where a mandatory critic or pre-critic failed -> GATEWAY_UNAVAILABLE
UPDATE kaizen_cycles
   SET outcome_class = 'GATEWAY_UNAVAILABLE',
       failure_reason = CASE
           WHEN COALESCE(failure_reason, '') = '' THEN 'mandatory_critic_unavailable'
           ELSE failure_reason
       END
 WHERE outcome_class = 'REJECTED'
   AND (
       council_verdict_json LIKE '%"mandatory_critic_failed": true%'
       OR council_verdict_json LIKE '%"mandatory_critic_failed":true%'
       OR council_verdict_json LIKE '%"astra_pre_failed": true%'
       OR council_verdict_json LIKE '%"astra_pre_failed":true%'
   );

-- 1b. Reclassify historical REJECTED cycles caused by missing worktree / git status infra errors -> INFRA_ERROR
UPDATE kaizen_cycles
   SET outcome_class = 'INFRA_ERROR',
       failure_reason = CASE
           WHEN COALESCE(failure_reason, '') = '' THEN 'worktree_infra_error'
           ELSE failure_reason
       END
 WHERE outcome_class = 'REJECTED'
   AND (
       immutable_guard_json LIKE '%"missing_worktree"%'
       OR immutable_guard_json LIKE '%"git_status_error"%'
   );

-- 1c. Reclassify historical REJECTED cycles where external critics voted `revise` (no `reject`) -> NEEDS_REVISION
UPDATE kaizen_cycles
   SET outcome_class = 'NEEDS_REVISION',
       failure_reason = CASE
           WHEN COALESCE(failure_reason, '') = '' THEN 'council_revise_exhausted'
           ELSE failure_reason
       END
 WHERE outcome_class = 'REJECTED'
   AND lower(summary) LIKE '%consensus council rejected%'
   AND json_valid(council_verdict_json)
   AND json_type(council_verdict_json, '$.votes') = 'array'
   AND EXISTS (
       SELECT 1
         FROM json_each(council_verdict_json, '$.votes') jv
        WHERE COALESCE(json_extract(jv.value, '$.external_cli_reviewed'), 0) = 1
          AND COALESCE(json_extract(jv.value, '$.deduped_duplicate_model'), 0) = 0
          AND lower(COALESCE(json_extract(jv.value, '$.vote'), '')) = 'revise'
   )
   AND NOT EXISTS (
       SELECT 1
         FROM json_each(council_verdict_json, '$.votes') jv
        WHERE COALESCE(json_extract(jv.value, '$.external_cli_reviewed'), 0) = 1
          AND COALESCE(json_extract(jv.value, '$.deduped_duplicate_model'), 0) = 0
          AND lower(COALESCE(json_extract(jv.value, '$.vote'), '')) = 'reject'
   );

-- 2a. Backfill structured `failure_reason` on historical DEFERRED / BASELINE_FAILED cycles
UPDATE kaizen_cycles
   SET failure_reason = CASE
       WHEN lower(summary) LIKE '%interrupted by server restart%' THEN 'interrupted_restart'
       WHEN lower(summary) LIKE '%file-ownership collision%'
         OR lower(summary) LIKE '%lane collision%' THEN 'lane_collision_deferred'
       WHEN lower(summary) LIKE '%baseline%' THEN 'baseline_preflight_failed'
       WHEN lower(summary) LIKE '%giới hạn chạy đồng thời%'
         OR lower(summary) LIKE '%concurrency%'
         OR lower(summary) LIKE '%slots%' THEN 'concurrency_limit'
       ELSE 'resource_deferred'
   END
 WHERE outcome_class IN ('DEFERRED', 'BASELINE_FAILED')
   AND COALESCE(failure_reason, '') = '';

-- 2b. Backfill structured `failure_reason` on historical REJECTED / INFRA_ERROR / GATEWAY_UNAVAILABLE / CANCELLED cycles
UPDATE kaizen_cycles
   SET failure_reason = CASE
       WHEN outcome_class = 'CANCELLED' THEN 'operator_cancelled'
       WHEN outcome_class = 'GATEWAY_UNAVAILABLE' THEN 'gateway_unavailable'
       WHEN outcome_class = 'INFRA_ERROR' THEN 'infra_error'
       WHEN outcome_class = 'NEEDS_REVISION' THEN 'council_revise_exhausted'
       WHEN lower(summary) LIKE '%phản biện từ chối trước khi sửa code%'
         OR lower(summary) LIKE '%pre-execution%' THEN 'astra_pre_reject'
       WHEN lower(summary) LIKE '%rejected by dashboard_ui%'
         OR lower(summary) LIKE '%rejected from control plane%' THEN 'operator_rejected'
       WHEN lower(summary) LIKE '%already resolved%' THEN 'empty_diff_already_resolved'
       WHEN lower(summary) LIKE '%empty diff%' THEN 'empty_diff'
       WHEN lower(summary) LIKE '%failing test%' THEN 'candidate_tests_failed'
       WHEN lower(summary) LIKE '%non-target axis%' THEN 'pareto_cross_axis_regression'
       WHEN lower(summary) LIKE '%below minimum ratchet%' THEN 'pareto_insufficient_gain'
       WHEN lower(summary) LIKE '%out-of-scope%' THEN 'out_of_scope_file_edit'
       WHEN lower(summary) LIKE '%immutable verification harness%' THEN 'immutable_harness_violation'
       WHEN lower(summary) LIKE '%consensus council rejected%' THEN 'council_rejected'
       ELSE 'quality_rejected'
   END
 WHERE outcome_class IN ('REJECTED', 'NEEDS_REVISION', 'INFRA_ERROR', 'GATEWAY_UNAVAILABLE', 'CANCELLED')
   AND COALESCE(failure_reason, '') = '';

-- 3. Backfill `resolution_kind` on historical opportunities (`auto_merged` vs `direct_fixed` vs `rejected` vs `superseded`)
UPDATE kaizen_opportunities
   SET resolution_kind = CASE
       WHEN status = 'merged' AND EXISTS (
           SELECT 1 FROM kaizen_cycles c
            WHERE c.opportunity_id = kaizen_opportunities.id AND c.status = 'merged'
       ) THEN 'auto_merged'
       WHEN status = 'merged' THEN 'direct_fixed'
       WHEN status = 'superseded' AND EXISTS (
           SELECT 1 FROM kaizen_cycles c
            WHERE c.id = kaizen_opportunities.last_cycle_id
              AND c.failure_reason = 'empty_diff_already_resolved'
       ) THEN 'direct_fixed'
       WHEN status = 'superseded' AND EXISTS (
           SELECT 1 FROM kaizen_cycles c
            WHERE c.id = kaizen_opportunities.last_cycle_id
              AND c.outcome_class = 'REJECTED'
       ) THEN 'rejected'
       WHEN status = 'superseded' THEN 'superseded'
       ELSE resolution_kind
   END
 WHERE COALESCE(resolution_kind, '') = ''
   AND status IN ('merged', 'superseded');

-- 4. Backfill normalized `root_cause_key` on all historical opportunities lacking one
UPDATE kaizen_opportunities
   SET root_cause_key = (
       CASE
           WHEN category = 'baseline_health_fix' THEN 'baseline_health'
           WHEN lower(title || ' ' || description) LIKE '%required_fixes%'
             OR lower(title || ' ' || description) LIKE '%pinned_fixes%' THEN 'cluster:required_fixes_handoff'
           WHEN lower(title || ' ' || description) LIKE '%hạ tầng%'
             OR lower(title || ' ' || description) LIKE '%infra_error%'
             OR lower(title || ' ' || description) LIKE '%gateway_unavailable%' THEN 'cluster:infra_vs_code_classification'
           WHEN lower(title || ' ' || description) LIKE '%module kiểm thử%'
             OR lower(title || ' ' || description) LIKE '%test discovery%'
             OR lower(title || ' ' || description) LIKE '%test_*.py%' THEN 'cluster:new_test_module_discovery'
           WHEN lower(title || ' ' || description) LIKE '%context%'
             AND (lower(title || ' ' || description) LIKE '%diff%' OR lower(title || ' ' || description) LIKE '%review%') THEN 'cluster:review_context_budget'
           WHEN lower(title || ' ' || description) LIKE '%test_33%'
             OR lower(title || ' ' || description) LIKE '%9router%' THEN 'cluster:baseline_model_config'
           WHEN lower(title || ' ' || description) LIKE '%trùng model%'
             OR lower(title || ' ' || description) LIKE '%duplicate model%' THEN 'cluster:critic_model_dedup'
           WHEN lower(title || ' ' || description) LIKE '%checkpoint%'
             OR lower(title || ' ' || description) LIKE '%worktree%' THEN 'cluster:worktree_checkpoint_resume'
           WHEN lower(title || ' ' || description) LIKE '%timeout%' THEN 'cluster:timeout_attribution'
           WHEN category = 'factory_website_flow_hardening' THEN 'cluster:website_flow_failover'
           WHEN category = 'factory_director_self_audit' THEN 'cluster:self_audit_telemetry'
           ELSE COALESCE(NULLIF(category, ''), 'kaizen')
       END
       || '::'
       || COALESCE(
           NULLIF(
               CASE
                   WHEN json_valid(target_paths_json) AND json_type(target_paths_json) = 'array'
                   THEN lower(COALESCE(json_extract(target_paths_json, '$[0]'), ''))
                   ELSE ''
               END,
               ''
           ),
           substr(COALESCE(NULLIF(fingerprint, ''), id), 1, 16)
       )
   )
 WHERE COALESCE(root_cause_key, '') = '';

-- 5. Reconcile global `total_discarded_cycles` with true REJECTED cycle count (excluding infra/gateway/needs_revision/direct_fixed)
UPDATE kaizen_director_state
   SET total_discarded_cycles = (
       SELECT COUNT(*)
         FROM kaizen_cycles
        WHERE outcome_class = 'REJECTED'
          AND COALESCE(failure_reason, '') != 'empty_diff_already_resolved'
   )
 WHERE id = 'global'
   AND EXISTS (SELECT 1 FROM kaizen_cycles);
