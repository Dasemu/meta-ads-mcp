import os
import unittest
from unittest import mock

import httpx

os.environ.setdefault("META_ACCESS_TOKEN", "test-token")
os.environ.setdefault("META_DEFAULT_AD_ACCOUNT_ID", "123")

import server  # noqa: E402

_RealClient = httpx.Client


def _client_with(handler):
    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return _RealClient(*args, **kwargs)
    return factory


class ErrorTests(unittest.TestCase):
    def test_token_invalidated_is_explained(self):
        def handler(request):
            return httpx.Response(400, json={"error": {"code": 190, "error_subcode": 460, "message": "Session invalidated"}})
        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            with self.assertRaises(server.GraphApiError) as ctx:
                server._request("GET", "/me")
        self.assertEqual(ctx.exception.kind, "TOKEN_INVALIDATED")
        self.assertFalse(ctx.exception.retryable)
        self.assertIn("system-user", str(ctx.exception))
        # Still a RuntimeError, as before, for existing callers.
        self.assertIsInstance(ctx.exception, RuntimeError)

    def test_rate_limit_is_retryable(self):
        def handler(request):
            return httpx.Response(400, json={"error": {"code": 17, "message": "User request limit reached"}})
        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            with self.assertRaises(server.GraphApiError) as ctx:
                server._request("GET", "/me")
        self.assertEqual(ctx.exception.kind, "RATE_LIMIT")
        self.assertTrue(ctx.exception.retryable)


class UploadTests(unittest.TestCase):
    def test_upload_image_from_url_downloads_and_uploads_bytes(self):
        seen = {}

        def handler(request):
            if request.url.host == "cdn.example.com":
                return httpx.Response(200, content=b"\x89PNGfake")
            seen["path"] = request.url.path
            seen["body"] = request.read()
            return httpx.Response(200, json={"images": {"slide.png": {"hash": "abc"}}})

        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            out = server.upload_ad_image(image_url="https://cdn.example.com/media/slide.png?sig=1")
        self.assertEqual(out["images"]["slide.png"]["hash"], "abc")
        self.assertTrue(seen["path"].endswith("/act_123/adimages"))
        self.assertIn(b"\x89PNGfake", seen["body"])
        self.assertIn(b'filename="slide.png"', seen["body"])

    def test_upload_video_by_url_passes_file_url_to_meta(self):
        seen = {}

        def handler(request):
            seen["body"] = request.read().decode()
            return httpx.Response(200, json={"id": "vid1"})

        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            out = server.upload_ad_video(file_url="https://cdn.example.com/reel.mp4", title="Reel")
        self.assertEqual(out["id"], "vid1")
        self.assertIn("file_url=https%3A%2F%2Fcdn.example.com%2Freel.mp4", seen["body"])

    def test_upload_requires_exactly_one_source(self):
        with self.assertRaises(ValueError):
            server.upload_ad_image()
        with self.assertRaises(ValueError):
            server.upload_ad_image(filename="a.png", base64_content="AA==", image_url="https://x/a.png")
        with self.assertRaises(ValueError):
            server.upload_ad_video(file_url="https://x/v.mp4", base64_content="AA==")

    def test_download_rejects_non_http(self):
        with self.assertRaises(ValueError):
            server._download("file:///etc/passwd")


class _FixedDatetime(server.datetime):
    @classmethod
    def now(cls, tz=None):
        # Wednesday 2026-12-16, 12:00 in the given zone.
        return cls(2026, 12, 16, 12, 0, tzinfo=tz)


def _json_param(request, name):
    import json
    raw = request.url.params.get(name)
    return json.loads(raw) if raw else None


class ManagementTests(unittest.TestCase):
    def test_spend_pacing_projects_and_flags_overspend(self):
        def handler(request):
            path, p = request.url.path, request.url.params
            if path.endswith("/act_123") and p.get("fields") == "timezone_name":
                return httpx.Response(200, json={"timezone_name": "Europe/Madrid"})
            if path.endswith("/act_123/insights") and p.get("level") == "account":
                if p.get("date_preset") == "today":
                    return httpx.Response(200, json={"data": [{"spend": "2.00"}]})
                self.assertEqual(_json_param(request, "time_range"), {"since": "2026-12-14", "until": "2026-12-16"})
                return httpx.Response(200, json={"data": [{"spend": "30.00"}]})
            if path.endswith("/act_123/insights"):
                return httpx.Response(200, json={"data": [{"campaign_id": "c1", "campaign_name": "Leads", "spend": "30.00"}]})
            if path.endswith("/act_123/campaigns"):
                return httpx.Response(200, json={"data": [
                    {"id": "c1", "name": "Leads", "effective_status": "ACTIVE", "daily_budget": "700"},
                    {"id": "c2", "name": "ABO", "effective_status": "ACTIVE"},
                ]})
            if path.endswith("/c2/adsets"):
                return httpx.Response(200, json={"data": [{"id": "s1", "name": "Set", "effective_status": "ACTIVE", "daily_budget": "100"}]})
            return httpx.Response(404, json={"error": {"message": "unexpected " + path}})

        with mock.patch.object(server, "datetime", _FixedDatetime), \
                mock.patch.object(server.httpx, "Client", _client_with(handler)):
            out = server.get_spend_pacing(weekly_cap=50)
        self.assertEqual(out["week"], {"since": "2026-12-14", "until": "2026-12-20", "today": "2026-12-16"})
        self.assertEqual(out["active_daily_budget_total"], 8.0)
        self.assertEqual(out["days_left_including_today"], 5)
        # 30 spent + (8 - 2) left today + 8 x 4 remaining days = 68
        self.assertEqual(out["projected_week_spend"], 68.0)
        self.assertEqual(out["left_under_cap"], 20.0)
        self.assertEqual(out["daily_total_to_hit_cap"], 4.0)
        self.assertEqual(out["status"], "AT_RISK_OF_OVERSPEND")
        self.assertEqual([b["level"] for b in out["active_daily_budgets"]], ["campaign", "adset"])

    def test_audit_delivery_finds_silent_problems(self):
        def handler(request):
            path = request.url.path
            if path.endswith("/campaigns"):
                return httpx.Response(200, json={"data": [
                    {"id": "c1", "name": "Live", "status": "ACTIVE", "effective_status": "ACTIVE"},
                    {"id": "c2", "name": "Empty", "status": "ACTIVE", "effective_status": "ACTIVE"},
                    {"id": "c3", "name": "Paused", "status": "PAUSED", "effective_status": "PAUSED"},
                ]})
            if path.endswith("/adsets"):
                return httpx.Response(200, json={"data": [
                    {"id": "s1", "name": "S1", "campaign_id": "c1", "status": "ACTIVE", "effective_status": "ACTIVE"},
                    {"id": "s3", "name": "S3", "campaign_id": "c3", "status": "ACTIVE", "effective_status": "CAMPAIGN_PAUSED"},
                ]})
            if path.endswith("/ads"):
                return httpx.Response(200, json={"data": [
                    {"id": "a1", "name": "Rejected", "adset_id": "s1", "campaign_id": "c1", "status": "ACTIVE",
                     "effective_status": "DISAPPROVED", "ad_review_feedback": {"global": {"X": "policy"}},
                     "updated_time": "2026-12-10T10:00:00+0000"},
                ]})
            if path.endswith("/insights"):
                return httpx.Response(200, json={"data": [
                    {"campaign_id": "c1", "campaign_name": "Live", "spend": "12.5", "frequency": "4.2", "actions": []},
                ]})
            return httpx.Response(404, json={"error": {"message": "unexpected " + path}})

        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            out = server.audit_delivery()
        types = sorted(i["type"] for i in out["issues"])
        self.assertEqual(types, sorted([
            "CAMPAIGN_WITHOUT_ACTIVE_ADSETS",     # c2
            "ADSET_ACTIVE_UNDER_PAUSED_CAMPAIGN",  # s3
            "ADSET_WITHOUT_ACTIVE_ADS",           # s1 (its only ad is disapproved)
            "AD_DISAPPROVED",                     # a1
            "HIGH_FREQUENCY_7D",                  # c1
            "SPEND_WITHOUT_RESULTS_7D",           # c1
        ]))
        rejected = next(i for i in out["issues"] if i["type"] == "AD_DISAPPROVED")
        self.assertIn("review_feedback", rejected)

    def test_video_creative_gets_thumbnail_and_cta_link(self):
        import json
        seen = {}

        def handler(request):
            if request.url.path.endswith("/vid1/thumbnails"):
                return httpx.Response(200, json={"data": [{"uri": "https://t/1.jpg"}, {"uri": "https://t/2.jpg", "is_preferred": True}]})
            seen["form"] = dict(httpx.QueryParams(request.read().decode()))
            return httpx.Response(200, json={"id": "cr1"})

        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            server.create_ad_creative(name="Reel", page_id="p1", video_id="vid1", message="Hola",
                                      headline="Titulo", link="https://academy.example.com",
                                      call_to_action_type="LEARN_MORE")
        spec = json.loads(seen["form"]["object_story_spec"])
        vd = spec["video_data"]
        self.assertEqual(vd["image_url"], "https://t/2.jpg")
        self.assertEqual(vd["title"], "Titulo")
        self.assertEqual(vd["call_to_action"], {"type": "LEARN_MORE", "value": {"link": "https://academy.example.com"}})
        self.assertNotIn("link_data", spec)

    def test_list_leads_since_filters_by_time_created(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["filtering"] = _json_param(request, "filtering")
            return httpx.Response(200, json={"data": [{"id": "l1"}]})

        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            out = server.list_leads(ad_id="ad9", since="2026-12-01")
        self.assertEqual(out, [{"id": "l1"}])
        self.assertTrue(seen["path"].endswith("/ad9/leads"))
        self.assertEqual(seen["filtering"], [{"field": "time_created", "operator": "GREATER_THAN", "value": 1796083200}])  # 2026-12-01T00:00Z
        with self.assertRaises(ValueError):
            server.list_leads()

    def test_budget_too_low_is_explained(self):
        def handler(request):
            return httpx.Response(400, json={"error": {"code": 100, "error_subcode": 1885650, "message": "Budget too low"}})
        with mock.patch.object(server.httpx, "Client", _client_with(handler)):
            with self.assertRaises(server.GraphApiError) as ctx:
                server._request("POST", "/act_123/campaigns")
        self.assertEqual(ctx.exception.kind, "BUDGET_TOO_LOW")


if __name__ == "__main__":
    unittest.main()
