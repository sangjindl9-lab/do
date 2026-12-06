"""표준 ADB 기반 기기 제어. 제조사 전용 소프트웨어에 의존하지 않는다.
허용된 동작만 메서드로 제공하며 임의 셸 명령을 외부 입력으로 실행하지 않는다."""
import json
import os
import re
import shutil
import subprocess
import time

from ..provider import DeviceInfo, DeviceProvider, ProviderError

PKG_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")


class AdbProvider(DeviceProvider):
    name = "adb"

    # Play 스토어 반영 지연(테스터 옵트인 직후 앱이 아직 보이지 않는 상태)으로 설치를 마치지 못했을 때의 표식.
    # 서버는 이 표식이 붙은 실패를 일반 실패보다 오래 기다렸다가 다시 시도한다(backend/app/services/results.py).
    STORE_NOT_READY = "STORE_NOT_READY"
    STORE_READY_WAIT_SEC = 20        # 같은 작업 안에서 스토어를 다시 여는 간격(시도할수록 늘어난다)
    VERSION_CACHE_TTL_SEC = 300      # 설치 버전 조회 캐시(기기 스캔 때 dumpsys package 반복 호출을 줄인다)
    KEYCODES = {"HOME": "KEYCODE_HOME", "BACK": "KEYCODE_BACK", "WAKEUP": "KEYCODE_WAKEUP",
                "MENU": "KEYCODE_MENU", "PASTE": "KEYCODE_PASTE"}

    def __init__(self, adb_path: str = "", timeout: int = 60):
        self.adb = adb_path or shutil.which("adb") or "adb"
        self.timeout = timeout
        self._static: dict[str, dict] = {}
        self._ver_cache: dict[tuple[str, str], tuple[str | None, float]] = {}
        self._ver_ttl = self.VERSION_CACHE_TTL_SEC

    # ----- 저수준 -----
    def _run(self, args: list[str], timeout: int | None = None, binary: bool = False):
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run([self.adb, *args], capture_output=True, timeout=timeout or self.timeout, creationflags=flags)
        except FileNotFoundError as exc:
            raise ProviderError("adb 실행 파일을 찾을 수 없습니다. platform-tools 경로를 설정해 주세요.") from exc
        except subprocess.TimeoutExpired as exc:
            raise ProviderError(f"adb 시간 초과: {' '.join(args[:4])}") from exc
        if binary:
            if proc.returncode != 0:
                raise ProviderError(proc.stderr.decode("utf-8", "replace").strip()[:300])
            return proc.stdout
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        if proc.returncode != 0 and ("device offline" in err or "not found" in err or "unauthorized" in err or "no devices" in err):
            raise ProviderError(err.strip()[:300])
        return out + (("\n" + err) if err and proc.returncode != 0 else "")

    def _sh(self, serial: str, *cmd: str, timeout: int | None = None) -> str:
        return self._run(["-s", serial, "shell", *cmd], timeout)

    @staticmethod
    def _pkg(package: str) -> str:
        if not PKG_RE.match(package):
            raise ProviderError("잘못된 패키지명")
        return package

    # ----- 검색 / 정보 -----
    def list_serials(self) -> dict[str, str]:
        out = self._run(["devices"], 20)
        result = {}
        for line in out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2:
                result[parts[0]] = parts[1] if parts[1] in ("device", "unauthorized", "offline") else "offline"
        return result

    def _prop(self, serial: str, name: str) -> str:
        return self._sh(serial, "getprop", name).strip()

    def describe(self, serial: str, packages: list[str]) -> DeviceInfo:
        state = self.list_serials().get(serial, "offline")
        info = DeviceInfo(serial=serial, state=state)
        if state != "device":
            return info
        static = self._static.get(serial)
        if static is None:
            mem = re.search(r"MemTotal:\s+(\d+)", self._sh(serial, "cat", "/proc/meminfo"))
            size = re.search(r"(\d+x\d+)", self._sh(serial, "wm", "size"))
            static = {"manufacturer": self._prop(serial, "ro.product.manufacturer"), "model": self._prop(serial, "ro.product.model"),
                      "android_version": self._prop(serial, "ro.build.version.release"),
                      "sdk": int(self._prop(serial, "ro.build.version.sdk") or 0),
                      "cpu": self._prop(serial, "ro.soc.model") or self._prop(serial, "ro.board.platform") or self._prop(serial, "ro.product.cpu.abi"),
                      "ram_mb": int(mem.group(1)) // 1024 if mem else 0, "resolution": size.group(1) if size else ""}
            self._static[serial] = static
        for k, v in static.items():
            setattr(info, k, v)
        df = self._sh(serial, "df", "-k", "/data").splitlines()
        if len(df) >= 2:
            cols = df[-1].split()
            try:
                info.storage_total_mb, info.storage_free_mb = int(cols[1]) // 1024, int(cols[3]) // 1024
            except (IndexError, ValueError):
                pass
        battery = self._sh(serial, "dumpsys", "battery")
        level, temp = re.search(r"level:\s*(\d+)", battery), re.search(r"temperature:\s*(\d+)", battery)
        info.battery = int(level.group(1)) if level else 0
        info.temperature = int(temp.group(1)) / 10 if temp else 0.0
        conn = self._sh(serial, "dumpsys", "connectivity")
        info.network = "wifi" if re.search(r"NetworkAgentInfo.*WIFI.*CONNECTED|type: WIFI.*state: CONNECTED", conn) else \
            ("ethernet" if "ETHERNET" in conn and "CONNECTED" in conn else ("mobile" if "MOBILE" in conn and "CONNECTED" in conn else "none"))
        for pkg in packages[:30]:
            ver = self.installed_version(serial, pkg)
            if ver:
                info.installed[pkg] = ver
        return info

    # ----- 앱 -----
    def install(self, serial, apk_path):
        out = self._run(["-s", serial, "install", "-r", "-g", apk_path], 600)
        self.invalidate_cache(serial=serial)
        if "Success" in out:
            return True, "설치 성공"
        code = re.search(r"(INSTALL_[A-Z_]+)[^\n]*", out)
        return False, (code.group(0) if code else out.strip())[:400]

    def _open_store(self, serial, package) -> str:
        """Play 스토어의 앱 상세 화면을 연다. market:// 를 열 수 없는 기기는 웹 주소로 대체한다.
        스토어 패키지는 -p 로 지정한다(맨 뒤에 붙이면 am 이 인자로 해석하지 않는 기기가 있다)."""
        out = self._sh(serial, "am", "start", "-a", "android.intent.action.VIEW",
                       "-d", f"market://details?id={package}", "-p", "com.android.vending")
        if re.search(r"Error|does not exist|No Activity found|Unable to find", out):
            out = self._sh(serial, "am", "start", "-a", "android.intent.action.VIEW",
                           "-d", f"https://play.google.com/store/apps/details?id={package}", "-p", "com.android.vending")
        return out

    def _play_install_once(self, serial, package, timeout: int, sleep) -> tuple[bool, str]:
        """스토어를 한 번 열어 설치를 시도한다. 실패 사유는 STORE_NOT_READY 표식으로 구분한다."""
        opened = self._open_store(serial, package)
        if re.search(r"Error|does not exist|No Activity found|Unable to find", opened):
            # 스토어 앱이 없거나 계정이 없는 기기: 몇 번을 다시 열어도 달라지지 않으므로 바로 실패로 알린다.
            return False, "기기에서 Play 스토어를 열지 못했습니다(스토어 앱 미설치·계정 로그인 확인 필요)"
        deadline, tapped, not_found = time.monotonic() + timeout, False, 0
        while time.monotonic() < deadline:
            if self.installed_version(serial, package, fresh=True):
                self.key(serial, "HOME")
                return True, "Play 스토어에서 설치됨"
            xml = self.dump_ui(serial)
            if not tapped:
                m = re.search(r'(?:text|content-desc)="(?:설치|Install|업데이트|Update)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
                if m:
                    x1, y1, x2, y2 = map(int, m.groups())
                    self.tap(serial, (x1 + x2) // 2, (y1 + y2) // 2)
                    tapped = True
                elif re.search(r"찾을 수 없|not found|isn't available|사용할 수 없", xml):
                    not_found += 1
                    if not_found >= 2:   # 화면이 아직 그려지는 중인 한 번의 오탐은 넘긴다
                        self.key(serial, "HOME")
                        return False, f"{self.STORE_NOT_READY}: 스토어에 앱이 아직 보이지 않음(테스터 등록·반영 대기)"
            sleep(3)
        self.key(serial, "HOME")
        if tapped:
            return False, f"{self.STORE_NOT_READY}: 설치가 시간 안에 끝나지 않음"
        return False, f"{self.STORE_NOT_READY}: 설치 버튼을 찾지 못함(스토어 반영·테스터 참여 확인 필요)"

    def play_install(self, serial, package, timeout: int = 240, attempts: int = 3, sleep=None) -> tuple[bool, str]:
        """Play 스토어 앱 상세 화면을 열어 '설치' 버튼을 누르고 설치 완료를 기다린다.
        기기 계정이 해당 앱의 테스터로 등록·참여되어 있어야 비공개 트랙 앱이 보인다.
        옵트인 직후에는 스토어에 앱이 아직 반영되지 않아 첫 시도가 실패할 수 있으므로
        간격을 늘려 가며 다시 열어 본다(그래도 안 되면 서버가 표식을 보고 더 늦게 재시도한다)."""
        sleep = sleep or time.sleep
        self._pkg(package)
        attempts = max(1, int(attempts))
        last = ""
        for attempt in range(1, attempts + 1):
            ok, msg = self._play_install_once(serial, package, timeout, sleep)
            if ok:
                self.invalidate_cache(serial=serial, package=package)
                return True, msg
            last = msg
            if not msg.startswith(self.STORE_NOT_READY):
                return False, msg
            if attempt < attempts:
                self.key(serial, "HOME")
                sleep(self.STORE_READY_WAIT_SEC * attempt)   # 20초 → 40초: 스토어가 새로 고칠 시간을 준다
        return False, f"{last} (스토어 재확인 {attempts}회)"

    _BTN = r'(?:text|content-desc)="(?:%s)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"'

    def _tap_button(self, serial, labels: str) -> bool:
        m = re.search(self._BTN % labels, self.dump_ui(serial))
        if not m:
            return False
        x1, y1, x2, y2 = map(int, m.groups())
        self.tap(serial, (x1 + x2) // 2, (y1 + y2) // 2)
        return True

    def play_optin(self, serial, package, sleep=None):
        """참여 링크(play.google.com/apps/testing/<패키지>)를 브라우저로 열어 '테스터 되기'를 누른다."""
        sleep = sleep or time.sleep
        self._pkg(package)
        self._sh(serial, "am", "start", "-a", "android.intent.action.VIEW", "-d", f"https://play.google.com/apps/testing/{package}")
        joined = False
        for _ in range(8):
            sleep(3)
            xml = self.dump_ui(serial)
            if re.search(r"테스터입니다|You are a tester|테스터가 되셨습니다", xml):
                joined = True
                break
            self._tap_button(serial, "테스터 되기|테스터로 참여|Become a tester|BECOME A TESTER")
        self.key(serial, "HOME")
        return joined, "테스트 참여 확인" if joined else "테스트 참여 화면을 확인하지 못함(계정이 테스터 목록에 없거나 로그인이 필요함)"

    def play_update(self, serial, package, timeout: int = 240, sleep=None):
        sleep = sleep or time.sleep
        self._pkg(package)
        before = self.installed_version(serial, package, fresh=True)
        self._open_store(serial, package)
        sleep(4)
        if not self._tap_button(serial, "업데이트|Update"):
            self.key(serial, "HOME")
            return False, f"새 버전 없음 (설치 버전 {before})"
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sleep(5)
            now = self.installed_version(serial, package, fresh=True)
            if now and now != before:
                self.invalidate_cache(serial=serial, package=package)
                self.key(serial, "HOME")
                return True, f"{before} → {now} 업데이트"
        self.key(serial, "HOME")
        return False, "업데이트 시간 초과"

    def uninstall(self, serial, package):
        out = self._run(["-s", serial, "uninstall", self._pkg(package)], 120)
        self.invalidate_cache(serial=serial, package=package)
        return "Success" in out, out.strip()[:300]

    def installed_version(self, serial, package, fresh: bool = False):
        """설치 버전. 기기 스캔이 15초마다 dumpsys package를 반복 호출하지 않도록 짧게 캐시한다.
        설치 직후 확인처럼 지금 값이 꼭 필요하면 fresh=True로 캐시를 건너뛴다."""
        package = self._pkg(package)
        key, now = (serial, package), time.monotonic()
        if not fresh:
            hit = self._ver_cache.get(key)
            if hit and now - hit[1] < self._ver_ttl:
                return hit[0]
        out = self._sh(serial, "dumpsys", "package", package)
        m = re.search(r"versionName=(\S+)", out)
        ver = m.group(1) if m else None
        self._ver_cache[key] = (ver, now)
        return ver

    def invalidate_cache(self, serial: str | None = None, package: str | None = None) -> None:
        """설치·삭제·업데이트 후 캐시된 버전 값을 지운다."""
        for key in list(self._ver_cache):
            if (serial is None or key[0] == serial) and (package is None or key[1] == package):
                self._ver_cache.pop(key, None)

    def _launcher(self, serial, package) -> str | None:
        out = self._sh(serial, "cmd", "package", "resolve-activity", "--brief", "-c", "android.intent.category.LAUNCHER", package)
        comp = [l.strip() for l in out.splitlines() if "/" in l and package in l]
        return comp[-1] if comp else None

    def launch(self, serial, package):
        comp = self._launcher(serial, self._pkg(package))
        if not comp:
            return {"ok": False, "total_ms": None, "message": "실행 가능한 런처 액티비티를 찾지 못함"}
        out = self._sh(serial, "am", "start", "-W", "-n", comp, timeout=90)
        total = re.search(r"TotalTime:\s*(\d+)", out)
        ok = "Error" not in out and ("Status: ok" in out or "Warning: Activity not started" in out or bool(total))
        return {"ok": ok, "total_ms": int(total.group(1)) if total and "LaunchState: COLD" in out else
                (int(total.group(1)) if total and "LaunchState" not in out else None),
                "message": "" if ok else out.strip()[-300:]}

    def stop(self, serial, package):
        self._sh(serial, "am", "force-stop", self._pkg(package))

    def foreground_package(self, serial):
        out = self._sh(serial, "dumpsys", "activity", "activities")
        m = re.search(r"(?:mResumedActivity|topResumedActivity|ResumedActivity)[^\n]*?\s([\w.]+)/", out)
        if m:
            return m.group(1)
        m = re.search(r"mCurrentFocus=Window\{[^}]*\s([\w.]+)/", self._sh(serial, "dumpsys", "window"))
        return m.group(1) if m else ""

    def pid_of(self, serial, package):
        out = self._sh(serial, "pidof", self._pkg(package)).strip()
        return int(out.split()[0]) if out and out.split()[0].isdigit() else None

    # ----- 화면 / 입력 -----
    def screenshot(self, serial):
        data = self._run(["-s", serial, "exec-out", "screencap", "-p"], 40, binary=True)
        if not data.startswith(b"\x89PNG"):
            raise ProviderError("스크린샷을 가져오지 못했습니다.")
        return data

    def dump_ui(self, serial):
        out = self._run(["-s", serial, "exec-out", "uiautomator", "dump", "/dev/tty"], 40)
        start, end = out.find("<?xml"), out.rfind("</hierarchy>")
        if start == -1 or end == -1:
            self._sh(serial, "uiautomator", "dump", "/sdcard/gat_ui.xml", timeout=40)
            out = self._sh(serial, "cat", "/sdcard/gat_ui.xml")
            start, end = out.find("<?xml"), out.rfind("</hierarchy>")
            if start == -1 or end == -1:
                return "<hierarchy/>"
        return out[start:end + len("</hierarchy>")]

    def tap(self, serial, x, y):
        self._sh(serial, "input", "tap", str(int(x)), str(int(y)))

    @staticmethod
    def _adb_safe_text(text: str) -> tuple[str, str]:
        """adb input text 로 보낼 수 있는 문자와 그럴 수 없는 문자를 나눈다.
        공백은 adb 규칙대로 %s 로 바꾸고, 한글·특수문자·이모지는 돌려준다."""
        sent, dropped = [], []
        for ch in str(text):
            if ch == " ":
                sent.append("%s")
            elif re.fullmatch(r"[A-Za-z0-9@._\-+]", ch):
                sent.append(ch)
            else:
                dropped.append(ch)
        return "".join(sent), "".join(dropped)

    def _paste_text(self, serial, text: str) -> bool:
        """클립보드에 넣고 붙여넣기 키를 보낸다(한글 등 비ASCII 입력 경로). 기기가 지원하지 않으면 False."""
        try:
            out = self._sh(serial, "cmd", "clipboard", "set", "text", str(text))
        except ProviderError:
            return False
        if re.search(r"Unknown command|Error:|Exception|not found|Inaccessible|does not exist", out, re.I):
            return False
        self._sh(serial, "input", "keyevent", self.KEYCODES["PASTE"])
        return True

    def input_text(self, serial, text) -> dict:
        """텍스트를 입력한다. ASCII는 input text로 보내고, 한글 등 비ASCII는 클립보드 붙여넣기로 시도한다.
        어떤 방법으로도 보낼 수 없는 문자는 dropped에 담아 돌려준다(조용히 사라지지 않게 한다).
        반환: {'ok': bool, 'sent': str, 'dropped': str, 'method': 'input_text'|'clipboard', 'message': str}"""
        raw = "" if text is None else str(text)
        safe, dropped = self._adb_safe_text(raw)
        if not raw:
            return {"ok": True, "sent": "", "dropped": "", "method": "input_text", "message": ""}
        if not dropped:
            self._sh(serial, "input", "text", safe)
            return {"ok": True, "sent": raw, "dropped": "", "method": "input_text", "message": ""}
        if self._paste_text(serial, raw):
            return {"ok": True, "sent": raw, "dropped": "", "method": "clipboard", "message": "클립보드로 붙여넣기"}
        if safe:
            self._sh(serial, "input", "text", safe)
        return {"ok": False, "sent": safe.replace("%s", " "), "dropped": dropped, "method": "input_text",
                "message": "한글·특수문자는 ADB input text로 입력할 수 없고, 클립보드 붙여넣기도 지원되지 않습니다."}

    def swipe(self, serial, direction):
        m = re.search(r"(\d+)x(\d+)", self._static.get(serial, {}).get("resolution", "") or self._sh(serial, "wm", "size"))
        w, h = (int(m.group(1)), int(m.group(2))) if m else (1080, 1920)
        cx, cy = w // 2, h // 2
        paths = {"down": (cx, int(h * .7), cx, int(h * .3)), "up": (cx, int(h * .3), cx, int(h * .7)),
                 "left": (int(w * .8), cy, int(w * .2), cy), "right": (int(w * .2), cy, int(w * .8), cy)}
        x1, y1, x2, y2 = paths.get(direction, paths["down"])
        self._sh(serial, "input", "swipe", str(x1), str(y1), str(x2), str(y2), "300")

    def key(self, serial, name):
        self._sh(serial, "input", "keyevent", self.KEYCODES[name])

    # ----- 화면 꺼짐·잠금 방지 -----
    def _screen_state(self, serial) -> dict:
        power = self._sh(serial, "dumpsys", "power")
        m = re.search(r"mWakefulness=(\w+)", power)
        awake = (m.group(1).lower() == "awake") if m else ("state=ON" in power)
        keyguard = "unknown"
        win = self._sh(serial, "dumpsys", "window")
        if (re.search(r"(mShowingLockscreen|mDreamingLockscreen|KeyguardShowing)=true", win)
                or re.search(r"(NotificationShade|com\.android\.systemui/StatusBar)", win)):
            keyguard = "locked"
        elif win.strip():
            keyguard = "dismissed"
        return {"awake": awake, "keyguard": keyguard}

    def keep_awake(self, serial) -> dict:
        """02:00 무인 실행에서 화면 꺼짐·잠금화면 때문에 스크린샷이 검게 나오고 input이 닿지 않는 것을 막는다.
        충전 중에는 화면이 꺼지지 않게 하고(stayon usb), 화면을 깨운 뒤 잠금화면을 내린다."""
        result = {"stayon": False, "awake": False, "keyguard": "unknown"}
        for cmd in (("svc", "power", "stayon", "usb", "true"),
                    ("input", "keyevent", self.KEYCODES["WAKEUP"]),
                    ("wm", "dismiss-keyguard")):
            try:
                self._sh(serial, *cmd)
                if cmd[0] == "svc":
                    result["stayon"] = True
            except ProviderError:
                continue
        try:
            state = {"awake": False, "keyguard": "unknown"}
            for _ in range(3):
                state = self._screen_state(serial)
                if state["awake"] and state["keyguard"] != "locked":
                    break
                time.sleep(0.5)   # 화면이 실제로 켜지는 데 잠깐 걸린다
        except ProviderError:
            state = {"awake": False, "keyguard": "unknown"}
        if not state["awake"] or state["keyguard"] == "locked":
            # 스와이프 잠금이 남아 있으면 한 번 더 풀어 본다
            try:
                m = re.search(r"(\d+)x(\d+)", self._static.get(serial, {}).get("resolution", "") or self._sh(serial, "wm", "size"))
                w, h = (int(m.group(1)), int(m.group(2))) if m else (1080, 1920)
                self._sh(serial, "input", "swipe", str(w // 2), str(int(h * 0.8)), str(w // 2), str(int(h * 0.2)), "200")
                self._sh(serial, "input", "keyevent", self.KEYCODES["MENU"])
                state = self._screen_state(serial)
            except ProviderError:
                pass
        result.update(state)
        return result

    def allow_sleep(self, serial) -> None:
        """작업이 끝나면 화면 유지 설정을 원래대로 돌린다."""
        self._sh(serial, "svc", "power", "stayon", "false")

    def set_rotation(self, serial, landscape):
        if landscape is None:
            self._sh(serial, "settings", "put", "system", "accelerometer_rotation", "1")
            return
        self._sh(serial, "settings", "put", "system", "accelerometer_rotation", "0")
        self._sh(serial, "settings", "put", "system", "user_rotation", "1" if landscape else "0")

    # ----- 로그 / 성능 -----
    def logcat_clear(self, serial):
        self._run(["-s", serial, "logcat", "-b", "main,crash,system", "-c"], 30)

    def logcat_dump(self, serial):
        return self._run(["-s", serial, "logcat", "-b", "main,crash,system", "-d", "-v", "threadtime", "*:W"], 60)[-400000:]

    def metrics(self, serial, package):
        self._pkg(package)
        out = {}
        mem = re.search(r"TOTAL(?: PSS)?:?\s+(\d+)", self._sh(serial, "dumpsys", "meminfo", package))
        if mem:
            out["memory_mb"] = int(mem.group(1)) / 1024
        for line in self._sh(serial, "dumpsys", "cpuinfo").splitlines():
            if package in line:
                m = re.search(r"([\d.]+)%", line)
                if m:
                    out["cpu_percent"] = float(m.group(1))
                    break
        disk = self._sh(serial, "dumpsys", "diskstats")
        try:
            names = json.loads(re.search(r"Package Names:\s*(\[.*?\])", disk).group(1))
            idx = names.index(package)
            total = 0
            for label in ("App Sizes", "App Data Sizes", "Cache Sizes"):
                arr = json.loads(re.search(label + r":\s*(\[.*?\])", disk).group(1))
                total += int(arr[idx])
            out["storage_mb"] = total / 1024 / 1024
        except (AttributeError, ValueError, IndexError):
            pass
        temp = re.search(r"temperature:\s*(\d+)", self._sh(serial, "dumpsys", "battery"))
        if temp:
            out["temperature_c"] = int(temp.group(1)) / 10
        return out

    _PERM_SECTION = re.compile(r"^\s{1,8}([A-Za-z][A-Za-z ]*permissions)\s*:\s*$", re.I)
    _PERM_LINE = re.compile(r"^\s+([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+)\s*(?::|$)")

    def permissions(self, serial, package):
        """선언·부여된 권한 목록. android.permission.* 뿐 아니라 앱이 정의한 커스텀 권한도 집계한다.
        기기(Android 버전)마다 dumpsys package 출력 형식이 달라 섹션을 따라가며 읽는다."""
        out = self._sh(serial, "dumpsys", "package", self._pkg(package))
        requested: set[str] = set()
        granted: set[str] = set()
        declared: set[str] = set()
        section = ""
        for line in out.splitlines():
            m = self._PERM_SECTION.match(line)
            if m:
                section = m.group(1).lower()
                continue
            if re.match(r"^\s{4}[A-Za-z][\w ]*:\s*$", line):
                section = ""   # 권한과 무관한 섹션으로 넘어감
                continue
            if not section or "permission" not in section:
                continue
            pm = self._PERM_LINE.match(line.rstrip())
            if not pm:
                continue
            name = pm.group(1)
            if section.startswith("requested"):
                requested.add(name)
            elif section.startswith("declared"):
                declared.add(name)
            else:                      # install / runtime / optional 등은 선언된 권한의 상태를 보여 준다
                requested.add(name)
            if "granted=true" in line:
                granted.add(name)
        custom = {p for p in requested | declared if not p.startswith("android.permission.")}
        return {"requested": sorted(requested), "granted": sorted(granted), "custom": sorted(custom)}

    def set_network(self, serial, enabled):
        if ":" in serial:  # TCP(LAN) 연결 기기는 네트워크를 끄면 ADB 연결이 끊어진다
            return False
        state = "enable" if enabled else "disable"
        self._sh(serial, "svc", "wifi", state)
        self._sh(serial, "svc", "data", state)
        return True

    # ----- 장비 관리 -----
    def reboot(self, serial):
        self._run(["-s", serial, "reboot"], 30)

    def reconnect(self, serial):
        if ":" in serial:
            self._run(["disconnect", serial], 20)
            return self._run(["connect", serial], 20).strip()
        return self._run(["-s", serial, "reconnect"], 20).strip() or "재연결 요청"

    def push_file(self, serial, local_path, name):
        safe = re.sub(r"[^A-Za-z0-9._\-]", "_", os.path.basename(name)) or "file"
        target = f"/sdcard/Download/{safe}"
        out = self._run(["-s", serial, "push", local_path, target], 600)
        if "error" in out.lower() and "pushed" not in out:
            raise ProviderError(out.strip()[:300])
        return target

    def restart_server(self) -> None:
        """ADB 서버 오류 복구."""
        self._run(["kill-server"], 20)
        self._run(["start-server"], 30)
