"""
Interrupted New check uploads and analyses.

- A policy or prescription uploaded from New check stays out of every list
  until the app confirms it, and is removed if it is never confirmed.
- A durable check whose job failed or expired is shown as failed in History,
  never as waiting for an answer.
"""

from datetime import datetime, timedelta, timezone

import pytest
from beanie import init_beanie
from bson import ObjectId

from app.models.multi_policy_session import MultiPolicyAnalysisSession, PolicyAnalysisEntry
from app.models.policy import Policy
from app.models.prescription import Prescription
from app.models.stored_file import StoredFile
from app.services import analysis_jobs as jobs
from app.services import maintenance
from app.services.crud_service import CrudService
from app.services.report_grouping import get_report_group, list_report_groups

USER = "owner"


@pytest.fixture
async def store(db, monkeypatch):
    # The delete cascade looks up stored files; the shared fixture leaves them out.
    await init_beanie(database=db, document_models=[Policy, Prescription, MultiPolicyAnalysisSession, StoredFile])
    monkeypatch.setattr(jobs, "get_database", lambda: db)
    monkeypatch.setattr(maintenance, "get_database", lambda: db)
    return db


async def _age(model, doc, minutes):
    await model.get_motor_collection().update_one(
        {"_id": doc.id}, {"$set": {"updatedAt": datetime.now(timezone.utc) - timedelta(minutes=minutes)}},
    )


# ── Pending uploads stay out of lists until confirmed ─────────────────────────

async def test_pending_upload_is_hidden_until_confirmed(store):
    service = CrudService(Policy, "Policy")
    saved = await service.create(USER, {"policyName": "Saved"})
    pending = await service.create(USER, {"policyName": "Reading", "uploadPending": True})

    listed = await service.list_paginated(USER)
    assert [doc["_id"] for doc in listed["docs"]] == [str(saved.id)]
    assert listed["totalDocs"] == 1
    # The upload flow still reads its own record while it is pending.
    assert await service.get_by_id(USER, str(pending.id)) is not None

    await service.update(USER, str(pending.id), {"uploadPending": False})
    listed = await service.list_paginated(USER)
    assert {doc["_id"] for doc in listed["docs"]} == {str(saved.id), str(pending.id)}


async def test_prescriptions_without_the_flag_are_listed(store):
    service = CrudService(Prescription, "Prescription")
    typed = await service.create(USER, {"isManual": True, "extractedPrescriptionText": "Fever, paracetamol"})
    await service.create(USER, {"uploadPending": True})

    listed = await service.list_paginated(USER)
    assert [doc["_id"] for doc in listed["docs"]] == [str(typed.id)]


# ── Unconfirmed uploads are removed by maintenance ────────────────────────────

async def test_stale_unconfirmed_uploads_are_removed(store):
    policies = CrudService(Policy, "Policy")
    prescriptions = CrudService(Prescription, "Prescription")
    stale_policy = await policies.create(USER, {"uploadPending": True})
    stale_rx = await prescriptions.create(USER, {"uploadPending": True})
    fresh = await policies.create(USER, {"uploadPending": True})
    confirmed = await policies.create(USER, {"uploadPending": False})
    legacy = await policies.create(USER, {})
    for model, doc in ((Policy, stale_policy), (Prescription, stale_rx), (Policy, confirmed), (Policy, legacy)):
        await _age(model, doc, 600)

    removed = await maintenance.expire_pending_uploads()

    assert removed == 2
    assert await Policy.get(stale_policy.id) is None
    assert await Prescription.get(stale_rx.id) is None
    for kept in (fresh, confirmed, legacy):
        assert await Policy.get(kept.id) is not None


async def test_upload_a_live_job_is_reading_is_kept(store):
    prescriptions = CrudService(Prescription, "Prescription")
    reading = await prescriptions.create(USER, {"uploadPending": True})
    await _age(Prescription, reading, 600)
    job = await jobs.create_job(USER, jobs._consent_version(), True)
    await store.analysis_jobs.update_one(
        {"_id": ObjectId(job["id"])}, {"$set": {"pendingPrescription": str(reading.id), "status": "queued"}},
    )

    assert await maintenance.expire_pending_uploads() == 0
    assert await Prescription.get(reading.id) is not None


async def test_disabled_grace_skips_the_sweep(store, monkeypatch):
    settings = maintenance.get_settings()
    monkeypatch.setattr(settings, "PENDING_UPLOAD_GRACE_MINUTES", 0)
    called = []

    async def fake_run_if_due(name, task, hours):
        called.append(name)

    monkeypatch.setattr(maintenance, "_run_if_due", fake_run_if_due)
    await maintenance.run_due_maintenance()
    assert "pending_uploads" not in called


# ── History shows failed checks as failed ─────────────────────────────────────

async def _durable_check(store, job_status, *, expires_in=timedelta(hours=1)):
    job = await jobs.create_job(USER, jobs._consent_version(), True)
    oid = ObjectId(job["id"])
    session = MultiPolicyAnalysisSession(
        id=oid,
        user_id=USER,
        prescription_id="rx-1",
        status="waiting_for_user",
        durable_job=True,
        policy_analyses=[
            PolicyAnalysisEntry(policy_id="p-1", policy_name="Done", status="completed", overall_status="Covered"),
            PolicyAnalysisEntry(
                policy_id="p-2", policy_name="Asking", status="waiting_for_user",
                questions=[{"id": "q1", "question": "Was it planned?"}],
            ),
        ],
    )
    await session.insert()
    await store.analysis_jobs.update_one(
        {"_id": oid},
        {"$set": {"status": job_status, "expiresAt": jobs._utcnow() + expires_in}},
    )
    return str(oid)


@pytest.mark.parametrize("job_status", ["failed", "expired"])
async def test_failed_or_expired_check_is_failed_in_history(store, job_status):
    group_id = await _durable_check(store, job_status)

    for group in ((await list_report_groups(USER))["docs"][0], await get_report_group(USER, group_id)):
        assert group["status"] == "failed"
        rows = {row["policyId"]: row for row in group["policyReports"]}
        assert rows["p-1"]["status"] == "completed"  # a finished policy keeps its result
        assert rows["p-2"]["status"] == "failed"
        assert rows["p-2"]["questions"] == []
        assert rows["p-2"]["outcome"] != "waiting"


async def test_waiting_past_its_deadline_is_failed(store):
    group_id = await _durable_check(store, "waiting_for_user", expires_in=-timedelta(minutes=1))

    group = await get_report_group(USER, group_id)
    assert group["status"] == "failed"


async def test_live_check_waiting_for_an_answer_is_unchanged(store):
    group_id = await _durable_check(store, "waiting_for_user")

    group = await get_report_group(USER, group_id)
    assert group["status"] == "waiting_for_user"
    assert {row["status"] for row in group["policyReports"]} == {"completed", "waiting_for_user"}
