"""Read-only MCP access to CostGuard's saved economic evidence and its gate.

Run: DATABASE_URL=postgresql+psycopg://... python -m costguard.mcp_server  (stdio transport)
No tool starts model calls or jobs; comparisons are computed, not persisted.
"""

import functools
import json

from fastapi import HTTPException
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import db
from .economics import compare_artifacts
from .models import ComparisonPolicy, PricingCatalog

mcp = MCPServer("CostGuard")
EXIT_CODES = {"pass": 0, "fail": 1}


def _needs_db(tool):
    @functools.wraps(tool)
    def wrapper(*args, **kwargs):
        if not db.is_db_online():
            raise ToolError("CostGuard database unavailable: start Postgres and set DATABASE_URL")
        try:
            return tool(*args, **kwargs)
        except ValueError as exc:  # not found / invalid input: tell the agent what to fix
            raise ToolError(str(exc)) from exc
        except HTTPException as exc:  # tools that reuse API handlers
            raise ToolError(f"{exc.detail} (use list_runs or list_reports for valid ids)") from exc
    return wrapper


def _artifacts(baseline_id: str, candidate_id: str):
    left, right = db.get_artifact(baseline_id), db.get_artifact(candidate_id)
    missing = [name for name, value in (("baseline", left), ("candidate", right)) if value is None]
    if missing:
        raise ValueError(f"{' and '.join(missing)} run not found; use list_runs for valid ids")
    return left, right


@mcp.tool()
@_needs_db
def list_investigations() -> list[dict]:
    """List model-led investigations without initiating model calls."""
    return db.list_investigations()


@mcp.tool()
@_needs_db
def get_investigation(investigation_id: str) -> dict:
    """Read findings, evidence-tool activity, proposals and separately recorded analyst cost."""
    result = db.get_investigation(investigation_id)
    if result is None:
        raise ValueError("investigation not found")
    return result


@mcp.tool()
@_needs_db
def list_runs() -> list[dict]:
    """List saved workload execution artifacts."""
    return db.list_artifacts()


@mcp.tool()
@_needs_db
def get_run(artifact_id: str) -> dict:
    """Inspect cases, model calls, usage, steps and configuration in a saved run."""
    artifact = db.get_artifact(artifact_id)
    if artifact is None:
        raise ValueError("run not found")
    return json.loads(artifact.model_dump_json())


@mcp.tool()
@_needs_db
def list_reports() -> list[dict]:
    """List saved economic comparison reports."""
    return db.list_comparisons()


@mcp.tool()
@_needs_db
def get_report(report_id: str) -> dict:
    """Read a saved comparison, including hotspots and policy evidence."""
    report = db.get_comparison(report_id)
    if report is None:
        raise ValueError("report not found")
    return report


@mcp.tool()
@_needs_db
def compare_saved_runs(baseline_id: str, candidate_id: str, pricing: PricingCatalog,
                       policy: ComparisonPolicy | None = None, monthly_requests: int | None = None) -> dict:
    """Compare two saved runs without persisting or executing anything."""
    left, right = _artifacts(baseline_id, candidate_id)
    return json.loads(compare_artifacts(left, right, pricing, policy, monthly_requests).model_dump_json())


@mcp.tool()
@_needs_db
def check_gate(baseline_id: str, candidate_id: str, pricing: PricingCatalog, policy: ComparisonPolicy,
               monthly_requests: int | None = None) -> dict:
    """Gate a candidate run against a baseline exactly as `python -m costguard gate` does in CI.

    Returns the verdict (pass / fail / inconclusive), the CLI exit code (0 / 1 / 2), policy
    violations and unknowns, evidence reasons, and the markdown report CI would post.
    """
    if not policy.has_limits():
        raise ValueError("policy needs at least one limit, e.g. max_ecso_increase_percent")
    from .__main__ import _evidence_notes, _markdown
    left, right = _artifacts(baseline_id, candidate_id)
    report = compare_artifacts(left, right, pricing, policy, monthly_requests)
    return {"status": report.status, "exit_code": EXIT_CODES.get(report.status, 2),
            "violations": report.policy.violations, "unknowns": report.policy.unknowns,
            "reasons": report.reasons, "markdown": _markdown(report, _evidence_notes(left, right))}


@mcp.tool()
@_needs_db
def inspect_hotspots(report_id: str) -> list[str]:
    """Show the largest observed cost increases in a saved comparison."""
    saved = db.get_comparison(report_id)
    if saved is None:
        raise ValueError("report not found")
    contributors = saved["report"].get("contributors", [])
    if not contributors:
        status = saved["report"].get("status")
        return [f"No cost increases to attribute (comparison status: {status}); "
                "an inconclusive comparison has no cost breakdown."]
    return contributors


@mcp.tool()
@_needs_db
def reprice_saved_run(artifact_id: str, pricing: PricingCatalog, monthly_requests: int) -> dict:
    """Calculate a hypothetical price/traffic scenario without model calls."""
    from .api import scenario, ScenarioInput
    result = scenario(ScenarioInput(artifact_id=artifact_id, pricing=pricing, monthly_requests=monthly_requests))
    return json.loads(json.dumps(result, default=lambda value: value.model_dump(mode="json")))


if __name__ == "__main__":
    from .config import load_env
    load_env()
    mcp.run()
