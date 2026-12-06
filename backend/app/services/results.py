"""에이전트가 보낸 검사 결과 저장. 실제 수행되지 않은 단계는 not_run으로만 기록된다."""
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import (CrashLog, Customer, Device, PerformanceMetric, Product, TestJob, TestPlan, TestResult)
from . import analysis
from .notifications import notify, notify_staff

VALID_STEP = {"passed", "failed", "not_run", "skipped"}


def _ts(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(3600, 60 * 2 ** max(0, attempts - 1)))


# 에이전트가 Play 스토어 반영 지연(테스터 옵트인 직후 앱이 아직 보이지 않음)을 이 표식으로 알린다.
# 일반 실패는 60초·120초…로 재시도하지만, 스토어 반영은 수십 분이 걸릴 수 있어 10분 간격·여유 있는 횟수로 다시 시도한다.
STORE_DELAY_MARKER = "STORE_NOT_READY"
STORE_DELAY_WAIT = timedelta(minutes=10)
STORE_DELAY_MAX_ATTEMPTS = 6


def is_store_delay(reason: str) -> bool:
    return STORE_DELAY_MARKER in (reason or "")


def retry_delay(reason: str, attempts: int) -> timedelta:
    """실패 사유에 따른 재시도 대기 시간."""
    return STORE_DELAY_WAIT if is_store_delay(reason) else backoff(attempts)


def retry_limit(reason: str, max_attempts: int) -> int:
    """스토어 반영 지연은 기본 최대 횟수보다 더 기다려 준다(설정값이 더 크면 설정을 따른다)."""
    return max(int(max_attempts or 0), STORE_DELAY_MAX_ATTEMPTS) if is_store_delay(reason) else int(max_attempts or 0)


def retry_or_fail(db: Session, job: TestJob, reason: str, final_status: str = "failed") -> None:
    """실패 작업 재시도(지수 백오프). 최대 횟수 초과 시 오류 결과를 남긴다(성공으로 기록하지 않음)."""
    job.lease_token, job.lease_expires_at, job.error = None, None, reason[:2000]
    if job.attempts < retry_limit(reason, job.max_attempts):
        delay = retry_delay(reason, job.attempts)
        job.status, job.next_attempt_at, job.progress = "queued", utcnow() + delay, 0
        if is_store_delay(reason) and job.attempts <= 1:
            # 스토어 반영 대기는 나중에 스스로 풀리는 경우가 많지만, 계속 막히면 사람이 봐야 하므로 첫 회에만 알린다.
            plan = db.get(TestPlan, job.plan_id)
            app_name = plan.app.name if plan and plan.app else ""
            notify_staff(db, "store_install_delay",
                         {"app": app_name, "reason": reason[:200], "wait": int(delay.total_seconds() // 60)},
                         f"/admin/plans/{job.plan_id}")
        return
    job.status, job.finished_at = final_status, utcnow()
    plan = db.get(TestPlan, job.plan_id)
    if not db.scalar(select(TestResult.id).where(TestResult.job_id == job.id)):
        db.add(TestResult(job_id=job.id, plan_id=job.plan_id, device_id=job.device_id,
                          app_version_id=job.app_version_id, customer_id=plan.customer_id, status="error",
                          steps=[], summary={"reason": reason[:500], "final_status": final_status,
                                             "note": "검사가 수행되지 못했습니다."},
                          started_at=job.started_at, finished_at=utcnow(), is_mock=job.is_mock))
    owner = db.get(Customer, plan.customer_id).user_id
    notify(db, owner, "test_error", {"app": plan.app.name, "reason": reason[:200]}, f"/dashboard/orders/{plan.order_id}")


def installed_devices(db: Session, plan: TestPlan) -> int:
    """앱 실행이 확인된(=설치된) 기기 수."""
    db.flush()
    rows = db.execute(select(TestResult.device_id, TestResult.steps).where(TestResult.plan_id == plan.id)).all()
    return len({d for d, steps in rows if any(s.get("key") == "launch" and s.get("status") == "passed" for s in steps or [])})


def update_count(db: Session, plan: TestPlan) -> int:
    """테스트 시작 후 14일 안에 검사 기기에서 확인된 앱 업데이트 횟수(설치 버전이 바뀐 횟수)."""
    rows = db.scalars(select(TestResult.summary).where(TestResult.plan_id == plan.id,
                                                       TestResult.created_at <= plan.start_at + timedelta(days=14))).all()
    versions = {(s or {}).get("installed_version") for s in rows} - {None, ""}
    return max(0, len(versions) - 1)


def start_period_if_ready(db: Session, plan: TestPlan) -> None:
    """12대(상품 기기 수가 더 적으면 그 수) 이상 설치되면 그 시점부터 검사 기간을 계산한다."""
    if plan.period_started:
        return
    # 여러 기기의 결과가 동시에 들어오므로 계획 행을 잠근 뒤 센다(잠금 대기 후에는 먼저 끝난 결과가 보인다).
    db.flush()
    db.execute(select(TestPlan.id).where(TestPlan.id == plan.id).with_for_update(key_share=True))  # FOR NO KEY UPDATE: FK 잠금과 충돌하지 않음
    db.refresh(plan)
    if plan.period_started:
        return
    if installed_devices(db, plan) >= min(12, plan.device_count):
        now = utcnow()
        duration = plan.end_at - plan.start_at
        plan.start_at, plan.end_at, plan.period_started = now, now + duration, True


def ingest(db: Session, job: TestJob, body: dict) -> TestResult:
    existing = db.scalar(select(TestResult).where(TestResult.job_id == job.id))
    if existing:
        return existing  # 멱등: 재전송된 결과
    if job.status not in ("leased", "running"):
        raise HTTPException(409, "결과를 받을 수 없는 작업 상태입니다.")
    status = body.get("status")
    if status not in ("passed", "failed"):
        raise HTTPException(400, "status는 passed 또는 failed여야 합니다.")
    steps = []
    for s in body.get("steps") or []:
        st = s.get("status")
        if st not in VALID_STEP:
            raise HTTPException(400, f"잘못된 단계 상태: {st}")
        steps.append({"key": str(s.get("key", ""))[:60], "name": str(s.get("name", ""))[:160], "status": st,
                      "expected": str(s.get("expected", ""))[:500], "actual": str(s.get("actual", ""))[:500],
                      "duration_ms": int(s.get("duration_ms") or 0), "detail": str(s.get("detail", ""))[:2000]})
    if not steps:
        raise HTTPException(400, "검사 단계 결과가 없습니다.")
    if status == "passed" and any(s["status"] == "failed" for s in steps):
        raise HTTPException(400, "실패한 단계가 있는 결과를 성공으로 기록할 수 없습니다.")
    if status == "passed" and not any(s["status"] == "passed" for s in steps):
        raise HTTPException(400, "수행된 단계가 없는 결과를 성공으로 기록할 수 없습니다.")
    plan = db.get(TestPlan, job.plan_id)
    issues = body.get("issues") or []
    result = TestResult(job_id=job.id, plan_id=plan.id, device_id=job.device_id, app_version_id=job.app_version_id,
                        customer_id=plan.customer_id, status=status, steps=steps, summary=body.get("summary") or {},
                        device_info=body.get("device_info") or {}, started_at=_ts(body.get("started_at")) or job.started_at,
                        finished_at=_ts(body.get("finished_at")) or utcnow(), duration_ms=int(body.get("duration_ms") or 0),
                        crash_count=sum(1 for i in issues if i.get("kind") == "crash"),
                        anr_count=sum(1 for i in issues if i.get("kind") == "anr"), is_mock=job.is_mock)
    db.add(result)
    db.flush()
    for m in body.get("metrics") or []:
        try:
            db.add(PerformanceMetric(result_id=result.id, plan_id=plan.id, device_id=job.device_id,
                                     metric=str(m["metric"])[:40], value=float(m["value"]), unit=str(m.get("unit", ""))[:20]))
        except (KeyError, TypeError, ValueError):
            continue
    use_ai = bool((plan.order.product_snapshot or {}).get("ai_analysis"))
    owner = db.get(Customer, plan.customer_id).user_id
    for issue in issues[:50]:
        kind = issue.get("kind") if issue.get("kind") in ("crash", "anr", "logcat_error") else "logcat_error"
        title, detail = str(issue.get("title", ""))[:300], str(issue.get("detail", ""))[:20000]
        sig = analysis.signature_of(kind, title, detail)
        rule = analysis.analyze_rule(kind, title, detail)
        known = db.scalar(select(CrashLog.id).where(CrashLog.plan_id == plan.id, CrashLog.signature == sig).limit(1))
        ai = analysis.analyze_ai(db, kind, title, detail) if use_ai and not known and kind != "logcat_error" else None
        db.add(CrashLog(result_id=result.id, plan_id=plan.id, device_id=job.device_id, customer_id=plan.customer_id,
                        app_version_id=job.app_version_id, kind=kind, signature=sig, title=title, detail=detail,
                        severity=rule["severity"], category=rule["category"],
                        analysis={"rule": rule, "ai": ai}, analysis_source="ai" if ai and not ai.get("error") else "rule",
                        is_mock=job.is_mock))
        if not known and kind in ("crash", "anr"):
            notify(db, owner, "crash_found", {"app": plan.app.name, "kind": "크래시" if kind == "crash" else "ANR",
                                              "title": title[:120]}, f"/dashboard/orders/{plan.order_id}")
    start_period_if_ready(db, plan)
    job.status, job.finished_at, job.progress = "succeeded", utcnow(), 100
    job.lease_token, job.lease_expires_at, job.error = None, None, ""
    device = db.get(Device, job.device_id)
    device.last_test_at = utcnow()
    return result
