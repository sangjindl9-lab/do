"""실기기 연동 보완(P0-1·P0-2/P0-3·P1) 검증.

가짜 adb(tests/fakeadb/adb)로 실제 AdbProvider·run_job·run_scenario 코드를 그대로 실행한다.
- P0-1 화면 꺼짐·잠금 방지(stayon/wakeup/dismiss-keyguard, 종료 시 원복)
- P0-2/P0-3 Play 스토어 반영 지연 재시도와 서버의 지연 재시도 정책
- P1 다중 기기 스캔 병렬·캐시, 한글 입력 누락 방지, 권한(커스텀 권한) 파싱
"""
import json
import os
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from gat_engine import run_job, run_scenario
from gat_engine.provider import DeviceInfo
from gat_engine.providers import AdbProvider
from gat_engine.runner import JobError

SERIAL = "R58M12345AB"
PKG = "com.example.testapp"
CHECKS = ["install", "launch", "cold_start", "display", "orientation", "restart", "background",
          "permissions", "cpu", "memory", "storage", "temperature", "crash", "anr", "logcat"]
FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakeadb", "adb")


@pytest.fixture()
def adb(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    log = tmp_path / "adb.log"
    monkeypatch.setenv("FAKE_ADB_STATE", str(state))
    monkeypatch.setenv("FAKE_ADB_LOG", str(log))
    monkeypatch.delenv("FAKE_ADB_STORE_DELAY", raising=False)
    monkeypatch.delenv("FAKE_ADB_NO_CLIPBOARD", raising=False)
    os.chmod(FAKE, 0o755)
    provider = AdbProvider(adb_path=FAKE)
    return SimpleNamespace(provider=provider, state=str(state), log=str(log), serial=SERIAL)


def seed(state, name, value):
    with open(os.path.join(state, name), "w", encoding="utf-8") as fh:
        json.dump(value, fh, ensure_ascii=False)


def make_apk(tmp_path, name="com.example.testapp-1.2.3.apk"):
    path = tmp_path / name
    path.write_bytes(b"PK\x03\x04")
    return str(path)


def adb_log(adb):
    if not os.path.exists(adb.log):
        return ""
    with open(adb.log, encoding="utf-8") as fh:
        return fh.read()


# ---------------------------------------------------------------- P0-1 화면 꺼짐·잠금
def test_job_wakes_screen_and_restores_power_setting(adb, tmp_path):
    """작업 시작 시 화면을 깨우고 잠금을 풀며, 작업이 끝나면 stayon 을 원복한다."""
    apk = make_apk(tmp_path)
    res = run_job(adb.provider, adb.serial,
                  {"package": PKG, "version_name": "1.2.3", "apk": {"file_id": 1}, "checks": CHECKS, "scenario": None},
                  apk_path=apk, sleep=lambda s: None, settle=0)
    assert res["status"] == "passed", res["steps"]
    log = adb_log(adb)
    assert "svc power stayon usb true" in log
    assert "input keyevent KEYCODE_WAKEUP" in log
    assert "wm dismiss-keyguard" in log
    assert "svc power stayon false" in log
    assert res["summary"]["screen"]["stayon"] is True
    assert res["summary"]["screen"]["awake"] is True
    assert res["summary"]["screen"]["keyguard"] == "dismissed"


def test_power_setting_restored_when_install_fails(adb, tmp_path, monkeypatch):
    """설치가 실패해 결과가 failed 로 남아도 화면 유지 설정은 finally 에서 원복된다."""
    monkeypatch.setattr(adb.provider, "install", lambda serial, path: (False, "INSTALL_FAILED_INSUFFICIENT_STORAGE"))
    res = run_job(adb.provider, adb.serial, {"package": PKG, "checks": ["install"], "scenario": None},
                  apk_path=make_apk(tmp_path), sleep=lambda s: None, settle=0)
    assert res["status"] == "failed"
    log = adb_log(adb)
    assert "svc power stayon usb true" in log and "svc power stayon false" in log
    assert res["summary"]["screen"]["stayon"] is True


# ---------------------------------------------------------------- P0-3 Play 스토어 반영 지연
def test_play_install_retries_until_store_reflects(adb, monkeypatch):
    """옵트인 직후 스토어에 앱이 아직 안 보여도, 다시 열어 설치를 마친다."""
    monkeypatch.setenv("FAKE_ADB_STORE_DELAY", "1")   # 첫 스토어 열기에서는 '앱을 찾을 수 없음'
    res = run_job(adb.provider, adb.serial,
                  {"package": PKG, "version_name": None, "apk": None,
                   "checks": ["install", "launch", "display", "crash"], "scenario": None},
                  apk_path=None, sleep=lambda s: None, settle=0)
    assert res["status"] == "passed", res["steps"]
    install = next(s for s in res["steps"] if s["key"] == "install")
    assert install["status"] == "passed" and "Play 스토어" in install["name"]
    log = adb_log(adb)
    assert log.count("market://details?id=") >= 2                     # 스토어를 다시 열어 재확인
    assert "-p com.android.vending" in log                             # 스토어 앱을 -p 로 지정해 실행
    assert res["summary"]["installed_version"] == "1.4.0"


def test_play_install_marks_store_delay_as_retryable(adb, monkeypatch):
    """스토어가 끝내 반영되지 않으면 '실패 결과'로 마감하지 않고 STORE_NOT_READY 재시도 신호를 보낸다."""
    monkeypatch.setenv("FAKE_ADB_STORE_DELAY", "99")
    with pytest.raises(JobError) as exc:
        run_job(adb.provider, adb.serial,
                {"package": PKG, "version_name": None, "apk": None, "checks": ["install", "launch"], "scenario": None},
                apk_path=None, sleep=lambda s: None, settle=0)
    assert exc.value.retryable is True
    assert AdbProvider.STORE_NOT_READY in str(exc.value)
    assert "테스터" in str(exc.value)
    assert "svc power stayon false" in adb_log(adb)                    # 실패 경로에서도 원복


def test_store_delay_retry_policy_is_slower_than_normal_failure():
    """서버는 스토어 반영 대기(STORE_NOT_READY)를 10분 간격·최대 6회로, 일반 실패는 60초부터 재시도한다."""
    from app.services.results import backoff, is_store_delay, retry_delay, retry_limit
    reason = "STORE_NOT_READY: 스토어에 앱이 아직 보이지 않음(테스터 등록·반영 대기)"
    assert is_store_delay(reason) and not is_store_delay("기기 제어 오류: device offline")
    assert retry_delay(reason, 1) == timedelta(minutes=10)
    assert retry_delay("기기 제어 오류", 1) == backoff(1) == timedelta(seconds=60)
    assert retry_limit(reason, 3) == 6
    assert retry_limit("기기 제어 오류", 3) == 3


def test_store_delay_failure_requeues_with_ten_minutes_and_notifies_staff(client, admin, customer, mock_pg, farm, db):
    """Play 스토어만 배포한 앱: 반영 지연으로 실패하면 작업이 10분 뒤로 다시 대기하고 관리자에게 알림이 간다."""
    import uuid
    from sqlalchemy import select
    from app.db import utcnow
    from app.models import TestJob, TestPlan
    from app.services import scheduler
    from gat_engine.providers import MockProvider

    app = client.post("/api/apps", headers=customer.h,
                      json={"package_name": f"com.storedelay.a{uuid.uuid4().hex[:8]}", "name": "스토어앱",
                            "ownership_confirmed": True}).json()
    pkg = app["package_name"]
    order = customer.order(app, app["versions"][0])
    assert customer.pay(order)[0].status_code == 200
    plan = db.scalar(select(TestPlan).where(TestPlan.order_id == order["id"]))
    MockProvider.store_version[pkg] = "1.0.0"
    bad = farm.provider.serials[0]
    farm.provider.faults[bad] = "store_delay"
    assert client.post(f"/api/plans/{plan.id}/install-request", headers=customer.h).json()["jobs_created"] == 5
    farm.cycle()
    db.expire_all()
    job = db.scalar(select(TestJob).where(TestJob.plan_id == plan.id).where(TestJob.device.has(serial=bad)))
    assert job.status == "queued" and job.attempts == 1
    assert "STORE_NOT_READY" in job.error
    delay = job.next_attempt_at - utcnow()
    assert timedelta(minutes=9) < delay <= timedelta(minutes=10, seconds=30)   # 일반 60초가 아니라 10분
    events = [n["event"] for n in client.get("/api/notifications", headers=admin).json()["items"]]
    assert "store_install_delay" in events                                     # 관리자에게 즉시 알림
    # 스토어에 앱이 반영된 뒤(재시도 시각 도달) 성공한다
    farm.provider.faults.pop(bad, None)
    job.next_attempt_at = utcnow() - timedelta(seconds=1)
    db.commit()
    farm.cycle()
    db.refresh(job)
    assert job.status == "succeeded"
    client.post(f"/api/admin/plans/{plan.id}/cancel", headers=admin)
    MockProvider.store_version.clear()


# ---------------------------------------------------------------- P1 한글 입력
def test_korean_input_uses_clipboard_and_is_verified(adb):
    seed(adb.state, "installed", {PKG: "1.2.3"})
    adb.provider.launch(SERIAL, PKG)
    steps = [{"name": "닉네임 입력", "action": "input", "selector": {"resource_id": f"{PKG}:id/input"},
              "text": "홍길동 test", "timeout": 2}]
    res = run_scenario(adb.provider, SERIAL, PKG, steps, sleep=lambda s: None)
    assert res[0]["status"] == "passed", res
    assert "클립보드" in res[0]["actual"]
    assert "clipboard set text 홍길동 test" in adb_log(adb)


def test_non_ascii_input_without_clipboard_fails_loudly(adb, monkeypatch):
    """클립보드 입력도 지원되지 않는 기기에서는 '입력 완료'로 통과시키지 않고 누락 문자를 알린다."""
    monkeypatch.setenv("FAKE_ADB_NO_CLIPBOARD", "1")
    seed(adb.state, "installed", {PKG: "1.2.3"})
    adb.provider.launch(SERIAL, PKG)
    steps = [{"name": "닉네임 입력", "action": "input", "selector": {"resource_id": f"{PKG}:id/input"},
              "text": "홍길동", "timeout": 2}]
    res = run_scenario(adb.provider, SERIAL, PKG, steps, sleep=lambda s: None)
    assert res[0]["status"] == "failed"
    assert "입력하지 못한 문자" in res[0]["actual"] and "홍길동" in res[0]["actual"]


def test_ascii_input_still_goes_through_input_text(adb):
    seed(adb.state, "installed", {PKG: "1.2.3"})
    adb.provider.launch(SERIAL, PKG)
    steps = [{"name": "이메일", "action": "input", "selector": {"resource_id": f"{PKG}:id/input"},
              "text": "tester@example.com", "timeout": 2}]
    res = run_scenario(adb.provider, SERIAL, PKG, steps, sleep=lambda s: None)
    assert res[0]["status"] == "passed" and res[0]["actual"] == "입력 완료"
    assert "input text tester@example.com" in adb_log(adb)


# ---------------------------------------------------------------- P1 권한 파싱
def test_permissions_include_app_defined_custom_permission(adb):
    seed(adb.state, "installed", {PKG: "1.2.3"})
    perms = adb.provider.permissions(SERIAL, PKG)
    assert "android.permission.INTERNET" in perms["requested"]
    assert "android.permission.CAMERA" in perms["granted"]
    assert "com.example.testapp.permission.WRITE_DATA" in perms["requested"]
    assert "com.example.testapp.permission.WRITE_DATA" in perms["custom"]
    assert "android.permission.POST_NOTIFICATIONS" in perms["requested"]     # runtime permissions 블록
    assert "android.permission.POST_NOTIFICATIONS" not in perms["granted"]   # granted=false


# ---------------------------------------------------------------- P1 다중 기기 스캔
class SlowProvider:
    """기기 정보 수집이 느린 16대 팜. 병렬 처리·캐시를 확인하기 위한 스텁."""
    name = "stub"

    def __init__(self, count=16, delay=0.1):
        self.serials = [f"DEV{i:02d}" for i in range(count)]
        self.delay = delay
        self.list_calls = 0
        self.describe_calls = 0

    def list_serials(self):
        self.list_calls += 1
        return {s: "device" for s in self.serials}

    def describe(self, serial, packages):
        self.describe_calls += 1
        time.sleep(self.delay)
        return DeviceInfo(serial=serial, state="device", model="stub")

    def restart_server(self):
        pass


def make_agent(tmp_path, provider, **cfg):
    from gat_agent.config import load
    from gat_agent.core import Agent
    config = load(str(tmp_path / "agent-home"))
    config.max_parallel = 20
    for k, v in cfg.items():
        setattr(config, k, v)
    return Agent(config, client=object(), provider=provider, sleep=lambda s: None, settle=0)


def test_scan_16_devices_is_parallel_and_cached(tmp_path):
    provider = SlowProvider(count=16, delay=0.1)
    agent = make_agent(tmp_path, provider, scan_sec=60)
    t0 = time.monotonic()
    first = agent.scan_devices()
    elapsed = time.monotonic() - t0
    assert len(first) == 16 and provider.describe_calls == 16
    assert elapsed < 16 * 0.1 / 2            # 순차(1.6초)가 아니라 병렬로 끝난다
    # 스캔 주기 안에서는 상세 정보를 다시 조회하지 않는다(15초 하트비트마다 전체 재조회 금지).
    # 연결 상태(adb devices)만 매번 새로 읽는다.
    second = agent.scan_devices()
    assert second == first
    assert provider.describe_calls == 16 and provider.list_calls == 2
    # 주기가 지나면 새로 조회한다
    agent.dev_cache.clear()
    agent.scan_devices()
    assert provider.describe_calls == 32


def test_scan_does_not_block_when_previous_scan_runs(tmp_path):
    """앞선 스캔이 오래 걸려도 하트비트는 기다리지 않고 마지막 목록을 쓴다."""
    import threading
    provider = SlowProvider(count=8, delay=0.3)
    agent = make_agent(tmp_path, provider, scan_sec=0)
    t = threading.Thread(target=agent.scan_devices)
    t.start()
    time.sleep(0.05)
    t0 = time.monotonic()
    out = agent.scan_devices()
    assert time.monotonic() - t0 < 0.2 and out == agent.devices
    t.join()


def test_heartbeat_uses_cached_scan(tmp_path, monkeypatch):
    """하트비트는 캐시된 기기 목록을 보내고, 스캔 주기마다만 기기를 다시 읽는다."""
    provider = SlowProvider(count=4, delay=0.05)
    agent = make_agent(tmp_path, provider, scan_sec=60)
    sent = []

    class FakeApi:
        token = "t"

        def heartbeat(self, version, devices, running):
            sent.append(devices)
            return {"latest_version": "1.0.2", "commands": [], "cancel_jobs": []}

    agent.api = FakeApi()
    agent.heartbeat()
    agent.heartbeat()
    assert len(sent) == 2 and len(sent[0]) == 4
    assert provider.describe_calls == 4      # 두 번의 하트비트에 상세 정보 수집은 한 번
    assert provider.list_calls == 2          # 연결 상태는 매번 확인
