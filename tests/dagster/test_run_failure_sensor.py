"""doc_run_failure_sensor unit tests."""

from __future__ import annotations

from unittest.mock import patch

from rag_api.defs.sensors.run_failure_sensor import fail_doc_if_stuck

DOC_ID = "11111111-1111-1111-1111-111111111111"
RUN_ID = "run-aaaa"


def _call(doc: dict | None):
    with (
        patch("rag_api.infra.postgres.get_doc_by_id", return_value=doc),
        patch("rag_api.pipeline.utils.doc_state.set_failed") as set_failed,
    ):
        result = fail_doc_if_stuck(DOC_ID, RUN_ID, "ingest_job", "Run worker crashed")
    return result, set_failed


def test_running_doc_owned_by_run_is_failed():
    result, set_failed = _call({"status": "running", "run_id": RUN_ID})
    assert result is True
    set_failed.assert_called_once()
    args, kwargs = set_failed.call_args
    assert args[0] == DOC_ID
    assert "Run worker crashed" in args[1]
    assert kwargs["run_id"] == RUN_ID


def test_deleting_doc_owned_by_run_is_failed():
    result, set_failed = _call({"status": "deleting", "run_id": RUN_ID})
    assert result is True
    set_failed.assert_called_once()


def test_already_failed_doc_is_skipped():
    result, set_failed = _call({"status": "failed", "run_id": RUN_ID})
    assert result is False
    set_failed.assert_not_called()


def test_doc_owned_by_another_run_is_skipped():
    result, set_failed = _call({"status": "running", "run_id": "run-bbbb"})
    assert result is False
    set_failed.assert_not_called()


def test_missing_doc_is_skipped():
    result, set_failed = _call(None)
    assert result is False
    set_failed.assert_not_called()
