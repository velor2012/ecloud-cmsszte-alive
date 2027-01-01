"""Offline tests for official-client session heartbeat (no network).

Covers: /login/recordDeviceInfo + /session/updateSessionStatus payloads,
intervalTime parsing, SessionHeartbeat state, loop/relogin, and integration
with DesktopSession.keepalive_once / keepalive.run_keepalive_loop.
"""
import unittest
from unittest.mock import Mock

import config
import desktop_session
import keepalive
import session_heartbeat as sh
from ecloud_client import EcloudError


class _FakeHttp:
    def __init__(self, handler=None):
        self.calls = []
        self.token = None
        self._handler = handler

    def post(self, endpoint, payload=None):
        self.calls.append((endpoint, payload))
        if self._handler:
            return self._handler(endpoint, payload)
        if endpoint == config.Endpoint.LOGIN_RECORD_DEVICE_INFO:
            return {"loginUid": payload["clientLoginUid"], "intervalTime": "300"}
        return "ok"

    def set_token(self, token):
        self.token = token

    def endpoints(self):
        return [c[0] for c in self.calls]


class RecordDeviceInfoTests(unittest.TestCase):
    def test_record_device_info_payload_and_parse(self):
        http = _FakeHttp()
        info = sh.record_device_info(http, client_login_uid="uid-1")
        ep, payload = http.calls[0]
        self.assertEqual(ep, "/login/recordDeviceInfo")
        self.assertEqual(payload, {"clientLoginUid": "uid-1"})
        self.assertEqual(info["login_uid"], "uid-1")
        self.assertEqual(info["interval_time"], 300)

    def test_interval_time_parse_fallback(self):
        self.assertEqual(sh.parse_interval_time("300"), 300)
        self.assertEqual(sh.parse_interval_time(300), 300)
        for bad in (None, "", "abc", "0", "-5", "3"):
            self.assertEqual(sh.parse_interval_time(bad), sh.DEFAULT_INTERVAL_S, bad)

    def test_update_session_status_payload(self):
        http = _FakeHttp()
        sh.update_session_status(http, "uid-1")
        ep, payload = http.calls[0]
        self.assertEqual(ep, "/session/updateSessionStatus")
        self.assertEqual(payload, {
            "loginUid": "uid-1",
            "loginStatus": "0",
            "connectList": [],
        })

    def test_update_session_status_with_connect_list(self):
        http = _FakeHttp()
        cl = [{"connectId": "c1", "connectStatus": True,
               "machineId": "m1", "companyCode": "H3C"}]
        sh.update_session_status(http, "uid-1", connect_list=cl)
        self.assertEqual(http.calls[0][1]["connectList"], cl)


class SessionHeartbeatTests(unittest.TestCase):
    def test_beat_registers_once_then_reuses_login_uid(self):
        http = _FakeHttp()
        hb = sh.SessionHeartbeat(http)
        hb.beat()
        hb.beat()
        eps = http.endpoints()
        self.assertEqual(eps, [
            "/login/recordDeviceInfo",
            "/session/updateSessionStatus",
            "/session/updateSessionStatus",
        ])
        self.assertEqual(http.calls[1][1]["loginUid"], hb.login_uid)
        self.assertEqual(http.calls[2][1]["loginUid"], hb.login_uid)
        self.assertEqual(hb.interval, 300)

    def test_reset_forces_reregister(self):
        http = _FakeHttp()
        hb = sh.SessionHeartbeat(http)
        hb.beat()
        hb.reset()
        self.assertEqual(hb.login_uid, "")
        hb.beat()
        self.assertEqual(http.endpoints().count("/login/recordDeviceInfo"), 2)

    def test_explicit_interval_overrides_server_value(self):
        http = _FakeHttp()
        hb = sh.SessionHeartbeat(http, interval=60)
        hb.register()
        self.assertEqual(hb.interval, 60)


class HeartbeatLoopTests(unittest.TestCase):
    def test_loop_two_rounds_uses_server_interval(self):
        http = _FakeHttp()
        waits = []
        out = sh.run_session_heartbeat_loop(
            http, max_rounds=2, sleep_fn=waits.append, log_fn=lambda *_: None,
        )
        self.assertEqual(out["rounds"], 2)
        self.assertEqual(out["ok_rounds"], 2)
        self.assertEqual(out["interval"], 300)
        self.assertEqual(waits, [300.0])
        self.assertEqual(http.endpoints(), [
            "/login/recordDeviceInfo",
            "/session/updateSessionStatus",
            "/session/updateSessionStatus",
        ])

    def test_loop_relogin_on_token_error_reregisters(self):
        state = {"beat_calls": 0}

        def handler(ep, payload):
            if ep == config.Endpoint.LOGIN_RECORD_DEVICE_INFO:
                return {"loginUid": payload["clientLoginUid"], "intervalTime": "300"}
            state["beat_calls"] += 1
            if state["beat_calls"] == 1:
                raise EcloudError({"errorCode": "401", "errorMessage": "token失效"})
            return "ok"

        http = _FakeHttp(handler)
        relogin = Mock(return_value="fresh-token")
        out = sh.run_session_heartbeat_loop(
            http, relogin_fn=relogin, max_rounds=2,
            sleep_fn=lambda _s: None, log_fn=lambda *_: None,
        )
        self.assertEqual(out["rounds"], 2)
        self.assertEqual(out["ok_rounds"], 1)
        self.assertEqual(out["fail_rounds"], 1)
        relogin.assert_called_once()
        self.assertEqual(http.token, "fresh-token")
        self.assertEqual(http.endpoints().count("/login/recordDeviceInfo"), 2)

    def test_stop_event_breaks_loop(self):
        import threading

        ev = threading.Event()
        ev.set()
        http = _FakeHttp()
        out = sh.run_session_heartbeat_loop(
            http, max_rounds=None, stop_event=ev, log_fn=lambda *_: None,
        )
        self.assertEqual(out["rounds"], 0)
        self.assertEqual(http.calls, [])


class DesktopSessionIntegrationTests(unittest.TestCase):
    def test_keepalive_once_sends_official_heartbeat_after_uptime(self):
        http = _FakeHttp(lambda ep, payload: (
            {"loginUid": "uid-9", "intervalTime": "300"}
            if ep == config.Endpoint.LOGIN_RECORD_DEVICE_INFO
            else ("ok" if ep == config.Endpoint.UPDATE_SESSION_STATUS else "0小时1分0秒")
        ))
        sess = desktop_session.DesktopSession(http, "CCA-x")
        self.assertTrue(sess.keepalive_once())
        eps = http.endpoints()
        self.assertIn("/resource/desktopUptime", eps)
        self.assertIn("/login/recordDeviceInfo", eps)
        self.assertIn("/session/updateSessionStatus", eps)
        self.assertTrue(sess.last_heartbeat_ok)
        # heartbeat uses loginUid from recordDeviceInfo (not random local uuid)
        beat = [p for e, p in http.calls if e == "/session/updateSessionStatus"][0]
        self.assertEqual(beat["loginUid"], "uid-9")

    def test_heartbeat_failure_does_not_fail_round(self):
        def handler(ep, payload):
            if ep == config.Endpoint.DESKTOP_UPTIME:
                return "0小时1分0秒"
            raise EcloudError({"errorCode": "500", "errorMessage": "boom"})

        http = _FakeHttp(handler)
        sess = desktop_session.DesktopSession(http, "CCA-x")
        self.assertTrue(sess.keepalive_once())
        self.assertFalse(sess.last_heartbeat_ok)
        self.assertIn("boom", sess.last_heartbeat_error)

    def test_machine_connect_uses_heartbeat_login_uid_and_error_fields(self):
        http = _FakeHttp()
        hb = sh.SessionHeartbeat(http)
        hb.register()
        sess = desktop_session.DesktopSession(
            http, "CCA-x", "mid-1", "name-1", ticket="tkt-1", heartbeat=hb,
        )
        sess.register_session(status="fail", error_code="0x80010002",
                              error_msg="网络通信异常")
        ep, payload = http.calls[-1]
        self.assertEqual(ep, "/session/machineConnect")
        self.assertEqual(payload["status"], "fail")
        self.assertEqual(payload["errorCode"], "0x80010002")
        self.assertEqual(payload["errorMsg"], "网络通信异常")
        self.assertEqual(payload["clientLoginUid"], hb.login_uid)

    def test_machine_connect_success_omits_error_fields(self):
        http = _FakeHttp()
        sess = desktop_session.DesktopSession(
            http, "CCA-x", "mid-1", "name-1", ticket="tkt-1",
        )
        sess.register_session()
        ep, payload = http.calls[-1]
        self.assertEqual(ep, "/session/machineConnect")
        self.assertEqual(payload["status"], "success")
        self.assertNotIn("errorCode", payload)
        self.assertNotIn("errorMsg", payload)

    def test_set_connection_builds_official_connect_list(self):
        hb = sh.SessionHeartbeat(_FakeHttp())
        hb.set_connection("cid-1", "mid-1", True, "H3C")
        self.assertEqual(hb.connect_list, [{
            "connectId": "cid-1", "connectStatus": True,
            "machineId": "mid-1", "companyCode": "H3C",
        }])
        hb.set_connection("cid-1", "mid-1", False, "H3C")
        self.assertEqual(len(hb.connect_list), 1)
        self.assertFalse(hb.connect_list[0]["connectStatus"])


class LegacyLoopIntegrationTests(unittest.TestCase):
    def test_run_keepalive_loop_sends_official_heartbeat(self):
        http = _FakeHttp()
        keepalive.run_keepalive_loop(
            http, relogin_fn=None, interval=0, max_rounds=1,
        )
        eps = http.endpoints()
        self.assertIn("/login/recordDeviceInfo", eps)
        self.assertIn("/session/updateSessionStatus", eps)

    def test_official_heartbeat_can_be_disabled(self):
        http = _FakeHttp()
        keepalive.run_keepalive_loop(
            http, relogin_fn=None, interval=0, max_rounds=1,
            official_heartbeat=False,
        )
        eps = http.endpoints()
        self.assertNotIn("/login/recordDeviceInfo", eps)
        self.assertNotIn("/session/updateSessionStatus", eps)


if __name__ == "__main__":
    unittest.main()
