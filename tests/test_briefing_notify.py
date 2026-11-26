"""The push: the exact request Home Assistant receives, and what never leaks.

Two properties matter more than the happy path -- the token is only ever in the
``Authorization`` header, and a failure is recorded as a code rather than a body --
so both are asserted against a real socket and a captured log.
"""

from __future__ import annotations

import logging
import unittest

from collector.briefing import notify
from tests.support import QuietLogs, StubServer

TITLE = "Caution · HRV low"
BODY = "Sleep 7.5 h (106% of usual).\nHRV 27 ms, below your 31–40 range."
TOKEN = "super-secret-long-lived-token"
DASHBOARD = "http://192.168.0.244:3000/d/garmin-morning"


def accepted(_request):
    return 200, b"[{\"entity_id\": \"notify.mobile_app_alex_s_iphone_16\"}]"


class SuccessTests(QuietLogs):
    def test_a_200_is_a_sent_notification(self):
        with StubServer(accepted) as stub:
            result = notify.send(
                title=TITLE, body=BODY, ha_url=stub.url,
                service="notify/mobile_app_alex_s_iphone_16", token=TOKEN,
                dashboard_url=DASHBOARD, timeout_s=5,
            )
            request = stub.requests[0]
        self.assertTrue(result.ok)
        self.assertEqual(result.status, 200)
        self.assertIsNone(result.error)

    def test_the_request_is_exactly_what_ha_expects(self):
        with StubServer(accepted) as stub:
            notify.send(
                title=TITLE, body=BODY, ha_url=stub.url,
                service="notify/mobile_app_alex_s_iphone_16", token=TOKEN,
                dashboard_url=DASHBOARD, timeout_s=5,
            )
            request = stub.requests[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.path, "/api/services/notify/mobile_app_alex_s_iphone_16")
        self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
        self.assertEqual(request.headers["content-type"], "application/json")
        payload = request.json()
        self.assertEqual(payload["title"], TITLE)
        self.assertEqual(payload["message"], BODY)
        self.assertEqual(payload["data"]["url"], DASHBOARD)
        self.assertEqual(payload["data"]["group"], "garmin-briefing")
        # iOS groups by thread-id, Android by group; both are sent, and unknown
        # keys are ignored by each platform.
        self.assertEqual(payload["data"]["push"]["thread-id"], "garmin-briefing")

    def test_only_one_request_when_it_works(self):
        with StubServer(accepted) as stub:
            notify.send(title=TITLE, body=BODY, ha_url=stub.url,
                        service="notify/mobile_app_alex_s_iphone_16", token=TOKEN,
                        dashboard_url=DASHBOARD, timeout_s=5)
            self.assertEqual(len(stub.requests), 1)


class FailureTests(QuietLogs):
    def test_a_401_is_recorded_as_a_code_and_not_retried(self):
        with StubServer(lambda request: (401, b'{"message":"unauthorized"}')) as stub:
            result = notify.send(title=TITLE, body=BODY, ha_url=stub.url,
                                 service="notify/x", token=TOKEN,
                                 dashboard_url=DASHBOARD, timeout_s=5)
            self.assertEqual(len(stub.requests), 1)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, 401)
        self.assertEqual(result.error, "http:401")

    def test_a_500_is_retried_once(self):
        with StubServer(lambda request: (500, b"{}")) as stub:
            result = notify.send(title=TITLE, body=BODY, ha_url=stub.url,
                                 service="notify/x", token=TOKEN,
                                 dashboard_url=DASHBOARD, timeout_s=5)
            self.assertEqual(len(stub.requests), 2)
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "http:500")

    def test_a_500_then_a_200_is_a_success(self):
        calls = {"n": 0}

        def flaky(_request):
            calls["n"] += 1
            return (500, b"{}") if calls["n"] == 1 else (200, b"[]")

        with StubServer(flaky) as stub:
            result = notify.send(title=TITLE, body=BODY, ha_url=stub.url,
                                 service="notify/x", token=TOKEN,
                                 dashboard_url=DASHBOARD, timeout_s=5)
        self.assertTrue(result.ok)
        self.assertEqual(result.status, 200)

    def test_no_token_sends_nothing(self):
        with StubServer(accepted) as stub:
            result = notify.send(title=TITLE, body=BODY, ha_url=stub.url,
                                 service="notify/x", token="",
                                 dashboard_url=DASHBOARD, timeout_s=5)
            self.assertEqual(stub.requests, [])
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "no token")


class SecretTests(QuietLogs):
    def capture(self, responder):
        with self.assertLogs("collector.briefing.notify", level=logging.DEBUG) as logs:
            with StubServer(responder) as stub:
                notify.send(title=TITLE, body=BODY, ha_url=stub.url,
                            service="notify/x", token=TOKEN,
                            dashboard_url=DASHBOARD, timeout_s=5)
        return "\n".join(logs.output)

    def test_the_token_never_reaches_a_log_on_success(self):
        text = self.capture(accepted)
        self.assertNotIn(TOKEN, text)

    def test_the_token_never_reaches_a_log_on_a_401(self):
        text = self.capture(lambda request: (401, b'{"message":"unauthorized"}'))
        self.assertNotIn(TOKEN, text)
        # The response body is not echoed either.
        self.assertNotIn("unauthorized", text)

    def test_the_token_never_reaches_a_log_on_a_500(self):
        text = self.capture(lambda request: (500, b"{}"))
        self.assertNotIn(TOKEN, text)

    def test_the_briefing_text_is_debug_only(self):
        with self.assertLogs("collector.briefing.notify", level=logging.INFO) as logs:
            with StubServer(accepted) as stub:
                notify.send(title=TITLE, body=BODY, ha_url=stub.url,
                            service="notify/x", token=TOKEN,
                            dashboard_url=DASHBOARD, timeout_s=5)
        info_only = "\n".join(logs.output)
        self.assertNotIn("106% of usual", info_only)
        self.assertIn("sent", info_only)


if __name__ == "__main__":
    unittest.main()
