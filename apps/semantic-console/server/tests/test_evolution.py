from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
import shutil
import unittest
from unittest.mock import patch

from server.access_control import AccessControlStore
from server.app import SemanticConsoleApplication
from server.project import ProjectStore
from server.runtime_rpc import RuntimeRpcGateway
from server.service import SemanticConsoleService


class Validator:
    def health(self):
        return {"available": True}

    def validate(self, directory):
        return {"valid": True}

    def build(self, directory):
        return {}


class EvolutionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.temp = directory
        root = Path(directory.name)
        project_dir = root / "project"
        project_dir.mkdir()
        (project_dir / "wren_project.yml").write_text("schema_version: 5\nname: hr-evolution\ndata_source: postgres\n", encoding="utf-8")
        rules = project_dir / "knowledge" / "rules"
        rules.mkdir(parents=True)
        (rules / "headcount.md").write_text("# 当前人数\n按员工记录计数。\n", encoding="utf-8")
        self.project = ProjectStore(project_dir, state_dir=root / "state", validator=Validator())
        self.project.semantic_index_lifecycle = None
        self.project.publish(label="baseline")
        self.now = datetime(2026, 12, 7, 2, 0, tzinfo=UTC)
        self.bootstrap = "example-bootstrap-credential-for-automated-testing"
        self.admin = f"Bearer {self.bootstrap}"
        self.access = AccessControlStore(root / "control.db", bootstrap_token=self.bootstrap, clock=lambda: self.now)
        self.gateway = RuntimeRpcGateway(self.project, access_control=self.access, auth_token=self.bootstrap)
        self.gateway.diagnostics.clock = lambda: self.now
        self.app = SemanticConsoleApplication(SemanticConsoleService(self.project), runtime_rpc=self.gateway)
        worker = self.access.create_service_account("Improvement worker")
        policy = self.access.create_policy("Evaluation workers", {"schemaVersion": 1, "projects": ["hr-evolution"], "tools": ["evolution:worker"]})
        self.access.bind_policy(worker.id, policy["id"])
        self.worker = f"Bearer {self.access.issue_api_key(worker.id)['apiKey']}"
        user = self.access.create_service_account("HR Agent")
        self.user = f"Bearer {self.access.issue_api_key(user.id)['apiKey']}"
        self.feedback = self.report("trace-hr-one", "query-hr-one")
        self.rule_id = self.app.service.rules.list_published()["rules"][0]["id"]

    def report(self, trace_id, query_id, *, original=True, question="当前在职员工有多少人？"):
        auth = self.access.authenticate(self.user)
        self.gateway.diagnostics.record_execution(
            auth=auth, project_id="hr-evolution", trace_id=trace_id, query_id=query_id,
            datasource_id="hr", semantic_version=self.project.published_revision,
            transport="remote-mcp", method="query.run", status="success", stage="complete",
        )
        body = {
            "reference": query_id, "idempotencyKey": "correction-" + query_id,
            "category": "other", "description": "人数算错了，离职员工不应该计入",
            "expectedBehavior": "当前在职人数仅统计当前在职员工", "evidenceSource": "conversation",
        }
        if original:
            body.update(question=question, semanticSql="SELECT COUNT(*) FROM employees")
        status, receipt = self.gateway.submit_feedback(body, self.user)
        self.assertEqual(status, 201, receipt)
        return receipt["feedbackId"]

    def call(self, method, path, body=None, authorization=None):
        return self.app.evolution_api.dispatch(method, "/api/v1/evolution" + path, {}, body, authorization or self.admin)

    def create(self, **changes):
        return self.call("POST", "/jobs", {
            "schemaVersion": 1, "feedbackIds": [self.feedback], "ruleIds": [self.rule_id],
            "requestId": "request-a", **changes,
        })

    def result(self, root="rule_missing", *, change=True):
        return {
            "schemaVersion": 1, "rootCause": root, "summary": "当前人数的已发布规则缺少在职条件。",
            "evidenceIds": [self.feedback], "missingEvidence": [],
            "rule": {"ruleId": self.rule_id, "title": "当前在职人数", "content": "# 当前人数\n仅统计当前在职员工。",
                     "rationale": "仅约束当前在职人数，历史口径沿用时点条件。"} if change else None,
            "suggestedCases": [
                {"group": "original", "question": "当前在职员工有多少人？", "expectedBehavior": "排除离职员工"},
                {"group": "variant", "question": "各部门现有多少在职员工？", "expectedBehavior": "对每个部门使用相同口径"},
                {"group": "protection", "question": "去年底员工有多少人？", "expectedBehavior": "按历史时点统计"},
            ],
        }

    def claim(self):
        status, response = self.call("POST", "/worker/claim", {}, self.worker)
        self.assertEqual(status, 200, response)
        return response["job"]

    def complete(self, job, result):
        return self.call("POST", "/worker/complete/" + job["id"], {
            "leaseToken": job["leaseToken"], "result": result, "error": None,
        }, self.worker)

    def test_conversation_evidence_to_reviewable_proposal(self):
        status, ticket = self.create()
        self.assertEqual(status, 202, ticket)
        self.assertEqual(self.create()[1]["id"], ticket["id"])
        self.assertEqual(self.call("POST", "/worker/claim", {}, self.admin)[0], 403)
        work = self.claim()
        evidence = work["input"]["feedback"][0]
        self.assertEqual(evidence["source"], "conversation")
        self.assertEqual(evidence["question"], "当前在职员工有多少人？")
        self.assertEqual(evidence["queryId"], "query-hr-one")
        self.assertEqual(work["input"]["rules"][0]["content"].strip(), "# 当前人数\n按员工记录计数。")
        self.assertNotIn("credentialId", evidence)
        self.assertEqual(self.call("GET", "/jobs/" + work["id"], authorization=self.worker)[0], 403)
        self.assertEqual(self.complete(work, self.result("rule_not_applied"))[0], 400)
        self.assertEqual(self.complete(work, self.result("rule_not_retrieved"))[0], 400)
        status, diagnosed = self.complete(work, self.result())
        self.assertEqual(status, 200, diagnosed)
        self.assertEqual(diagnosed["status"], "diagnosed")
        self.assertIn("+仅统计当前在职员工。", diagnosed["proposal"]["rule"]["diff"])
        self.assertNotIn("snapshot", diagnosed)
        self.assertNotIn("lease", diagnosed)
        self.assertEqual(self.complete(work, self.result())[1], diagnosed)
        self.assertNotIn("仅统计当前在职员工", self.app.service.rules.list_published()["rules"][0]["content"])

    def test_missing_evidence_and_one_off_feedback_cannot_propose_rule(self):
        feedback = self.report("trace-hr-two", "query-hr-two", original=False)
        status, job = self.create(feedbackIds=[feedback])
        self.assertEqual(status, 202, job)
        self.feedback = feedback
        work = self.claim()
        self.assertEqual(self.complete(work, self.result())[0], 400)
        self.assertEqual(self.complete(work, self.result("one_off_requirement", change=False))[1]["proposal"]["rule"], None)

    def test_expired_worker_lease_can_be_reclaimed(self):
        self.assertEqual(self.create()[0], 202)
        abandoned = self.claim()
        self.assertIsNone(self.claim())
        self.now += timedelta(minutes=5)
        reclaimed = self.claim()
        self.assertEqual(abandoned["id"], reclaimed["id"])
        self.assertNotEqual(abandoned["leaseToken"], reclaimed["leaseToken"])
        self.assertEqual(self.complete(abandoned, self.result())[0], 409)
        self.assertEqual(self.complete(reclaimed, self.result())[0], 200)


    def test_isolated_test_candidate_is_linked_to_paired_evaluations(self):
        self.assertEqual(self.create()[0], 202)
        job = self.claim()
        self.assertEqual(self.complete(job, self.result())[0], 200)
        root = Path(self.temp.name)
        target_dir = root / "test-project"
        shutil.copytree(self.project.project_dir, target_dir)
        config = target_dir / "wren_project.yml"
        text = config.read_text(encoding="utf-8").replace("name: hr-evolution", "name: hr-test-replay")
        config.write_text(text, encoding="utf-8")
        test_project = ProjectStore(target_dir, state_dir=root / "test-state", validator=Validator())
        test_project.semantic_index_lifecycle = None
        test_project.publish(label="clone baseline")
        gateway = RuntimeRpcGateway(test_project, access_control=self.access, auth_token=self.bootstrap)
        app = SemanticConsoleApplication(SemanticConsoleService(test_project), runtime_rpc=gateway)
        scope = self.access.authenticate(self.admin).subject.organization_id, "hr-test-replay"
        store = app.evaluation_api.store
        cases = [
            {"id": "original", "tags": ["evolution-original"], "expectedBehavior": "answer"},
            {"id": "variant", "tags": ["evolution-variant"], "expectedBehavior": "answer"},
            {"id": "history", "tags": ["evolution-protection"], "expectedBehavior": "answer"},
            {"id": "role", "tags": ["evolution-protection"], "expectedBehavior": "deny"},
        ]

        def record_run(run_id, original_score):
            with store.transaction() as connection:
                store.put(connection, scope, "runs", {
                    "id": run_id, "status": "completed", "suite": {"cases": cases},
                    "profile": {"model": "synthetic", "rounds": 1},
                    "environment": {"semanticVersion": test_project.published_revision,
                                    "datasetFingerprint": "fixture", "datasetId": "hr-test"},
                })
                for case in cases:
                    status = original_score if case["id"] == "original" else "passed"
                    store.put(connection, scope, "attempts", {
                        "id": run_id + "-" + case["id"], "runId": run_id, "caseId": case["id"], "round": 1,
                        "status": "completed", "score": {
                            "status": status, "dimensions": {"permission": "passed"} if case["id"] == "role" else {},
                        },
                    })

        record_run("baseline-run", "failed")
        body = {"sourceProjectId": "hr-evolution", "jobId": job["id"], "baselineRunId": "baseline-run"}
        self.assertEqual(self.app.evolution_test_api.dispatch(
            "POST", "/api/v1/evolution/test-replays", body, self.admin)[0], 409)
        with store.transaction() as connection:
            store.put(connection, scope, "settings", {"id": "settings", "enabled": True, "testDataOnly": True})
        put = store.put

        def fail_stage_receipt(connection, scope, kind, record):
            if kind == "evolution_jobs" and record.get("replay"):
                raise RuntimeError("interrupted after applying test candidate")
            return put(connection, scope, kind, record)

        with patch.object(store, "put", side_effect=fail_stage_receipt), self.assertRaises(RuntimeError):
            app.evolution_test_api.dispatch("POST", "/api/v1/evolution/test-replays", body, self.admin)
        applied_test_version = test_project.published_version_id
        status, published = app.evolution_test_api.dispatch("POST", "/api/v1/evolution/test-replays", body, self.admin)
        self.assertEqual(status, 201, published)
        self.assertEqual(test_project.published_version_id, applied_test_version)
        self.assertIn("仅统计当前在职员工", app.service.rules.list_published()["rules"][0]["content"])
        self.assertNotIn("仅统计当前在职员工", self.app.service.rules.list_published()["rules"][0]["content"])
        approve = {"baselineRunId": "baseline-run", "candidateRunId": "fixed-run"}
        self.assertEqual(self.call("POST", "/jobs/" + job["id"] + "/publish", approve)[0], 409)
        record_run("fixed-run", "passed")
        status, result = app.evolution_test_api.dispatch(
            "POST", "/api/v1/evolution/test-replays/" + job["id"] + "/compare",
            {"sourceProjectId": "hr-evolution", "candidateRunId": "fixed-run"}, self.admin,
        )
        self.assertEqual(status, 200, result)
        self.assertEqual(result["comparison"]["status"], "passed")
        self.assertEqual(self.call("GET", "/jobs/" + job["id"])[1]["replay"]["comparison"]["candidateRunId"], "fixed-run")
        target_url = "/api/v1/evolution/test-replays/" + job["id"] + "/restore"
        status, restored = app.evolution_test_api.dispatch("POST", target_url, {"sourceProjectId": "hr-evolution"}, self.admin)
        self.assertEqual(status, 200, restored)
        self.assertIn("testRestoredAt", restored)
        self.assertNotIn("仅统计当前在职员工", app.service.rules.list_published()["rules"][0]["content"])

        self.project.put_file("knowledge/rules/pending.md", "A different draft")
        self.assertEqual(self.call("POST", "/jobs/" + job["id"] + "/publish", approve)[0], 409)
        self.project.drafts.clear()
        production_baseline = self.project.published_version_id
        source_store = self.app.evolution_api.store
        source_put = source_store.put

        def fail_promotion_receipt(connection, scope, kind, record):
            if kind == "evolution_jobs" and record.get("promotion"):
                raise RuntimeError("interrupted after publishing source candidate")
            return source_put(connection, scope, kind, record)

        with patch.object(source_store, "put", side_effect=fail_promotion_receipt), self.assertRaises(RuntimeError):
            self.call("POST", "/jobs/" + job["id"] + "/publish", approve)
        applied_source_version = self.project.published_version_id
        status, promoted = self.call("POST", "/jobs/" + job["id"] + "/publish", approve)
        self.assertEqual(status, 200, promoted)
        self.assertEqual(promoted["promotion"]["versionId"], applied_source_version)
        self.assertEqual(self.project.published_version_id, applied_source_version)
        self.assertEqual(promoted["promotion"]["previousVersionId"], production_baseline)
        self.assertIn("仅统计当前在职员工", self.app.service.rules.list_published()["rules"][0]["content"])
        self.assertEqual(self.call("POST", "/jobs/" + job["id"] + "/publish", approve)[1]["promotion"], promoted["promotion"])
        self.feedback = self.report("trace-after-promotion", "query-after-promotion")
        next_job = self.create(requestId="new-source-baseline")[1]
        status, synced = app.evolution_test_api.dispatch("POST", "/api/v1/evolution/test-replays/" + next_job["id"] + "/sync",
                                                          {"sourceProjectId": "hr-evolution"}, self.admin)
        self.assertEqual(status, 200, synced)
        self.assertIn("仅统计当前在职员工", app.service.rules.list_published()["rules"][0]["content"])

    def test_automatic_grouping_requires_opt_in_and_independent_classified_feedback(self):
        item_ids = [
            self.feedback,
            self.report("trace-dept", "query-dept", question="各部门有多少在职员工？"),
            self.report("trace-repeat", "query-repeat"),
        ]
        self.assertIsNone(self.claim())
        admin = self.access.authenticate(self.admin)
        for feedback_id in item_ids:
            self.gateway.diagnostics.update_feedback(
                feedback_id, auth=admin, project_id="hr-evolution", status="classified", category="knowledge_gap",
            )
        status, settings = self.call("PUT", "/auto-settings", {"enabled": True, "minimumSupport": 2})
        self.assertEqual(status, 200, settings)
        grouped = self.claim()
        self.assertIsNotNone(grouped)
        self.assertEqual(len(grouped["input"]["feedback"]), 2)
        traces = {item["traceId"] for item in grouped["input"]["feedback"]}
        self.assertIn("trace-dept", traces)
        self.assertIsNone(self.claim())

    def test_confirmed_business_definition_reaches_the_worker_separately_from_the_report(self):
        basis = {"definition": "当前在职人数使用 resigned = false，包含各部门变体。", "source": "HR-HEADCOUNT-1"}
        status, job = self.create(ruleBasis=basis)
        self.assertEqual(status, 202, job)
        self.assertEqual(job["ruleBasis"], basis)
        self.assertEqual(self.create(ruleBasis=basis)[1]["id"], job["id"])
        self.assertEqual(self.create(ruleBasis={**basis, "source": "OTHER"})[0], 409)
        leased = self.claim()
        self.assertEqual(leased["input"]["ruleBasis"], basis)
        self.assertEqual(leased["input"]["feedback"][0]["expectedBehavior"], "当前在职人数仅统计当前在职员工")
        denied = self.call("POST", "/jobs", {"schemaVersion": 1, "feedbackIds": [self.feedback], "ruleIds": [],
                                            "requestId": "no-worker-approval", "ruleBasis": basis}, self.worker)
        self.assertEqual(denied[0], 403)
