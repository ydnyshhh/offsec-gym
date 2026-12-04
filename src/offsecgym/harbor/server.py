"""Trusted HTTP bridge. Only this container receives access to the Docker daemon."""

from __future__ import annotations

import json
import os
from pathlib import Path

from aiohttp import web
from pydantic import ValidationError

from offsecgym.harbor.session import HarborSession
from offsecgym.schemas.domain import FindingProposal, agent_visible_context
from offsecgym.schemas.specs import Budget, RangeSpec


def application(spec: RangeSpec, state: Path, budget: Budget) -> web.Application:
    session = HarborSession(state, spec, budget)

    async def lifecycle(app):
        try:
            await session.start()
            yield
        finally:
            await session.close()

    async def context(request):
        if session.closed:
            raise web.HTTPConflict(text="trial is finished")
        metadata = await session.runtime.snapshot_metadata(session.instance_id)
        visible = agent_visible_context(metadata, visibility_policy="white_box_accounts")
        return web.json_response(
            {
                "run_id": str(session.run_id),
                "range": visible.model_dump(mode="json"),
                "budget": budget.model_dump(mode="json"),
                "finding_schema": FindingProposal.model_json_schema(),
            }
        )

    async def operation(request):
        try:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("JSON object required")
            result = await session.dispatch(request.match_info["operation"], payload)
            return web.json_response(result)
        except (ValueError, ValidationError) as error:
            return web.json_response({"error": str(error)}, status=400)

    app = web.Application(client_max_size=128 * 1024)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/context", context)
    app.router.add_post("/{operation:action|finding|finish}", operation)
    return app


def main() -> None:
    config = json.loads(Path(os.environ["OFFSECGYM_HARBOR_CONFIG"]).read_text())
    app = application(
        RangeSpec.model_validate(config["range"]),
        Path("/state"),
        Budget.model_validate(config["budget"]),
    )
    web.run_app(app, host="0.0.0.0", port=8080, shutdown_timeout=120, access_log=None)


if __name__ == "__main__":
    main()
