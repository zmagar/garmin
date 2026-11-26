"""The Home Assistant automation: does it parse, and does it read only what arrives?

Home Assistant cannot be asked here, so the YAML is read with ``tests/yamlmini``
(which refuses anything outside the subset rather than guessing) and the Jinja
templates are scanned for every field they touch. A template that reads
``alert.startsAt`` or ``commonAnnotations`` would render ``None`` on the phone, or
raise inside the automation -- and nothing in the repository would say so.

The field list below is Alertmanager's webhook payload, which is what Prometheus
sends after evaluating ``monitoring/garmin-rules.yml``:
``version, groupKey, truncatedAlerts, status, receiver, groupLabels, commonLabels,
commonAnnotations, externalURL, alerts[].{status,labels,annotations,startsAt,
endsAt,generatorURL,fingerprint}``.
"""

from __future__ import annotations

import re
import unittest

from tests import yamlmini

AUTOMATION = "ha/garmin_alerts.yaml"

#: ``trigger.json.<this>`` and ``alert.<this>`` are allowed.
ALLOWED_TRIGGER_FIELDS = {"alerts", "status"}
ALLOWED_ALERT_FIELDS = {"status", "labels.alertname", "annotations.summary"}

TRIGGER_FIELD = re.compile(r"trigger\.json\.([a-zA-Z_][a-zA-Z0-9_.]*)")
ALERT_FIELD = re.compile(r"\balert\.((?:labels|annotations|status)\.[a-zA-Z0-9_.]+"
                         r"|labels|annotations|status)\b")


class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.automation = yamlmini.load(AUTOMATION)
        self.trigger = self.automation["trigger"]
        self.action = self.automation["action"]

    def test_it_has_exactly_one_post_only_local_webhook_trigger(self):
        self.assertEqual(len(self.trigger), 1)
        trigger = self.trigger[0]
        self.assertEqual(trigger["platform"], "webhook")
        self.assertEqual(trigger["allowed_methods"], ["POST"])
        self.assertIs(trigger["local_only"], True)

    def test_the_webhook_id_is_a_placeholder(self):
        self.assertEqual(self.trigger[0]["webhook_id"], "REPLACE_WITH_WEBHOOK_ID")

    def test_it_notifies_the_phone(self):
        services = [step["service"] for step in self.action]
        self.assertEqual(services, ["notify.mobile_app_alex_s_iphone_16"])
        self.assertIn("title", self.action[0]["data"])
        self.assertIn("message", self.action[0]["data"])

    def test_the_title_names_the_alert(self):
        title = self.action[0]["data"]["title"]
        self.assertTrue(title.startswith("Garmin: "), title)
        self.assertIn("names", title)

    def test_a_group_of_alerts_is_handled_in_one_notification(self):
        variables = self.automation["variables"]
        self.assertIn("trigger.json.alerts", variables["alerts"])
        message = self.action[0]["data"]["message"]
        self.assertIn("for alert in alerts", message)
        self.assertIn("loop.last", message)
        # The title lists every alertname in the group, de-duplicated.
        self.assertIn("map(attribute='labels.alertname')", variables["names"])
        self.assertIn("unique", variables["names"])

    def test_the_message_marks_resolved_alerts(self):
        message = self.action[0]["data"]["message"]
        self.assertIn("resolved", message)
        self.assertIn("== 'resolved'", message)

    def test_the_templates_only_read_fields_alertmanager_sends(self):
        texts = [self.action[0]["data"]["title"], self.action[0]["data"]["message"],
                 *self.automation["variables"].values()]
        for text in texts:
            for field in TRIGGER_FIELD.findall(text):
                self.assertIn(field, ALLOWED_TRIGGER_FIELDS, text)
            for field in ALERT_FIELD.findall(text):
                self.assertIn(field, ALLOWED_ALERT_FIELDS, text)

    def test_the_templates_read_something(self):
        """A guard on the scanner itself: if the regexes match nothing, they prove nothing."""
        texts = [self.action[0]["data"]["message"],
                 *self.automation["variables"].values()]
        joined = "\n".join(texts)
        self.assertTrue(TRIGGER_FIELD.findall(joined))
        self.assertTrue(ALERT_FIELD.findall(joined))

    def test_mode_is_queued_so_a_burst_cannot_drop_a_notification(self):
        self.assertEqual(self.automation["mode"], "queued")
        self.assertGreaterEqual(self.automation["max"], 2)


if __name__ == "__main__":
    unittest.main()
