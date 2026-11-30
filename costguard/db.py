"""Persistent records and a small PostgreSQL-backed job queue."""

import hashlib
import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, create_engine, func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, load_only, mapped_column

from .execution import ExecutionArtifact, ExperimentSpec


def database_url() -> str:
    return os.environ.get(
        "DATABASE_URL",
        "postgresql+psycopg://costguard:costguard@localhost:5432/costguard",
    )


def _init_engine(url: str):
    connect_args = {}
    if "postgresql" in url or "psycopg" in url:
        connect_args = {"connect_timeout": 2}
    return create_engine(url, pool_pre_ping=True, connect_args=connect_args)


engine = _init_engine(database_url())

# High-speed in-memory query cache & DB circuit-breaker
_query_cache: dict[str, tuple[float, Any]] = {}
_CACHE_TTL_SECONDS: float = 3.0
_last_db_check: float = 0.0
_is_db_online: bool = True
_DB_RECHECK_INTERVAL: float = 5.0
_DB_ONLINE_RECHECK_INTERVAL: float = 2.0
_probe_lock = threading.Lock()


def get_cached(key: str):
    item = _query_cache.get(key)
    if item:
        ts, val = item
        if time.time() - ts < _CACHE_TTL_SECONDS:
            return val
        _query_cache.pop(key, None)
    return None


def set_cached(key: str, val: Any):
    _query_cache[key] = (time.time(), val)


def invalidate_query_cache():
    _query_cache.clear()


def _mark(online: bool) -> bool:
    global _last_db_check, _is_db_online
    _is_db_online = online
    _last_db_check = time.time()  # after the probe: a slow failed connect must not reopen the check at once
    return online


def is_db_online() -> bool:
    """Circuit breaker: probe at most every few seconds, by one thread at a time.

    While Postgres is down, callers get False immediately instead of each waiting on a connect.
    """
    interval = _DB_RECHECK_INTERVAL if not _is_db_online else _DB_ONLINE_RECHECK_INTERVAL
    if time.time() - _last_db_check < interval:
        return _is_db_online
    if not _probe_lock.acquire(blocking=False):
        return _is_db_online  # another thread is probing; use the last known state
    try:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            return _mark(False)
        return _mark(True)
    finally:
        _probe_lock.release()


class Base(DeclarativeBase):
    pass


class ArtifactRow(Base):
    __tablename__ = "artifacts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    suite_id: Mapped[str] = mapped_column(String(200), index=True)
    name: Mapped[str] = mapped_column(String(200))
    digest: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)


class SuiteRow(Base):
    __tablename__ = "suites"
    id: Mapped[str] = mapped_column(String(200), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONB)


class BaselineRow(Base):
    __tablename__ = "baselines"
    suite_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    artifact_id: Mapped[str] = mapped_column(String(36), ForeignKey("artifacts.id"))


class ComparisonRow(Base):
    __tablename__ = "comparisons"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    baseline_id: Mapped[str] = mapped_column(String(36), ForeignKey("artifacts.id"))
    candidate_id: Mapped[str] = mapped_column(String(36), ForeignKey("artifacts.id"))
    request_payload: Mapped[dict] = mapped_column(JSONB)
    report: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)


class JobRow(Base):
    __tablename__ = "jobs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    state: Mapped[str] = mapped_column(String(24), index=True)
    spec: Mapped[dict] = mapped_column(JSONB)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    total: Mapped[int] = mapped_column(Integer)
    artifact_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("artifacts.id"), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # What the runner is doing right now and the questions already answered (shown on the job page).
    live: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)


class SettingRow(Base):
    __tablename__ = "settings"
    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONB)


class InvestigationRow(Base):
    __tablename__ = "investigations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    report_id: Mapped[str] = mapped_column(String(36), ForeignKey("comparisons.id"))
    state: Mapped[str] = mapped_column(String(24), index=True)
    request: Mapped[dict] = mapped_column(JSONB)
    result: Mapped[dict] = mapped_column(JSONB)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    proposal_job_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("jobs.id"), nullable=True)
    proposal_report_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("comparisons.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)


class DatabaseUnavailable(RuntimeError):
    """Raised without waiting on a connection while the circuit breaker reports Postgres down."""


@contextmanager
def session_scope():
    if not is_db_online():
        raise DatabaseUnavailable("Database connection is currently unavailable")
    try:
        with Session(engine) as session:
            with session.begin():
                yield session
    except OperationalError:
        _mark(False)  # connection lost mid-request: open the breaker for everyone else
        raise


def ready() -> bool:
    return is_db_online()


def _json(model) -> dict:
    return json.loads(model.model_dump_json())


def import_artifact(artifact: ExecutionArtifact) -> tuple[str, bool]:
    payload = _json(artifact)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    artifact_id = str(artifact.artifact_id)
    with session_scope() as session:
        existing = session.get(ArtifactRow, artifact_id)
        if existing:
            if existing.digest != digest:
                raise ValueError("artifact_id already exists with different content")
            return artifact_id, False
        session.add(ArtifactRow(
            id=artifact_id,
            suite_id=artifact.suite_id,
            name=artifact.name,
            digest=digest,
            payload=payload,
        ))
    invalidate_query_cache()
    return artifact_id, True


def get_artifact(artifact_id: str) -> ExecutionArtifact | None:
    with session_scope() as session:
        row = session.get(ArtifactRow, artifact_id)
        return ExecutionArtifact.model_validate(row.payload) if row else None


def list_artifacts(limit: int = 50, offset: int = 0) -> list[dict]:
    cache_key = f"artifacts_{limit}" if not offset else f"artifacts_{limit}_{offset}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    with session_scope() as session:
        config = ArtifactRow.payload["configuration"]
        stmt = (
            select(ArtifactRow.id, ArtifactRow.suite_id, ArtifactRow.name, ArtifactRow.created_at,
                   config["provider"].astext, config["model"].astext,
                   func.jsonb_array_length(ArtifactRow.payload["cases"]))
            .order_by(ArtifactRow.created_at.desc(), ArtifactRow.id.desc())
            .limit(limit)
            .offset(offset)
        )
        res = [{"id": id_, "suite_id": suite_id, "name": name, "created_at": created.isoformat(),
                "provider": provider, "model": model, "cases": cases}
               for id_, suite_id, name, created, provider, model, cases in session.execute(stmt).all()]
        set_cached(cache_key, res)
        return res


def save_suite(spec: ExperimentSpec) -> str:
    with session_scope() as session:
        row = session.get(SuiteRow, spec.suite_id)
        if row is None:
            session.add(SuiteRow(id=spec.suite_id, payload=_json(spec)))
        else:
            row.payload = _json(spec)
    invalidate_query_cache()
    return spec.suite_id


def get_suite(suite_id: str) -> ExperimentSpec | None:
    with session_scope() as session:
        row = session.get(SuiteRow, suite_id)
        return ExperimentSpec.model_validate(row.payload) if row else None


def list_suites() -> list[dict]:
    cache_key = "suites_list"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    with session_scope() as session:
        rows = session.scalars(select(SuiteRow).order_by(SuiteRow.id)).all()
        res = [{"suite_id": r.id, "name": r.payload.get("name", r.id)} for r in rows]
        set_cached(cache_key, res)
        return res


def set_baseline(suite_id: str, artifact_id: str) -> None:
    artifact = get_artifact(artifact_id)
    if artifact is None or artifact.suite_id != suite_id:
        raise ValueError("baseline artifact must exist in the selected suite")
    with session_scope() as session:
        row = session.get(BaselineRow, suite_id)
        if row is None:
            session.add(BaselineRow(suite_id=suite_id, artifact_id=artifact_id))
        else:
            row.artifact_id = artifact_id
    invalidate_query_cache()


def get_baseline(suite_id: str) -> str | None:
    with session_scope() as session:
        row = session.get(BaselineRow, suite_id)
        return row.artifact_id if row else None


def save_comparison(baseline_id: str, candidate_id: str, request: dict, report: dict) -> str:
    report_id = str(uuid4())
    with session_scope() as session:
        session.add(ComparisonRow(
            id=report_id,
            baseline_id=baseline_id,
            candidate_id=candidate_id,
            request_payload=request,
            report=report,
        ))
    invalidate_query_cache()
    return report_id


def get_comparison(report_id: str) -> dict | None:
    with session_scope() as session:
        row = session.get(ComparisonRow, report_id)
        return {"id": row.id, "request": row.request_payload, "report": row.report} if row else None


def _verdict_summary(report: dict) -> dict:
    """The verdict in a sentence's worth of facts: why, and the two headline numbers."""
    policy = report.get("policy") or {}
    why = [*(policy.get("violations") or []), *(policy.get("unknowns") or []), *(report.get("reasons") or [])]
    outcome = ((report.get("economic") or {}).get("outcome_economics")) or {}

    def pick(metric: dict | None) -> dict | None:
        return {k: metric.get(k) for k in ("baseline", "candidate", "delta_percent")} if metric else None
    return {"why": list(dict.fromkeys(why))[:3], "ecso": pick(outcome.get("cost_per_successful_task")),
            "success": pick(outcome.get("success_rate"))}


def list_comparisons(limit: int = 50, offset: int = 0) -> list[dict]:
    cache_key = f"comparisons_{limit}" if not offset else f"comparisons_{limit}_{offset}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    with session_scope() as session:
        stmt = (
            select(ComparisonRow)
            .options(load_only(ComparisonRow.id, ComparisonRow.baseline_id, ComparisonRow.candidate_id, ComparisonRow.report, ComparisonRow.created_at))
            .order_by(ComparisonRow.created_at.desc(), ComparisonRow.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = session.scalars(stmt).all()
        ids = {r.baseline_id for r in rows} | {r.candidate_id for r in rows}
        config = ArtifactRow.payload["configuration"]
        runs = {id_: {"name": name, "suite_id": suite, "model": f"{provider}/{model}" if model else None}
                for id_, name, suite, provider, model in session.execute(
                    select(ArtifactRow.id, ArtifactRow.name, ArtifactRow.suite_id, config["provider"].astext,
                           config["model"].astext).where(ArtifactRow.id.in_(ids))).all()} if ids else {}
        res = []
        for r in rows:
            base, cand = runs.get(r.baseline_id, {}), runs.get(r.candidate_id, {})
            res.append({"id": r.id, "baseline_id": r.baseline_id, "candidate_id": r.candidate_id,
                        "baseline_name": base.get("name"), "candidate_name": cand.get("name"),
                        "baseline_model": base.get("model"), "candidate_model": cand.get("model"),
                        "suite_id": base.get("suite_id"), "status": (r.report or {}).get("status"),
                        "created_at": r.created_at.isoformat(), **_verdict_summary(r.report or {})})
        set_cached(cache_key, res)
        return res


def create_job(spec: ExperimentSpec) -> str:
    job_id = str(uuid4())
    with session_scope() as session:
        session.add(JobRow(id=job_id, state="queued", spec=_json(spec), total=len(spec.cases)))
    invalidate_query_cache()
    return job_id


def get_job(job_id: str, live: bool = False) -> dict | None:
    with session_scope() as session:
        row = session.get(JobRow, job_id)
        if row is None:
            return None
        view = _job_view(row)
        if live:
            view["live"] = row.live
        return view


def get_job_spec(job_id: str) -> dict | None:
    with session_scope() as session:
        row = session.get(JobRow, job_id)
        return row.spec if row else None


def list_active() -> dict:
    """Runs and investigations that are queued or running, for the activity bar."""
    with session_scope() as session:
        jobs = session.scalars(select(JobRow).options(load_only(
            JobRow.id, JobRow.state, JobRow.spec, JobRow.progress, JobRow.total, JobRow.artifact_id,
            JobRow.error, JobRow.created_at)).where(JobRow.state.in_(("queued", "running")))
            .order_by(JobRow.created_at)).all()
        investigations = session.scalars(select(InvestigationRow).where(
            InvestigationRow.state.in_(("queued", "running"))).order_by(InvestigationRow.created_at)).all()
        return {"jobs": [_job_view(row) for row in jobs],
                "investigations": [{"id": row.id, "state": row.state,
                                    "question": (row.request or {}).get("question", "")[:120],
                                    "calls": len((row.result or {}).get("calls") or []),
                                    "max_calls": ((row.request or {}).get("analyst") or {}).get("max_calls")}
                                   for row in investigations]}


def _job_view(row: JobRow) -> dict:
    spec = row.spec or {}
    return {"id": row.id, "state": row.state, "progress": row.progress, "total": row.total,
            "artifact_id": row.artifact_id, "error": row.error,
            "name": spec.get("name"), "suite_id": spec.get("suite_id"),
            "provider": spec.get("provider"), "model": spec.get("model"),
            "created_at": row.created_at.isoformat() if row.created_at else None}


def list_jobs(limit: int = 50) -> list[dict]:
    cache_key = f"jobs_{limit}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    with session_scope() as session:
        stmt = (
            select(JobRow)
            .options(load_only(JobRow.id, JobRow.state, JobRow.spec, JobRow.progress, JobRow.total, JobRow.artifact_id, JobRow.error, JobRow.created_at))
            .order_by(JobRow.created_at.desc())
            .limit(limit)
        )
        rows = session.scalars(stmt).all()
        res = [_job_view(row) for row in rows]
        set_cached(cache_key, res)
        return res


def claim_job() -> tuple[str, ExperimentSpec] | None:
    now = datetime.now(timezone.utc)
    with session_scope() as session:
        # Locked rows are being heartbeated right now; skip them rather than race the renewal.
        expired = session.scalars(select(JobRow).where(JobRow.state == "running", JobRow.lease_until < now)
                                  .with_for_update(skip_locked=True)).all()
        for row in expired:
            row.state = "interrupted"
            row.error = "Runner lease expired; paid calls are not replayed automatically"
        row = session.scalars(
            select(JobRow).where(JobRow.state == "queued")
            .order_by(JobRow.created_at).with_for_update(skip_locked=True).limit(1)
        ).first()
        if row is None:
            return None
        row.state = "running"
        row.lease_until = now + timedelta(seconds=60)
        return row.id, ExperimentSpec.model_validate(row.spec)


def update_job(job_id: str, *, progress: int | None = None, state: str | None = None,
               artifact_id: str | None = None, error: str | None = None, live: dict | None = None) -> None:
    with session_scope() as session:
        row = session.get(JobRow, job_id, with_for_update=True)
        if row is None:
            raise ValueError("job not found")
        if progress is not None:
            row.progress = progress
        if live is not None:
            row.live = json.loads(json.dumps(live, default=str))
        # Only a running job changes state: cancelled, interrupted and finished jobs stay as they
        # are, so a runner that lost its lease or missed a cancellation cannot overwrite them.
        transition_allowed = row.state == "running"
        if state is not None and transition_allowed:
            row.state = state
        if artifact_id is not None:
            row.artifact_id = artifact_id
        if error is not None and (state is None or transition_allowed):
            row.error = error
        if row.state == "running":
            row.lease_until = datetime.now(timezone.utc) + timedelta(seconds=60)
    invalidate_query_cache()


def cancel_job(job_id: str) -> bool:
    with session_scope() as session:
        row = session.get(JobRow, job_id, with_for_update=True)
        if row is None or row.state not in {"queued", "running"}:
            return False
        row.state = "cancelled"
    invalidate_query_cache()
    return True


def get_analyst_settings() -> dict | None:
    with session_scope() as session:
        row = session.get(SettingRow, "analyst")
        return row.payload if row else None


def save_analyst_settings(settings) -> None:
    with session_scope() as session:
        row = session.get(SettingRow, "analyst")
        if row is None:
            session.add(SettingRow(id="analyst", payload=_json(settings)))
        else:
            row.payload = _json(settings)
    invalidate_query_cache()


def source_experiment(artifact_id: str) -> ExperimentSpec | None:
    with session_scope() as session:
        row = session.scalars(select(JobRow).where(JobRow.artifact_id == artifact_id)
                              .order_by(JobRow.created_at.desc()).limit(1)).first()
        return ExperimentSpec.model_validate(row.spec) if row else None


def create_investigation(report_id: str, question: str, analyst, source=None) -> str:
    investigation_id = str(uuid4())
    with session_scope() as session:
        session.add(InvestigationRow(
            id=investigation_id, report_id=report_id, state="queued", result={},
            request={"question": question, "analyst": _json(analyst),
                     "source_spec": _json(source) if source else None},
        ))
    invalidate_query_cache()
    return investigation_id


def count_paid_work(since: datetime) -> dict:
    """Runs and investigations on a real provider (not the simulator), for the spending limits."""
    paid_job = JobRow.spec["provider"].astext != "simulator"
    paid_investigation = InvestigationRow.request["analyst"]["provider"].astext != "simulator"
    with session_scope() as session:
        def count(*where) -> int:
            return int(session.scalar(select(func.count()).where(*where)) or 0)
        return {
            "active_jobs": count(paid_job, JobRow.state.in_(("queued", "running"))),
            "recent_jobs": count(paid_job, JobRow.created_at >= since),
            "recent_investigations": count(paid_investigation, InvestigationRow.created_at >= since),
        }


def _investigation_view(row: InvestigationRow) -> dict:
    return {"id": row.id, "report_id": row.report_id, "state": row.state,
            "request": row.request, "result": row.result, "error": row.error,
            "proposal_job_id": row.proposal_job_id, "proposal_report_id": row.proposal_report_id,
            "created_at": row.created_at.isoformat()}


def get_investigation(investigation_id: str) -> dict | None:
    with session_scope() as session:
        row = session.get(InvestigationRow, investigation_id)
        return _investigation_view(row) if row else None


def list_investigations(limit: int = 50, offset: int = 0) -> list[dict]:
    cache_key = f"investigations_{limit}" if not offset else f"investigations_{limit}_{offset}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    with session_scope() as session:
        stmt = (
            select(InvestigationRow)
            .options(load_only(InvestigationRow.id, InvestigationRow.report_id, InvestigationRow.state, InvestigationRow.request, InvestigationRow.created_at))
            .order_by(InvestigationRow.created_at.desc(), InvestigationRow.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = session.scalars(stmt).all()
        res = [{"id": row.id, "report_id": row.report_id, "state": row.state,
                 "question": (row.request or {}).get("question", "Investigation"), "created_at": row.created_at.isoformat()}
                for row in rows]
        set_cached(cache_key, res)
        return res


def get_dashboard_summary(limit: int = 8) -> dict:
    """Optimized batch query for dashboard KPIs and cards with instant TTL cache."""
    cache_key = f"dashboard_summary_{limit}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached

    summary = {
        "jobs": list_jobs(limit=limit),
        "reports": list_comparisons(limit=limit),
        "artifacts": list_artifacts(limit=limit),
        "investigations": list_investigations(limit=limit),
    }
    set_cached(cache_key, summary)
    return summary


def claim_investigation() -> str | None:
    now = datetime.now(timezone.utc)
    with session_scope() as session:
        expired = session.scalars(select(InvestigationRow).where(
            InvestigationRow.state == "running", InvestigationRow.lease_until < now)
            .with_for_update(skip_locked=True)).all()
        for row in expired:
            row.state = "interrupted"
            row.error = "Runner lease expired; analyst calls are not replayed automatically"
        row = session.scalars(select(InvestigationRow).where(InvestigationRow.state == "queued")
            .order_by(InvestigationRow.created_at).with_for_update(skip_locked=True).limit(1)).first()
        if row is None:
            return None
        row.state = "running"
        row.lease_until = now + timedelta(seconds=180)
        return row.id


def update_investigation(investigation_id: str, *, result=None, state=None, error=None) -> None:
    with session_scope() as session:
        row = session.get(InvestigationRow, investigation_id, with_for_update=True)
        if row is None:
            return
        if result is not None:
            row.result = json.loads(json.dumps(result, default=str))
        if row.state == "running":
            if state is not None:
                row.state = state
            row.error = error
            row.lease_until = datetime.now(timezone.utc) + timedelta(seconds=180)
    invalidate_query_cache()


def cancel_investigation(investigation_id: str) -> bool:
    with session_scope() as session:
        row = session.get(InvestigationRow, investigation_id, with_for_update=True)
        if row is None or row.state not in {"queued", "running"}:
            return False
        row.state = "cancelled"
    invalidate_query_cache()
    return True


def run_investigation_proposal(investigation_id: str, check=None) -> str:
    """The explicit execution action is idempotent to avoid duplicate paid jobs.

    `check(spec)` may refuse a new job (the spending limits) by raising."""
    with session_scope() as session:
        row = session.get(InvestigationRow, investigation_id, with_for_update=True)
        if row is None:
            raise ValueError("investigation not found")
        if row.proposal_job_id:
            return row.proposal_job_id
        if row.state != "completed" or not row.result.get("proposal"):
            raise ValueError("completed investigation has no executable proposal")
        spec = ExperimentSpec.model_validate(row.result["proposal"]["spec"])
        if check is not None:
            check(spec)
        job_id = str(uuid4())
        session.add(JobRow(id=job_id, state="queued", spec=_json(spec), total=len(spec.cases)))
        session.flush()
        row.proposal_job_id = job_id
        invalidate_query_cache()
        return job_id


def compare_investigation_proposal(investigation_id: str) -> str:
    """Compare the proposed run against the original baseline and original policy."""
    from .economics import compare_artifacts
    from .models import ComparisonPolicy, PricingCatalog
    with session_scope() as session:
        row = session.get(InvestigationRow, investigation_id, with_for_update=True)
        if row is None:
            raise ValueError("investigation not found")
        if row.proposal_report_id:
            return row.proposal_report_id
        job = session.get(JobRow, row.proposal_job_id) if row.proposal_job_id else None
        if job is None or not job.artifact_id or job.state != "completed":
            raise ValueError("proposed experiment has not completed")
        original = session.get(ComparisonRow, row.report_id)
        request = dict(original.request_payload)
        request["candidate_id"] = job.artifact_id
        left = ExecutionArtifact.model_validate(session.get(ArtifactRow, original.baseline_id).payload)
        right = ExecutionArtifact.model_validate(session.get(ArtifactRow, job.artifact_id).payload)
        report = compare_artifacts(left, right, PricingCatalog.model_validate(request["pricing"]),
            ComparisonPolicy.model_validate(request["policy"]) if request.get("policy") else None,
            request.get("monthly_requests"))
        report_id = str(uuid4())
        session.add(ComparisonRow(id=report_id, baseline_id=original.baseline_id,
            candidate_id=job.artifact_id, request_payload=request, report=_json(report)))
        session.flush()
        row.proposal_report_id = report_id
        invalidate_query_cache()
        return report_id
