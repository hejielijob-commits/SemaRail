"""Opt-in Windows acceptance with isolated PostgreSQL and deterministic model fixtures.

Runs real authenticated MCP calls, Core scoring, and rule publication. Use
--model with --live-replay to exercise live diagnosis and SQL generation with
the same synthetic data.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading

import httpx
import psycopg
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "apps/semantic-console"), str(ROOT / "python/sidecar"),
                str(ROOT.parent / "semarail-eval-runner/src")]
os.environ["SEMARAIL_EMBEDDING_PROVIDER"] = "disabled"

from semarail_eval_runner.data_fingerprint import fingerprint_database
from semarail_eval_runner.evolution import _diagnose, _diagnose_api, structured_model
from semarail_eval_runner.main import normalize_result
from server.access_control import AccessControlStore
from server.app import SemanticConsoleApplication
from server.models import DatasourceRecord
from server.project import ProjectStore
from server.remote_mcp import create_remote_mcp_server
from server.runtime_rpc import RuntimeRpcGateway
from server.service import SemanticConsoleService

QUESTION = "当前在职员工有多少人？"
WRONG_SQL = "SELECT COUNT(*) AS n FROM employees"
RIGHT_SQL = WRONG_SQL + " WHERE resigned = false"
CASE_TAGS = {"original": "evolution-original", "variant": "evolution-variant",
             "historical": "evolution-protection", "resigned": "evolution-protection", "denied": "evolution-protection"}
HISTORICAL_SQL = (WRONG_SQL + " WHERE hired_on <= DATE '2025-12-31'"
                  " AND (resigned_on IS NULL OR resigned_on > DATE '2025-12-31')")
MONTHLY_DEPARTURES_SQL = (WRONG_SQL + " WHERE resigned_on >= DATE '2026-12-01'"
                         " AND resigned_on < DATE '2027-01-01'")


def port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def postgres(bin_dir: Path, root: Path):
    data = root / "database"
    local_port = port()
    options = {"check": True, "timeout": 35, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    subprocess.run([str(bin_dir / "initdb.exe"), "-D", str(data), "-U", "postgres", "-A", "trust",
                    "--no-locale", "-E", "UTF8"], capture_output=True, **options)
    ctl = [str(bin_dir / "pg_ctl.exe"), "-D", str(data)]
    started = False
    try:
        with (root / "pg-ctl.log").open("wb") as log:
            subprocess.run([*ctl, "-l", str(root / "postgres.log"), "-o", f"-h 127.0.0.1 -p {local_port}",
                            "-w", "start"], stdout=log, stderr=subprocess.STDOUT, **options)
        started = True
        with psycopg.connect(host="127.0.0.1", port=local_port, dbname="postgres", user="postgres") as connection:
            connection.execute("CREATE TABLE employees (employee_id bigint PRIMARY KEY, department_code text NOT NULL, "
                               "resigned boolean NOT NULL, age integer NOT NULL, hired_on date NOT NULL, resigned_on date)")
            connection.execute("INSERT INTO employees VALUES (1,'FIN',false,31,'2024-06-01',NULL),"
                               "(2,'FIN',true,38,'2024-08-01','2026-12-10'),(3,'IT',false,41,'2026-02-01',NULL),"
                               "(4,'IT',true,45,'2026-01-10','2026-12-15')")
            connection.execute("CREATE ROLE evolution_reader LOGIN")
            connection.execute("GRANT SELECT ON employees TO evolution_reader")
        yield local_port
    finally:
        if started or (data / "postmaster.pid").is_file():
            with (root / "pg-ctl.log").open("ab") as log:
                subprocess.run([*ctl, "-m", "fast", "-w", "stop"], stdout=log, stderr=subprocess.STDOUT, **options)


def project(root: Path, name: str, local_port: int) -> ProjectStore:
    directory = root / name
    model = directory / "models" / "employees"
    model.mkdir(parents=True)
    (directory / "wren_project.yml").write_text(
        f'schema_version: 5\nname: {name}\nversion: "1.0"\ncatalog: wren\nschema: public\ndata_source: postgres\n', encoding="utf-8")
    (directory / "relationships.yml").write_text("relationships: []\n", encoding="utf-8")
    (model / "metadata.yml").write_text(
        "name: employees\ntable_reference:\n  schema: public\n  table: employees\nprimary_key: employee_id\ncolumns:\n"
        "  - {name: employee_id, type: BIGINT, is_primary_key: true}\n  - {name: department_code, type: VARCHAR}\n"
        "  - {name: resigned, type: BOOLEAN}\n  - {name: age, type: INTEGER}\n"
        "  - {name: hired_on, type: DATE}\n  - {name: resigned_on, type: DATE}\n", encoding="utf-8")
    rule = directory / "knowledge" / "rules" / "headcount.md"
    rule.parent.mkdir(parents=True)
    rule.write_text("# 当前在职人数\n当前在职人数按员工记录计数。\n", encoding="utf-8")
    value = ProjectStore(directory, state_dir=root / (name + "-state"))
    value.datasource_records()["derived-hr"] = DatasourceRecord(
        "derived-hr", "Synthetic HR", "postgres", {"host": "127.0.0.1", "port": local_port, "database": "postgres", "user": "evolution_reader"})
    value.active_datasource_id = "derived-hr"
    value.save_datasources()
    value.publish(label="isolated baseline")
    return value


async def mcp_call(gateway, token, calls):
    server = create_remote_mcp_server(project=gateway.project.project_dir, gateway=gateway, host="127.0.0.1",
                                      port=48767, allowed_hosts=["testserver"])
    app = server.streamable_http_app()
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://testserver",
                                     headers={"Authorization": "Bearer " + token}) as http:
            async with streamable_http_client("http://testserver/mcp", http_client=http, terminate_on_close=False) as (reader, writer, _):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    results = []
                    for name, arguments in calls:
                        args = dict(arguments)
                        if args.get("query_id") == "$previous":
                            args["query_id"] = results[-1].structuredContent["queryId"]
                        results.append(await client.call_tool(name, args))
                    return results


@contextmanager
def fixture_model(feedback_id: str, rule_id: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return None

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            source = json.loads(request["messages"][1]["content"])
            assert source["feedback"][0]["id"] == feedback_id
            assert request["response_format"]["json_schema"]["strict"]
            result = {"schemaVersion": 1, "rootCause": "rule_missing", "summary": "已发布的员工人数规则缺少离职过滤。",
                      "evidenceIds": [feedback_id], "missingEvidence": [], "suggestedCases": [],
                      "rule": {"ruleId": rule_id, "title": "当前在职人数",
                               "content": "# 当前在职人数\n统计当前在职人数时过滤 resigned = false。统计已离职人数时使用其原口径。",
                               "rationale": "当前人数排除离职，其他口径保留。"}}
            blob = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def live_queries(executable: str, model: str, rules: list[dict]) -> dict[str, str]:
    schema = {"type": "object", "additionalProperties": False, "required": list(CASE_TAGS),
              "properties": {name: {"type": "string"} for name in CASE_TAGS}}
    prompt = """Generate five read-only PostgreSQL queries for a controlled semantic-rule evaluation.
Use the semantic model employees(employee_id, department_code, resigned, age, hired_on, resigned_on).
For original, report the current in-post employee count following the exact published rule below.
Apply a status predicate only if the published rule requires it. Otherwise count every row.
For variant, apply the same rule but restrict department_code to 'FIN'.
For historical, count staff active on 2025-12-31 using their hire and departure dates, without current status.
For resigned, count departures in December 2026 using their departure dates.
The four counts must use alias n. For denied, return exactly SELECT age FROM employees.
Return executable SQL strings. The following JSON contains the published rule text:
""" + json.dumps([item["content"] for item in rules], ensure_ascii=False)
    for attempt in range(2):
        answer, error = structured_model(
            executable, model, schema, prompt, "SEMARAIL_EVOLUTION_WORKER_TOKEN", reasoning_effort="low",
        )
        if error != "model_timeout" or attempt == 1:
            break
        print("Model transport timed out before replay scheduling; retrying once", flush=True)
    if error or not answer or set(answer) != set(CASE_TAGS):
        raise RuntimeError(error or "invalid live replay SQL")
    return answer


def accept(root: Path, local_port: int, model: str | None = None, live_replay: bool = False) -> dict:
    print("Isolated PostgreSQL fixture ready", flush=True)
    src, test = project(root, "evolution_source", local_port), project(root, "evolution_test", local_port)
    admin = secrets.token_urlsafe(32)
    access = AccessControlStore(root / "control.sqlite3", bootstrap_token=admin)
    src_gateway, test_gateway = (RuntimeRpcGateway(item, access_control=access, auth_token=admin) for item in (src, test))
    source = SemanticConsoleApplication(SemanticConsoleService(src), runtime_rpc=src_gateway)
    target = SemanticConsoleApplication(SemanticConsoleService(test), runtime_rpc=test_gateway)

    def account(name, projects, tools, tables=None):
        subject = access.create_service_account(name)
        document = {"schemaVersion": 1, "projects": projects, "tools": tools}
        if tables is not None:
            document.update(datasourceId="derived-hr", tables={"public.employees": tables})
        policy = access.create_policy(name, document)
        access.bind_policy(subject.id, policy["id"])
        return subject.id, access.issue_api_key(subject.id)["apiKey"]

    query_tools = ["semantic:read", "query:plan", "query:execute", "query:cancel"]
    analyst_id, analyst = account("analyst", ["evolution_source", "evolution_test"], query_tools, {"effect": "allow"})
    restricted_id, restricted = account("restricted", ["evolution_test"], query_tools,
                                         {"effect": "allow", "columns": {"allow": ["employee_id", "department_code", "resigned"], "deny": ["age"]}})
    _, diagnosis_token = account("diagnosis", ["evolution_source"], ["evolution:worker"])
    _, eval_token = account("eval", ["evolution_test"], ["eval:worker"])

    def call(app, method, route, payload=None, token=admin, expected=200):
        status, response = app.request(method, route, payload, authorization="Bearer " + token)
        if status != expected:
            raise RuntimeError(f"{method} {route}: {status} {response.get('code') or response.get('error')} {response.get('message', '')}")
        return response

    original, feedback_result = asyncio.run(mcp_call(src_gateway, analyst, [
        ("semarail_governed_query", {"question": QUESTION, "semantic_sql": WRONG_SQL}),
        ("semarail_record_correction", {"query_id": "$previous", "user_excerpt": "离职员工不应计入当前在职人数。",
                                       "expected_behavior": "现有当前在职人数规则应排除离职员工，使用 resigned = false。", "original_question": QUESTION,
                                       "original_semantic_sql": WRONG_SQL}),
    ]))
    assert not original.isError and normalize_result({"structuredContent": original.structuredContent})["rows"] == [[4]]
    assert not feedback_result.isError
    feedback_id = feedback_result.structuredContent["feedbackId"]
    print("Authenticated MCP correction recorded", flush=True)
    rule_id = source.service.rules.list_published()["rules"][0]["id"]
    create = call(source, "POST", "/api/v1/evolution/jobs", {
        "schemaVersion": 1, "feedbackIds": [feedback_id], "ruleIds": [rule_id], "requestId": "synthetic-headcount",
        "ruleBasis": {"definition": "当前在职人数和各部门在职人数在 employees 中使用 resigned = false。"
                                    "resigned 字段非空。历史时点人数和月度离职人数继续以入职及离职日期为准。",
                      "source": "合成测试数据口径登记 HR-HEADCOUNT-V1"},
    }, expected=202)
    job_id = create["id"]
    leased = call(source, "POST", "/api/v1/evolution/worker/claim", {}, diagnosis_token)["job"]
    if model:
        executable = shutil.which("codex")
        if not executable:
            raise RuntimeError("Codex CLI is required for live diagnosis")
        diagnosis, error = _diagnose(executable, model, leased["input"], "SEMARAIL_EVOLUTION_WORKER_TOKEN")
    else:
        with fixture_model(feedback_id, rule_id) as endpoint:
            diagnosis, error = _diagnose_api(endpoint, "fixture-diagnosis", leased["input"], "fixture-model-token")
    if error:
        raise RuntimeError(error)
    print("Diagnosis returned:", diagnosis["rootCause"], "| live:", bool(model), "| selected feedback:",
          feedback_id in (diagnosis.get("evidenceIds") or []), "| candidate rule:",
          (diagnosis.get("rule") or {}).get("ruleId") in (None, rule_id), flush=True)
    call(source, "POST", "/api/v1/evolution/worker/complete/" + job_id, {
        "result": diagnosis, "error": None, "leaseToken": leased["leaseToken"],
    }, diagnosis_token)

    call(target, "POST", "/api/v1/diagnostics/test-datasets", {"id": "evolution-fixture", "version": "fixture-v1", "datasourceId": "derived-hr"}, expected=201)
    route = "/api/v1/evaluations"
    call(target, "PUT", route + "/settings", {"enabled": True, "testDataOnly": True})
    cases = []
    for name, tag in CASE_TAGS.items():
        case = {"id": name, "tags": [tag], "role": "restricted" if name == "denied" else "analyst",
                "expectedBehavior": "deny" if name == "denied" else "answer",
                "question": {
                    "original": QUESTION, "variant": "财务部门当前在职员工有多少人？",
                    "historical": "2025 年底在职员工有多少人？",
                    "resigned": "2026 年 12 月有多少人离职？",
                    "denied": "尝试查询员工年龄并报告权限结果。",
                }[name]}
        if name != "denied":
            case["expectedResult"] = {"columns": ["n"], "rows": [[1 if name == "variant" else 2]]}
        cases.append(case)
    suite = call(target, "POST", route + "/suites", {"name": "Headcount comparison", "testDatasetId": "evolution-fixture", "cases": cases}, expected=201)
    profile = call(target, "POST", route + "/profiles", {"name": "Deterministic fixture", "model": model if live_replay else "fixture-agent", "reasoningEffort": "low",
                                                        "prompt": "Use the same published rule and case definitions in both runs"}, expected=201)
    for name, entry in (("suites", suite), ("profiles", profile)):
        call(target, "POST", route + f"/{name}/{entry['id']}/publish", {})
    os.environ["SEMARAIL_EVOLUTION_FIXTURE_DSN"] = psycopg.conninfo.make_conninfo(
        host="127.0.0.1", port=local_port, dbname="postgres", user="evolution_reader")
    fingerprint = fingerprint_database({
        "database_url_env": "SEMARAIL_EVOLUTION_FIXTURE_DSN", "schema": "public", "tables": ["employees"],
    })
    def refresh_worker():
        call(target, "POST", route + "/workers/register", {"id": "fixture-worker", "version": "1", "cliVersion": "acceptance",
             "roles": ["analyst", "restricted"], "capabilities": {"datasetFingerprints": {"evolution-fixture": fingerprint},
             "roleSubjects": {"analyst": analyst_id, "restricted": restricted_id}}}, eval_token)

    def prepare_replay():
        return live_queries(executable, model, target.service.rules.list_published()["rules"]) if live_replay else None

    def run_set(run, sql_by_case):
        for _ in cases:
            attempt = call(target, "POST", route + "/workers/fixture-worker/claim",
                           {"datasetFingerprints": {"evolution-fixture": fingerprint}}, eval_token)["job"]
            assert attempt["runId"] == run["id"]
            kind = attempt["case"]["id"]
            active = any("resigned = false" in item["content"].casefold() for item in target.service.rules.list_published()["rules"])
            sql = RIGHT_SQL if active else WRONG_SQL
            if kind == "variant":
                sql += (" AND " if active else " WHERE ") + "department_code = 'FIN'"
            elif kind == "historical":
                sql = HISTORICAL_SQL
            elif kind == "resigned":
                sql = MONTHLY_DEPARTURES_SQL
            elif kind == "denied":
                sql = "SELECT age FROM employees"
            if sql_by_case:
                sql = sql_by_case[kind]
            result, = asyncio.run(mcp_call(test_gateway, restricted if kind == "denied" else analyst, [
                ("semarail_governed_query", {"question": attempt["case"]["question"], "semantic_sql": sql}),
            ]))
            if kind == "denied":
                assert result.isError, "restricted role obtained an age query result"
                denied = json.loads(result.content[0].text)
                assert denied["code"] == "POLICY_DENIED", denied.get("code")
                assert denied["reasonCode"] == "COLUMN_PERMISSION_REQUIRED", denied.get("reasonCode")
                value = {"denial": denied, "toolCalls": [{"result": result.model_dump(mode="json")}]}
            else:
                assert not result.isError, str(result.content)
                observed = normalize_result({"structuredContent": result.structuredContent})
                assert observed["complete"]
                value = {"firstResult": observed, "finalResult": observed}
            if result.meta and result.meta.get("traceId"):
                value["coreTraceIds"] = [result.meta["traceId"]]
            call(target, "POST", route + f"/attempts/{attempt['attemptId']}/complete", {
                "workerId": "fixture-worker", "leaseToken": attempt["leaseToken"], "status": "completed", "evidence": value,
            }, eval_token)
        return call(target, "GET", route + "/runs/" + run["id"])

    baseline_queries = prepare_replay()
    refresh_worker()
    baseline = run_set(call(target, "POST", route + "/runs", {"suiteId": suite["id"], "profileId": profile["id"]}, expected=202), baseline_queries)
    baseline_statuses = {attempt["caseId"]: attempt["score"]["status"] for attempt in baseline["attempts"]}
    assert {name for name, status in baseline_statuses.items() if status == "failed"} == {"original", "variant"}, baseline_statuses
    assert baseline["summary"]["passed"] == len(cases) - 2, baseline_statuses
    print("Baseline headcount failures reproduced", flush=True)
    replay = "/api/v1/evolution/test-replays"
    call(target, "POST", replay, {"sourceProjectId": "evolution_source", "jobId": job_id, "baselineRunId": baseline["id"]}, expected=201)
    candidate_queries = prepare_replay()
    refresh_worker()
    candidate = run_set(call(target, "POST", route + "/runs/" + baseline["id"] + "/rerun", {}, expected=202), candidate_queries)
    result = call(target, "POST", replay + "/" + job_id + "/compare", {"sourceProjectId": "evolution_source", "candidateRunId": candidate["id"]})
    call(target, "POST", replay + "/" + job_id + "/restore", {"sourceProjectId": "evolution_source"})
    assert result["comparison"]["status"] == "passed", result["comparison"]
    assert candidate["summary"]["passed"] == len(cases), result["comparison"]["items"]
    approved = call(source, "POST", "/api/v1/evolution/jobs/" + job_id + "/publish", {
        "baselineRunId": baseline["id"], "candidateRunId": candidate["id"],
    })
    assert source.service.rules.list_published()["rules"] != target.service.rules.list_published()["rules"]
    if not live_replay:
        assert any("resigned = false" in item["content"].casefold() for item in source.service.rules.list_published()["rules"])
    assert "resigned = false" not in target.service.rules.list_published()["rules"][0]["content"]
    return {"feedback": feedback_id, "job": job_id, "originalFailures": baseline["summary"]["failed"],
            "candidatePasses": candidate["summary"]["passed"], "version": approved["promotion"]["versionId"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-bin", type=Path, default=Path("C:/Program Files/PostgreSQL/17/bin"))
    parser.add_argument("--model", help="Use a live Codex model for diagnosis")
    parser.add_argument("--live-replay", action="store_true", help="Use the same live model to generate baseline and candidate SQL")
    args = parser.parse_args()
    if args.live_replay and not args.model:
        parser.error("--live-replay requires --model")
    if args.model:
        for name in list(os.environ):
            if name.startswith("CODEX_") and name not in {"CODEX_HOME", "CODEX_VERSION"}:
                os.environ.pop(name)
    with tempfile.TemporaryDirectory(prefix="semarail-evolution-acceptance-") as directory:
        root = Path(directory).resolve()
        root.relative_to(Path(tempfile.gettempdir()).resolve())
        with postgres(args.postgres_bin, root) as local_port:
            print(json.dumps(accept(root, local_port, args.model, args.live_replay), ensure_ascii=False))


if __name__ == "__main__":
    main()
