"""doc_run_failure_sensor — mark documents failed when an ingest/delete run dies.

ingest_failure_hook / delete_failure_hook and the op-level try/except run inside the run
process, so they never fire when the process is killed (OOMKilled, node eviction, activeDeadline).
In that case the document would stay in status=running/deleting forever. This sensor runs in the
Dagster daemon and is the safety net for those cases.

It is idempotent with the hooks: it only acts when the document is still running/deleting and its
run_id matches the failed run, so a document already marked failed by a hook is left untouched.
"""

from __future__ import annotations

import logging

from dagster import DefaultSensorStatus, RunFailureSensorContext, run_failure_sensor

from rag_api.defs.jobs.delete_job import delete_job
from rag_api.defs.jobs.ingest_job import ingest_job

logger = logging.getLogger(__name__)

_ACTIVE_STATUSES = ("running", "deleting")
_MAX_REASON_LEN = 200


def fail_doc_if_stuck(doc_id: str, run_id: str, job_name: str, reason: str) -> bool:
    """Set the document to failed if it is still owned by the failed run.

    Returns True when the document was transitioned, False when it was skipped.
    """
    from rag_api.infra.postgres import get_doc_by_id
    from rag_api.pipeline.utils.doc_state import set_failed

    doc = get_doc_by_id(doc_id)
    if doc is None:
        logger.info("Run failure ignored (document not found): doc_id=%s run_id=%s", doc_id, run_id)
        return False

    status = doc.get("status", "")
    if status not in _ACTIVE_STATUSES:
        logger.debug(
            "Run failure ignored (already handled): doc_id=%s status=%s run_id=%s", doc_id, status, run_id
        )
        return False

    if doc.get("run_id", "") != run_id:
        logger.info(
            "Run failure ignored (document owned by another run): doc_id=%s doc_run_id=%s failed_run_id=%s",
            doc_id,
            doc.get("run_id", ""),
            run_id,
        )
        return False

    message = f"{job_name} run failed without an op failure hook: {reason}"[:500]
    set_failed(doc_id, message, run_id=run_id)
    logger.warning("Document marked failed by run failure sensor: doc_id=%s run_id=%s", doc_id, run_id)
    return True


@run_failure_sensor(
    monitored_jobs=[ingest_job, delete_job],
    default_status=DefaultSensorStatus.RUNNING,
    minimum_interval_seconds=30,
    description="Mark the document failed when an ingest_job / delete_job run fails without running its hooks.",
)
def doc_run_failure_sensor(context: RunFailureSensorContext) -> None:
    run = context.dagster_run
    doc_id = run.tags.get("doc_id", "")
    if not doc_id:
        logger.info("Run failure ignored (no doc_id tag): run_id=%s job=%s", run.run_id, run.job_name)
        return

    reason = (context.failure_event.message or "")[:_MAX_REASON_LEN]
    try:
        fail_doc_if_stuck(doc_id, run.run_id, run.job_name, reason)
    except Exception:
        logger.exception("Run failure sensor error: doc_id=%s run_id=%s", doc_id, run.run_id)
