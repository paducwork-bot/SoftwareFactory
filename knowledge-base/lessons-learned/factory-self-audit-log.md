# Factory Director — 24/7 Multi-Agent Self-Audit Ledger

> Auto-generated READ-ONLY self-audits mined from multi-session chats, human feedback, operational errors, and website-rebuild missions.

## 2026-12-12T11:35:07.167547Z · Models: `codex_local/gpt-6.3-astra, agy_local/gemini-4-neon-high`
- **Signals**: sessions=24, feedback=0, failed_runs=8, web_failovers=45, kaizen_discarded=21
- **Summary**: Đồng thuận giữ cả 4 đề xuất đã xác minh nguyên nhân gốc trong mã nguồn Factory: (P0) xác thực lease nguyên tử trong giao dịch chốt mission, (P0) chặn false-pass ở Kaizen benchmark/Pareto, (P1) bền vững hóa cooldown model qua restart và thống nhất ngân sách failover, và (P1) thay cắt chuỗi 9.500 ký tự bằng digest có ngân sách theo nguồn. Không chỉnh sửa tệp.
  - [ENERGY · factory_reliability_fix] **[Self-Audit P0] Xác thực SQLite lease nguyên tử ngay trong giao dịch chốt mission** → `dashboard/control_plane/mission_engine.py, dashboard/control_plane/db.py`
  - [ENERGY · factory_error_and_qa_hardening] **[Self-Audit P0] Chặn false-pass Kaizen khi test thoát khác 0 hoặc thiếu bằng chứng** → `dashboard/control_plane/kaizen_benchmark.py, dashboard/control_plane/kaizen_pareto.py`
  - [TIME · factory_website_flow_hardening] **[Self-Audit P1] Lưu cooldown model vào SQLite và thống nhất ngân sách failover** → `dashboard/control_plane/mission_engine.py, dashboard/control_plane/db.py`
  - [ENERGY · factory_director_self_audit] **[Self-Audit P1] Phân bổ ngân sách JSON theo nguồn và tách sạch nhãn telemetry self-audit** → `dashboard/control_plane/factory_self_optimizer.py`

## 2026-12-14T14:08:49.356598Z · Models: `codex_local/gpt-6.3-astra, agy_local/gemini-4-neon-high`
- **Signals**: sessions=27, feedback=1, failed_runs=8, web_failovers=121, kaizen_discarded=15
- **Summary**: Đã xác minh mã nguồn cả 5 đề xuất của Critic và thu gọn phạm vi thành 5 tác vụ độc lập, không chồng chéo tệp: gỡ autonomous_director.py khỏi tác vụ 1 (failure_reason đã có sẵn), gỡ db.py khỏi tác vụ 3 (list_execution_leases đã tồn tại) và gỡ mission_playbooks.py khỏi tác vụ 4. Ưu tiên P0 cho Meta-Kaizen (tách nguyên nhân theo token, dừng phản biện đứng im) và bảo vệ worktree fail-closed; P1 cho lọc biểu quyết website lặp và chống đếm trùng finding.
  - [ENERGY · factory_kaizen_meta_upgrade] **[Self-Audit P0] Phân loại nguyên nhân Kaizen độc lập và xếp hạng Meta-Kaizen theo token thực tế** → `dashboard/control_plane/factory_self_optimizer.py`
  - [ENERGY · factory_kaizen_meta_upgrade] **[Self-Audit P0] Dừng vòng phản biện council không tiến triển và gửi lại tiêu chí bị cắt** → `dashboard/control_plane/autonomous_director.py`
  - [TIME · factory_reliability_fix] **[Self-Audit P0] Chặn retention quét worktree fail-open và đối chiếu execution lease hoạt động** → `dashboard/control_plane/retention.py`
  - [TIME · factory_website_flow_hardening] **[Self-Audit P1] Bỏ qua biểu quyết iteration_accept khi G3/G6 lỗi và bằng chứng không đổi** → `dashboard/control_plane/mission_engine.py, dashboard/control_plane/mission_pacing.py`
  - [ENERGY · factory_error_and_qa_hardening] **[Self-Audit P1] Chống đếm trùng occurrence_count khi quét lại cùng review và bảo vệ lỗi đọc tệp** → `dashboard/control_plane/proactive_observer.py, dashboard/control_plane/governance_store.py`

