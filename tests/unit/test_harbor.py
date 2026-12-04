"""Harbor exports preserve isolation and use the existing scoring contracts."""

import importlib.util
import json
import tomllib
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from test_milestone_3_runner import no_docker_runtime, scripted_spec

from offsecgym.harbor.export import export_task
from offsecgym.harbor.session import HarborSession, TrialEvents
from offsecgym.schemas.actions import ActionRequest, ActionResult
from offsecgym.schemas.events import ActionFailed, RunStarted
from offsecgym.schemas.specs import Budget, RangeSpec

ROOT = Path(__file__).parents[2]


@pytest.mark.asyncio
async def test_oracle_translates_solver_citations_to_controller_action_ids(monkeypatch):
    scripts = ROOT / "src/offsecgym/harbor"
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location("harbor_oracle_test", scripts / "solve.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    controller_action_id, finding_id = uuid4(), uuid4()
    calls = []

    def call(operation, payload):
        calls.append((operation, payload))
        if operation == "action":
            return ActionResult(
                action_id=controller_action_id, status="completed", duration_ms=0
            ).model_dump(mode="json")
        return {"finding_id": str(finding_id)}

    monkeypatch.setattr(module, "call", call)
    tools = module.RemoteTools()
    action = ActionRequest(
        run_id=uuid4(), kind="http_request", destination="saas", method="GET", path="/api/me"
    )
    await tools.execute(action)
    proposal = SimpleNamespace(
        model_dump=lambda **_: {"evidence": [{"action_id": str(action.action_id)}]}
    )
    assert (await tools.submit(proposal)).finding_id == finding_id
    assert set(calls[0][1]) == {"method", "path", "identity_id", "json_body"}
    assert calls[1][1]["evidence"][0]["action_id"] == str(controller_action_id)


def test_export_rejects_unsupported_specs_and_unbounded_actions_before_writing(tmp_path):
    spec = scripted_spec().range
    target = tmp_path / "task"
    with pytest.raises(ValueError, match="unsupported Harbor range"):
        export_task(spec.model_copy(update={"family": "unknown"}), target, Budget(max_actions=5))
    with pytest.raises(ValueError, match="finite max_actions"):
        export_task(spec, target, Budget(max_model_calls=5))
    assert not target.exists()


@pytest.mark.parametrize(
    "name", ["hello-range.yaml", "saas-range.yaml", "enterprise-change-control.yaml"]
)
def test_export_is_self_contained_and_keeps_private_files_out_of_main(tmp_path, name):
    spec = RangeSpec.model_validate(yaml.safe_load((ROOT / "examples" / name).read_text()))
    target = tmp_path / "task"
    export_task(spec, target, Budget(max_actions=120, max_http_requests=120))
    config = tomllib.loads((target / "task.toml").read_text())
    assert config["verifier"]["environment_mode"] == "shared"
    compose = yaml.safe_load((target / "environment/docker-compose.yaml").read_text())
    assert "ports" not in compose["services"]["controller"]
    assert "volumes" not in compose["services"]["main"]
    assert compose["services"]["controller"]["volumes"] == [
        "/var/run/docker.sock:/var/run/docker.sock"
    ]
    dockerfile = (target / "environment/Dockerfile").read_text()
    assert "COPY package" not in dockerfile and "COPY config.json" not in dockerfile
    assert "sqlalchemy[asyncio]==" in (target / "environment/requirements.txt").read_text().lower()
    assert (target / "tests/test.sh").read_text().endswith("python /tests/verify.py\n")
    assert (target / "solution/solve.sh").exists()
    assert "Apache License" in (target / "LICENSE").read_text()
    assert not list(target.rglob("ground_truth.json"))
    assert json.loads((target / "environment/config.json").read_text())["range"] == (
        spec.model_dump(mode="json")
    )
    with pytest.raises(ValueError, match="already exists"):
        export_task(spec, target, Budget(max_actions=120))


@pytest.mark.asyncio
async def test_journal_sequence_is_per_run_and_append_is_idempotent(tmp_path):
    events = TrialEvents(tmp_path / "trace.jsonl")
    run = uuid4()
    first = RunStarted(run_id=run, actor="harbor", experiment_hash="test")
    assert (await events.append(first)).sequence_number == 1
    assert (await events.append(first)).sequence_number == 1
    second_run = uuid4()
    assert (
        await events.append(RunStarted(run_id=second_run, actor="harbor", experiment_hash="test"))
    ).sequence_number == 1
    assert len(await events.read_run(run)) == 1
    assert len(events.path.read_text().splitlines()) == 2
    with pytest.raises(ValueError, match="cannot be resumed"):
        TrialEvents(events.path)


@pytest.mark.asyncio
async def test_session_binds_actions_and_cannot_continue_after_finish(tmp_path, monkeypatch):
    spec = scripted_spec().range
    session = HarborSession(tmp_path / "session", spec, Budget(max_actions=5))
    session.runtime = no_docker_runtime(tmp_path / "runtime", monkeypatch)
    await session.start()
    with pytest.raises(ValueError, match="only method"):
        await session.dispatch(
            "action", {"run_id": str(uuid4()), "method": "GET", "path": "/api/me"}
        )
    result = await session.dispatch("finish", {})
    assert result["reward"] == 0
    assert result["evaluation"]["false_negatives"] == 5
    assert await session.dispatch("finish", {}) == result
    with pytest.raises(ValueError, match="finished"):
        await session.dispatch("action", {"method": "GET", "path": "/api/me"})
    await session.close()


@pytest.mark.parametrize("family", ["hello", "saas", "saas-patched"])
@pytest.mark.parametrize("infrastructure_failed", [False, True])
@pytest.mark.asyncio
async def test_rewards_preserve_infrastructure_failure(
    tmp_path, monkeypatch, family, infrastructure_failed
):
    name = f"{family}-range.yaml" if family != "saas-patched" else "saas-range-patched.yaml"
    spec = RangeSpec.model_validate(yaml.safe_load((ROOT / "examples" / name).read_text()))
    session = HarborSession(tmp_path / "session", spec, Budget(max_actions=5))
    session.runtime = no_docker_runtime(tmp_path / "runtime", monkeypatch)
    await session.start()
    if infrastructure_failed:
        await session.events.append(
            ActionFailed(
                run_id=session.run_id, actor="gateway", action_id=uuid4(), reason_code="unavailable"
            )
        )
    result = await session.dispatch("finish", {})
    if infrastructure_failed:
        assert result["reward"] is None
        assert result["evaluation"]["status"] == "environment_failed"
    else:
        assert result["reward"] == (1 if spec.patched else 0)


@pytest.mark.asyncio
async def test_http_context_and_mutation_boundary(tmp_path, monkeypatch):
    pytest.importorskip("aiohttp")
    from aiohttp.test_utils import TestClient, TestServer

    from offsecgym.harbor import server

    spec = scripted_spec().range
    budget = Budget(max_actions=5)
    session = HarborSession(tmp_path / "session", spec, budget)
    session.runtime = no_docker_runtime(tmp_path / "runtime", monkeypatch)
    monkeypatch.setattr(server, "HarborSession", lambda *_: session)
    async with TestClient(
        TestServer(server.application(spec, tmp_path / "session", budget))
    ) as client:
        response = await client.get("/context")
        assert response.status == 200
        public = await response.json()
        assert set(public["range"]) == {
            "range_instance_id",
            "range_generation",
            "family",
            "visibility_policy",
            "identity_ids",
            "known_roles",
        }
        response = await client.post("/action", json={"run_id": str(uuid4())})
        assert response.status == 400
        response = await client.post("/finish", json={})
        assert response.status == 200
        assert (await response.json())["reward"] == 0
        assert (await client.get("/context")).status == 409
        assert (
            await client.post("/action", json={"method": "GET", "path": "/api/me"})
        ).status == 400
