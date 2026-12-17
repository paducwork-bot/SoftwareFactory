"""Closed-loop regression tests on a private WD_BLACK fixture."""
import json
import os
import unittest
from unittest.mock import patch

from test_autonomy_plan_regressions import _AutonomyBase, SF_ROOT, FactoryMetaDirector, utc_now_iso
from control_plane import scheduling_policy as schedule, finding_bridge as bridge
from control_plane import resource_feedback as feedback, factory_self_optimizer as optimizer
from control_plane.autonomous_director import _norm_rel_paths, _paths_conflict


def candidate(tier, paths, batch=0):
    return dict(id=paths, priority_tier=tier, target_paths_json=json.dumps(paths.split()),
                next_batch=batch, collision_guard=None)


def pick(rows, running=(), exported=(), dirty=(), **kwargs):
    blocked = {}
    plan, reason = schedule.choose(rows, 4, running, exported, dirty, _norm_rel_paths,
                                   _paths_conflict, blocked, **kwargs)
    return [r["id"] for r in plan], blocked


class TestScheduler(unittest.TestCase):
    def test_reservations_do_not_chain(self):
        rows = [candidate(1, "a b"),candidate(2,"b c"),candidate(3,"c d")]
        self.assertEqual(pick(rows, ["a"]), (["c d"], {"a b":"target_paths_overlap_running","b c":"target_paths_reserved"}))
        self.assertEqual(pick(rows[1:])[0], ["b c"])

    def test_dirty_exported_no_reservation(self):
        for kind in ("dirty","exported"):
            self.assertEqual(pick([candidate(0,"a b"),candidate(3,"c b")], ["a"], **{kind:["a"]})[0], ["c b"])

    def test_disjoint_workers_and_batch(self):
        self.assertEqual(pick([candidate(2,"b"),candidate(3,"c"),candidate(1,"d",1)], ["a"])[0], ["b","c"])
        self.assertEqual(pick([candidate(1,"d",1)], ["a"],current_running=True)[0], [])
        self.assertEqual(pick([candidate(1,""),candidate(3,"b")], ["a"])[0], ["b"])

    def test_directory_conflict(self):
        self.assertEqual(pick([candidate(1,"src/a tests"),candidate(3,"tests/one")], ["src"])[0], [])


class TestFeedback(_AutonomyBase):
    def setUp(self):
        super().setUp()
        self.d = FactoryMetaDirector(self.db,self.guard,self.governor,self.wt,None,sf_root=SF_ROOT)
        self.d._ensure_director_row()

    def advisory(self, slug, root, pid, severity="high"):
        (root/"package-lock.json").write_text(json.dumps({"packages":{"node_modules/next":{"version":"16.5.1"}}}))
        return self.gov.upsert_finding(project_id=pid,feature_id=None,category=bridge.ADVISORY,
            severity=severity,trigger_source="schedule",fingerprint="dep",
            evidence={"resource_id":"nextjs","unique_advisory_count":1,
                      "advisories":[{"ghsa_id":"a","vulnerable_version_range":">= 16.0.0, <= 16.5.1",
                                     "first_patched_version":"16.5.2"}]})["finding"]["id"]

    def test_cross_project_dedup_recheck_and_reopen(self):
        ids = []
        for slug in ("p1","p2","p3"):
            p, root = self._seed_project(slug)
            for _ in range(11):
                fid = self.advisory(slug,root,p["project_id"])
            ids.append(fid)
        for _ in range(2):
            self.assertEqual(set(bridge.sync(self.db)),set(ids))
        with self.db.connection() as c:
            self.assertEqual(tuple(c.execute("SELECT count(*),count(distinct cause_group_key) FROM director_remediations").fetchone()),(3,1))
            self.assertEqual(c.execute("SELECT count(*) FROM kaizen_opportunities").fetchone()[0],0)
        self.gov.resolve_finding(ids[-1])
        self.assertEqual(set(bridge.sync(self.db)),set(ids[:2]))
        new = self.advisory(slug,root,p["project_id"])
        bridge.sync(self.db)
        with self.db.connection() as c:
            self.assertEqual(c.execute("SELECT recurrence_count FROM director_remediations WHERE finding_id=?",(new,)).fetchone()[0],1)
        (root/"package-lock.json").write_text('{"packages":{"node_modules/next":{"version":"16.5.2"}}}')
        self.assertNotIn(new,bridge.sync(self.db))

    def test_security_closure_requires_every_lock_and_unchanged_evidence(self):
        p, root = self._seed_project("product")
        pid = p["project_id"]
        fid = self.advisory("product", root, pid)
        pnpm = root / "pnpm-lock.yaml"
        pnpm.write_text("packages:\n  next@16.5.1:\n")
        self.assertEqual(len(bridge.sync(self.db)[fid]), 2)
        wi = self.db.create_work_item(project_id=pid, feature_id="resource.patch",
                                      execution_profile="fix", title="patch", finding_id=fid)
        self.gov.link_finding_to_work_item(fid, wi["id"])
        (root / "package-lock.json").write_text('{"packages":{"node_modules/next":{"version":"16.5.2"}}}')
        self.assertFalse(bridge.post_merge_evidence(self.db, wi)[1])
        pnpm.unlink()
        self.assertFalse(bridge.post_merge_evidence(self.db, wi)[1])
        pnpm.write_text("packages:\n  next@16.5.2:\nsnapshots:\n  next@16.5.2(react@19):\n")
        proof = bridge.post_merge_evidence(self.db, wi)
        self.assertTrue(proof[1])
        with self.db.transaction() as c:
            c.execute("UPDATE findings SET evidence_json='{}' WHERE id=?", (fid,))
        bridge.sync(self.db)
        self.assertFalse(bridge.post_merge_evidence(self.db, wi)[1])
        with self.db.transaction() as c:
            bridge.finish_repair(c, wi, proof, utc_now_iso())
            self.assertEqual(c.execute("SELECT status FROM findings WHERE id=?", (fid,)).fetchone()[0], "open")

    def test_security_closure_after_patch(self):
        p, root = self._seed_project("product")
        pid = p["project_id"]
        fid = self.advisory("product", root, pid)
        bridge.sync(self.db)
        wi = self.db.create_work_item(project_id=pid, feature_id="resource.patch",
                                      execution_profile="fix", title="patch", finding_id=fid)
        self.gov.link_finding_to_work_item(fid, wi["id"])
        (root / "package-lock.json").write_text('{"packages":{"node_modules/next":{"version":"16.5.2"}}}')
        proof = bridge.post_merge_evidence(self.db, wi)
        with self.db.transaction() as c:
            bridge.finish_repair(c, wi, proof, utc_now_iso())
            self.assertEqual(c.execute("SELECT status FROM findings WHERE id=?", (fid,)).fetchone()[0], "resolved")

    def test_critical_priority_and_factory_reliability(self):
        p, root = self._seed_project("factory")
        fid = self.advisory("factory", root, p["project_id"])
        bridge.sync(self.db)
        with self.db.transaction() as c:
            for severity, expected in (("high", 1), ("critical", 0)):
                c.execute("UPDATE findings SET severity=? WHERE id=?", (severity, fid))
                row = c.execute(f"SELECT o.*, {schedule.FIELDS} FROM kaizen_opportunities o").fetchone()
                self.assertEqual(row["priority_tier"], expected)
                self.assertTrue(optimizer.is_factory_self_opt_opportunity(dict(row)))
                self.assertFalse(optimizer.is_factory_self_opt_opportunity(dict(row, project_slug="other")))

    def test_actual_claim_order_and_shadow(self):
        p, root = self._seed_project("factory")
        self.advisory("factory",root,p["project_id"])
        bridge.sync(self.db)
        self.d._upsert_opportunities("factory", [
            dict(category=cat, axis="energy", playbook_key="t", target_paths=[k],title=k,roi_score=roi,fingerprint=k)
            for k,cat,roi in [("meta","factory_kaizen_meta_upgrade",99), ("trial","perf",999)]])
        with patch.object(self.d,"_live_dirty_locked_paths",return_value=set()):
            with patch.dict(os.environ,{"SF_BUG_FIRST":"shadow"}), self.db.transaction() as conn:
                old,_=self.d._plan_opportunities(conn,"factory",3,set())
                self.assertEqual(len(old),1)
                self.assertEqual(len(self.d._last_shadow["proposed"]),3)
            with patch.dict(os.environ,{"SF_BUG_FIRST":"canary"}):
                batch=[self.d._claim_next_opportunity("factory",cycle_id=str(i))[0] for i in range(3)]
                self.assertEqual([x["category"] for x in batch],["verified_bug","factory_kaizen_meta_upgrade","perf"])

    def test_no_unverified_priority(self):
        self.d._upsert_opportunities("factory",[dict(fingerprint="fake",category="verified_bug",
            axis="energy",title="claim",playbook_key="t",target_paths=["foo"])])
        with self.db.transaction() as c:
            self.assertFalse(self.d._plan_opportunities(c,"factory",2,set())[0])

    def test_latest_terminal_cycle_and_bounded_reflection(self):
        ids = self.d._upsert_opportunities("factory",[dict(fingerprint="test", category="perf",
            axis="energy",title="test",playbook_key="t",target_paths=["x"])])
        oid,now=ids[0]["id"],utc_now_iso()
        with self.db.transaction() as c:
            for i,status in enumerate(("failed","failed","merged","running")):
                c.execute("""INSERT INTO kaizen_cycles(id,project_slug,opportunity_id,axis,playbook_key,status,
                    failure_reason,created_at,started_at,finished_at) VALUES(?,'factory',?,'energy','t',?,?,?,?,?)""",
                    (str(i),oid,status,"concurrency_limit" if status=="failed" else "",now,now,now))
            for status in ("open","running"):
                c.execute("UPDATE kaizen_opportunities SET status=?,last_cycle_id='3' WHERE id=?",(status,oid))
                self.assertEqual(self.d._queue_counts(c,"factory")["failed_count"],0)
        self.assertTrue(optimizer.reflect(self.db,SF_ROOT))
        self.assertIsNone(optimizer.reflect(self.db,SF_ROOT))
        with self.db.connection() as c:
            self.assertIsNone(optimizer.report(c)["comparisons"][0]["after"])

    def test_resource_decisions(self):
        def event(task, name, rid):
            feedback.observe(self.db,task,"demo","director",[rid],events=[dict(name=name,resource_id=rid,state="done")])
        event("a","read_file","bp")
        event("b","command_execution","tool")
        event("c","run_command","runner")
        event("c","read_file","runner")
        with self.db.transaction() as c:
            c.execute("UPDATE resource_tasks SET finished_at=?",(utc_now_iso(),))
            stats={r["resource"]:r for r in feedback.effectiveness(c)}
            self.assertEqual(stats["bp"]["decision"],"pattern_reference")
            self.assertEqual(stats["bp"]["executed"],0)
            self.assertEqual(stats["tool"]["decision"],"telemetry_gap")
            self.assertEqual(stats["runner"]["executed"],1)
        for decision in ("applied", "benefit"):
            with self.assertRaises(ValueError):
                feedback.evaluate(self.db, "a", "a", "bp", decision, "read")
        feedback.evaluate(self.db, "c", "c", "runner", "applied", "ran command")
        with self.assertRaises(ValueError):
            feedback.evaluate(self.db, "c", "c", "runner", "benefit", "missing result")
        for t in ("d","e"):
            feedback.observe(self.db,t,"demo","director",["other"])
            feedback.evaluate(self.db,t,t,"other","rejected","unsupported")
        self.assertEqual(feedback.pruning(self.db,"demo","director"),{})
        with patch.dict(os.environ,{"SF_RESOURCE_PRUNING":"active"}):
            self.assertEqual(feedback.pruning(self.db,"demo","director"),{"other":2})
            event("f","run_command","other")
            self.assertFalse(feedback.pruning(self.db,"demo","director"))


if __name__=="__main__":
    unittest.main()
