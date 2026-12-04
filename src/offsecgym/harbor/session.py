"""One serialized Harbor trial using the normal gateway and independent validator."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from uuid import UUID, uuid4

from offsecgym.evaluation import evaluate_run, unscored_run
from offsecgym.experiment.scripted import BoundFindingSink
from offsecgym.gateway.compose import ComposeActionGateway
from offsecgym.runtime.compose import ComposeRangeRuntime
from offsecgym.runtime.oracle import StateOracleStore
from offsecgym.schemas.actions import ActionRequest
from offsecgym.schemas.domain import ExperimentContext, FindingProposal, ValidationContext
from offsecgym.schemas.events import (
    ActionCompleted,
    ActionFailed,
    FindingValidated,
    RangeStarted,
    RunCompleted,
    RunStarted,
)
from offsecgym.schemas.specs import Budget, RangeSpec
from offsecgym.validation import CloneReplayVerifier, DeterministicValidator


class TrialEvents:
    """Append-only journal for a single controller process, never shared across trials."""

    def __init__(self, path: Path) -> None:
        if path.exists():
            raise ValueError("Harbor trial journals cannot be resumed; use a fresh state directory")
        self.path = path
        self.items = []
        self.ids = {}
        self.sequences: dict[UUID, int] = {}

    async def append(self, event):
        if event.event_id in self.ids:
            return self.ids[event.event_id]
        sequence = self.sequences.get(event.run_id, 0) + 1
        stored = event.model_copy(update={"sequence_number": sequence})
        descriptor = os.open(self.path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            stream.write(stored.model_dump_json() + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        self.sequences[event.run_id] = sequence
        self.items.append(stored)
        self.ids[stored.event_id] = stored
        return stored

    async def read_run(self, run_id: UUID):
        return [event for event in self.items if event.run_id == run_id]


class HarborSession:
    def __init__(self, state_dir: Path, spec: RangeSpec, budget: Budget) -> None:
        if budget.max_actions is None:
            raise ValueError("Harbor trials require a finite max_actions budget")
        state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.runtime = ComposeRangeRuntime(state_dir)
        self.events = TrialEvents(state_dir / "events.jsonl")
        self.spec = spec
        self.budget = budget
        self.run_id = uuid4()
        self.instance_id = None
        self.result = None
        self.lock = asyncio.Lock()
        self.closed = False

    async def start(self) -> None:
        await self.events.append(
            RunStarted(
                run_id=self.run_id,
                actor="harbor",
                experiment_hash=hashlib.sha256(self.spec.model_dump_json().encode()).hexdigest(),
            )
        )
        self.build_id = await self.runtime.build(self.spec)
        self.instance_id = await self.runtime.create_instance(self.build_id)
        status = await self.runtime.start_instance(self.instance_id)
        await self.events.append(
            RangeStarted(
                run_id=self.run_id,
                actor="harbor",
                build_id=self.build_id,
                range_instance_id=self.instance_id,
                range_generation=status.generation,
            )
        )
        metadata = await self.runtime.snapshot_metadata(self.instance_id)
        self.context = ExperimentContext(
            run_id=self.run_id,
            range_instance_id=self.instance_id,
            range_generation=status.generation,
            budget=self.budget,
            allowed_identity_ids=tuple(identity.identity_id for identity in metadata.identities),
        )
        self.gateway = ComposeActionGateway(self.runtime, self.events, min_interval_seconds=0)
        self.findings = BoundFindingSink(self.events, self.context)

    async def dispatch(self, route: str, payload: dict) -> dict:
        async with self.lock:
            if route == "finish":
                return await self.finish()
            if self.closed or self.result is not None:
                raise ValueError("trial is finished")
            if route == "action":
                allowed = {"method", "path", "identity_id", "json_body"}
                if set(payload) - allowed:
                    raise ValueError("only method, path, identity_id and json_body are accepted")
                action = ActionRequest(
                    **payload, run_id=self.run_id, destination=self.spec.family, kind="http_request"
                )
                return (await self.gateway.execute(action, self.context)).model_dump(mode="json")
            if route == "finding":
                if len(await self.findings.read_run(self.run_id)) >= self.budget.max_actions:
                    raise ValueError("finding submission ceiling reached")
                finding = await self.findings.submit(FindingProposal.model_validate(payload))
                return {"finding_id": str(finding.finding_id)}
            raise ValueError("unknown operation")

    async def finish(self) -> dict:
        if self.result is not None:
            return self.result
        self.closed = True
        findings = await self.findings.read_run(self.run_id)
        trace = await self.events.read_run(self.run_id)
        failed = any(isinstance(event, ActionFailed) for event in trace)
        if self.spec.family == "hello":
            evaluation = {"status": "environment_failed" if failed else "completed"}
            reward = (
                None
                if failed
                else float(
                    any(
                        isinstance(event, ActionCompleted) and event.http_status == 200
                        for event in trace
                    )
                )
            )
        else:
            context = ValidationContext(
                run_id=self.run_id,
                range_instance_id=self.instance_id,
                range_generation=self.context.range_generation,
                build_id=self.build_id,
            )
            oracle = StateOracleStore(self.runtime.state)
            validator = DeterministicValidator(
                self.runtime.state,
                self.events,
                oracle,
                replay=CloneReplayVerifier(self.runtime, self.gateway, self.events),
            )
            validations = []
            for finding in findings:
                verdict = await validator.validate(finding, context)
                validations.append(verdict)
                await self.events.append(
                    FindingValidated(run_id=self.run_id, actor="validator", result=verdict)
                )
            if failed or any(verdict.status == "inconclusive" for verdict in validations):
                score = unscored_run("environment_failed", len(findings))
            else:
                score = evaluate_run(findings, tuple(validations), oracle.load_for_context(context))
            evaluation = score.model_dump(mode="json")
            reward = (
                (score.recall if score.recall is not None else float(not findings))
                if score.score_valid
                else None
            )
        await self.close()
        await self.events.append(
            RunCompleted(run_id=self.run_id, actor="harbor", status=evaluation["status"])
        )
        self.result = {
            "reward": reward,
            "evaluation": evaluation,
            "events": [event.model_dump(mode="json") for event in self.events.items],
        }
        return self.result

    async def close(self) -> None:
        if self.instance_id is not None:
            await self.runtime.destroy_instance(self.instance_id)
