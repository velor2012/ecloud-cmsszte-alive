"""
官方同款登录态心跳 (L1) —— 复刻客户端登录后的 recordDeviceInfo + updateSessionStatus。

真机抓包 (v3.7.1) + app.asar 源码 (loginUploadStatus) 实证：
  1. 登录成功后 POST /login/recordDeviceInfo {accessToken, clientLoginUid}
     -> body {loginUid, intervalTime}   (intervalTime 通常 "300" 秒)
  2. 立即并随后每 intervalTime 秒 POST /session/updateSessionStatus
     {loginUid, loginStatus: "0", connectList: [...]}
     connectList 为已连接桌面列表 [{connectId, connectStatus, machineId, companyCode}]，
     纯账号心跳时为 []。

官方客户端从不周期调用 getLoginUserInfo / getDeviceInfo，也不调用 desktopUptime；
本模块即官方唯一的周期账号保活链路。
"""
import logging
import threading
import time
import uuid

import config
from ecloud_client import EcloudError, EcloudHttpUtil

log = logging.getLogger("session_heartbeat")

DEFAULT_INTERVAL_S = 300
_MIN_INTERVAL_S = 10


def parse_interval_time(raw, default: int = DEFAULT_INTERVAL_S) -> int:
    """把服务端 intervalTime（字符串/数字/毫秒?）解析为秒；非法值回退 default。"""
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if val < _MIN_INTERVAL_S:
        return default
    return val


def _is_token_expired(err: EcloudError) -> bool:
    msg = (getattr(err, "message", "") or "").lower()
    return any(
        h in msg for h in ("token", "登录失效", "未登录", "请重新登录", "授权", "过期")
    )


def record_device_info(http: EcloudHttpUtil,
                       client_login_uid: str | None = None) -> dict:
    """POST /login/recordDeviceInfo -> {login_uid, interval_time, raw}."""
    client_login_uid = str(client_login_uid or uuid.uuid4())
    resp = http.post(config.Endpoint.LOGIN_RECORD_DEVICE_INFO, {
        "clientLoginUid": client_login_uid,
    })
    body = resp if isinstance(resp, dict) else {}
    login_uid = str(body.get("loginUid") or client_login_uid)
    interval = parse_interval_time(body.get("intervalTime"))
    return {
        "login_uid": login_uid,
        "interval_time": interval,
        "raw": resp,
    }


def update_session_status(http: EcloudHttpUtil, login_uid: str,
                          login_status: str = "0",
                          connect_list: list | None = None) -> dict:
    """POST /session/updateSessionStatus {loginUid, loginStatus, connectList}."""
    return http.post(config.Endpoint.UPDATE_SESSION_STATUS, {
        "loginUid": str(login_uid),
        "loginStatus": str(login_status),
        "connectList": list(connect_list or []),
    })


class SessionHeartbeat:
    """持有 loginUid / intervalTime 的心跳状态（跨轮次复用，重登后 reset）。"""

    def __init__(self, http: EcloudHttpUtil | None = None, *,
                 connect_list: list | None = None,
                 interval: int | None = None):
        self.http = http
        self.connect_list = list(connect_list or [])
        self.interval = int(interval or DEFAULT_INTERVAL_S)
        self.interval_override = int(interval) if interval else 0
        self.login_uid = ""
        self.last_error = ""

    def attach(self, http: EcloudHttpUtil) -> None:
        self.http = http

    def reset(self) -> None:
        """重登后调用：loginUid 作废，下次 beat 会重新 recordDeviceInfo。"""
        self.login_uid = ""
        self.last_error = ""

    def set_connection(self, connect_id: str, machine_id: str,
                       connected: bool = True, company_code: str = "") -> None:
        """维护 connectList（复刻官方 connectList 存储：每 machineId 一条）。"""
        self.connect_list = [
            e for e in self.connect_list
            if not (isinstance(e, dict) and e.get("machineId") == machine_id)
        ]
        self.connect_list.append({
            "connectId": str(connect_id),
            "connectStatus": bool(connected),
            "machineId": str(machine_id),
            "companyCode": str(company_code),
        })

    def register(self, client_login_uid: str | None = None) -> dict:
        if self.http is None:
            raise RuntimeError("SessionHeartbeat has no http client")
        info = record_device_info(self.http, client_login_uid)
        self.login_uid = info["login_uid"]
        if not self.interval_override:
            self.interval = info["interval_time"]
        self.last_error = ""
        return info

    def beat(self) -> dict:
        if self.http is None:
            raise RuntimeError("SessionHeartbeat has no http client")
        if not self.login_uid:
            self.register()
        try:
            resp = update_session_status(
                self.http, self.login_uid, connect_list=self.connect_list,
            )
            self.last_error = ""
            return resp
        except EcloudError as e:
            self.last_error = f"[{e.code}] {e.message}"
            raise


def _wait(seconds: float, stop_event: threading.Event | None) -> bool:
    """Sleep; return True if stop was requested. 分段等待以便及时响应 stop。"""
    end = time.time() + max(0.0, float(seconds))
    while True:
        if stop_event is not None and stop_event.is_set():
            return True
        left = end - time.time()
        if left <= 0:
            return False
        time.sleep(min(0.5, left))


def run_session_heartbeat_loop(http: EcloudHttpUtil, relogin_fn=None,
                               interval: int | None = None,
                               max_rounds: int | None = None,
                               connect_list: list | None = None,
                               stop_event: threading.Event | None = None,
                               sleep_fn=None,
                               log_fn=None) -> dict:
    """官方同款账号心跳循环。

    :param interval: 覆盖服务端 intervalTime（None=使用 recordDeviceInfo 返回的秒数）
    :param max_rounds: 最大轮数（None=无限）
    :param connect_list: 已连接桌面列表（默认 []）
    :param relogin_fn: token 失效回调，返回新 accessToken
    """
    say = log_fn or (lambda lvl, msg: log.log(
        getattr(logging, lvl, logging.INFO), msg))

    hb = SessionHeartbeat(http, connect_list=connect_list, interval=interval)
    rounds = 0
    ok_rounds = 0
    fail_rounds = 0
    last_error = ""

    while max_rounds is None or rounds < max_rounds:
        if stop_event is not None and stop_event.is_set():
            break
        rounds += 1
        try:
            if not hb.login_uid:
                info = hb.register()
                say(
                    "INFO",
                    f"[{rounds}] 官方心跳已登记 recordDeviceInfo: "
                    f"login_uid_len={len(hb.login_uid)} interval={hb.interval}s",
                )
            hb.beat()
            ok_rounds += 1
            last_error = ""
            say(
                "INFO",
                f"[{rounds}] 官方心跳成功 updateSessionStatus "
                f"(login_uid_len={len(hb.login_uid)}, "
                f"connect_list={len(hb.connect_list)})",
            )
        except EcloudError as e:
            fail_rounds += 1
            last_error = f"[{e.code}] {e.message}"
            say("WARNING", f"[{rounds}] 官方心跳失败: {last_error}")
            if _is_token_expired(e) and relogin_fn:
                say("WARNING", f"[{rounds}] token 失效，重新登录后重发心跳")
                try:
                    tok = relogin_fn()
                except Exception as ex:  # noqa: BLE001
                    tok = None
                    say("ERROR", f"[{rounds}] 重新登录异常: {type(ex).__name__}: {ex}")
                if isinstance(tok, str) and tok.strip():
                    if hasattr(http, "set_token"):
                        http.set_token(tok.strip())
                    hb.reset()
                    say("INFO", f"[{rounds}] 重新登录成功，下轮重新 recordDeviceInfo")
                else:
                    say("ERROR", f"[{rounds}] 重新登录失败")
        except Exception as e:  # noqa: BLE001
            fail_rounds += 1
            last_error = f"{type(e).__name__}: {e}"
            say("ERROR", f"[{rounds}] 官方心跳异常: {last_error}")

        if max_rounds is not None and rounds >= max_rounds:
            break
        wait_s = float(hb.interval)
        if sleep_fn is not None:
            sleep_fn(wait_s)
        elif _wait(wait_s, stop_event):
            break

    return {
        "rounds": rounds,
        "ok_rounds": ok_rounds,
        "fail_rounds": fail_rounds,
        "interval": hb.interval,
        "last_error": last_error,
    }
