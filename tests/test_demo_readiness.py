import unittest

from scripts.check_demo_readiness import assess


class DemoReadinessTests(unittest.TestCase):
    def test_browsing_is_not_blocked_by_optional_ai(self):
        result = assess({"data": {
            "service": "ok", "database": "ok", "ai": "not_configured",
        }}, "browse")
        self.assertEqual(result["verdict"], "preflight_ready")

    def test_feishu_demo_is_blocked_when_feishu_is_disabled(self):
        result = assess({"data": {
            "service": "ok", "database": "ok", "ai": "ok", "feishu": "disabled",
        }}, "feishu")
        self.assertEqual(result["verdict"], "blocked")
        self.assertFalse(result["checks"][-1]["available"])

    def test_configuration_is_not_presented_as_end_to_end_success(self):
        result = assess({"data": {
            "service": "ok", "database": "ok", "ai": "ok",
            "interactive_html": "configured",
        }}, "html")
        self.assertEqual(result["verdict"], "preflight_ready")
        self.assertTrue(result["limitations"])

    def test_unknown_capability_is_blocked(self):
        result = assess({"data": {"service": "ok"}}, "browse")
        self.assertEqual(result["verdict"], "blocked")

    def test_wrong_service_payload_is_rejected(self):
        with self.assertRaises(ValueError):
            assess({"status": "ok"}, "browse")
