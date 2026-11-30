"""Run persisted investigations without replaying a lost or cancelled lease."""

import threading

from . import db
from .execution import ExperimentSpec
from .providers import ProviderError, open_client
from .observability import tracer
from .investigation import AnalystSettings, EvidenceTools, investigate

__all__ = ["execute_investigation"]


def execute_investigation(investigation_id: str) -> None:
    stop = threading.Event()

    def heartbeat():
        while not stop.wait(15):
            try:
                db.update_investigation(investigation_id)
            except Exception as exc:  # keep renewing after a transient database error
                print(f'{{"event": "heartbeat_error", "investigation_id": "{investigation_id}", '
                      f'"type": "{type(exc).__name__}"}}', flush=True)

    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        row = db.get_investigation(investigation_id)
        if row is None or row["state"] != "running":
            return
        saved = db.get_comparison(row["report_id"])
        left = db.get_artifact(saved["request"]["baseline_id"]) if saved else None
        right = db.get_artifact(saved["request"]["candidate_id"]) if saved else None
        if saved is None or left is None or right is None:
            missing = "comparison" if saved is None else "baseline or candidate run"
            db.update_investigation(investigation_id, state="failed", error=f"The {missing} no longer exists.")
            return
        source = row["request"].get("source_spec")
        tools = EvidenceTools(saved, left, right, ExperimentSpec.model_validate(source) if source else None)
        analyst = AnalystSettings.model_validate(row["request"]["analyst"])
        with open_client(analyst.provider) as client, \
                tracer.start_trace(f"investigation {investigation_id[:8]}", metadata={
                    "investigation_id": investigation_id, "report_id": row["report_id"],
                    "analyst": f"{analyst.provider}/{analyst.model}"}), \
                tracer.start_span("investigation", kind="workflow", attributes={
                    "investigation_id": investigation_id, "report_id": row["report_id"]}):
            result = investigate(row["request"]["question"], analyst, tools, client,
                progress=lambda result: db.update_investigation(investigation_id, result=result),
                should_continue=lambda: (db.get_investigation(investigation_id) or {}).get("state") == "running")
        db.update_investigation(investigation_id, result=result, state=result["state"], error=result["error"])
    except ProviderError as exc:  # names a missing setting, never a secret
        db.update_investigation(investigation_id, state="failed", error=f"Analyst provider unavailable: {exc}")
    except Exception as exc:
        db.update_investigation(investigation_id, state="failed",
                                error=f"Investigation failed ({type(exc).__name__}). Check the analyst settings in Connections.")
    finally:
        stop.set()
        thread.join(timeout=1)
