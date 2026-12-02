"""Offline contract of the administrator-only subscription dashboard."""
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import httpx

from manage import subscription_usage as usage


class DashboardTest(unittest.TestCase):
    def test_projects_windows_only(self):
        record = {"used_percent": 0, "limit_window_seconds": 18000, "reset_at": 2000000000,
                  "private": "secret-marker"}
        data = usage.project({"plan_type": "pro", "account_id": "secret-marker",
                              "rate_limit": {"primary_window": record},
                              "additional_rate_limits": [{"limit_name": "secret-marker",
                                  "rate_limit": {"secondary_window": dict(record, used_percent=75)}}]})
        self.assertEqual(data["plan"], "pro")
        self.assertEqual([x["remaining_percent"] for x in data["windows"]], [100, 25])
        self.assertNotIn("secret-marker", str(data))

    def test_unknown_is_distinct_from_zero(self):
        data = usage.project({"plan_type": "secret-marker",
                              "rate_limit": {"primary_window": {"used_percent": True,
                                                                "limit_window_seconds": 3600}}})
        self.assertIsNone(data["plan"])
        self.assertIsNone(data["windows"][0]["remaining_percent"])
        self.assertIsNone(data["windows"][0]["reset_at"])
        with self.assertRaises(ValueError):
            usage.project({"email": "secret-marker"})

    def test_last_good_and_account_switch(self):
        cache = usage.SnapshotCache()
        with patch.object(usage.time, "monotonic", return_value=100):
            self.assertEqual(cache.read(3, False, lambda: {"value": 1})["status"], "fresh")
        def failed():
            raise ValueError("secret-marker")
        with patch.object(usage.time, "monotonic", return_value=140):
            self.assertEqual(cache.read(3, False, failed)["status"], "stale")
            self.assertIsNone(cache.read(4, False, failed)["data"])
        with patch.object(usage.time, "monotonic", return_value=150):
            self.assertEqual(cache.read(4, True, lambda: {"value": 2})["data"]["value"], 2)

    def test_official_request_keeps_credentials_on_one_origin(self):
        requests = []
        def receive(request):
            requests.append((str(request.url), request.headers.get_list("accept")))
            return httpx.Response(302, headers={"Location": "https://example.invalid/leak"}, text="secret-marker")
        client = httpx.Client(transport=httpx.MockTransport(receive), follow_redirects=True)
        snapshot = SimpleNamespace(account_id="fixture-account", access_token="fixture-token")
        with patch.object(usage.subscription_proxy, "url", return_value="http://fixture:7897"), patch.object(
            usage.pgstore, "PgOwnerStore"
        ) as store, patch.object(usage.subscription_proxy, "client", return_value=client):
            store.return_value.snapshot.return_value = snapshot
            with self.assertRaises(usage.QuotaHTTPError) as err:
                usage.fetch_quota()
            self.assertEqual(err.exception.status, 302)
            self.assertNotIn("secret-marker", str(err.exception))
            self.assertEqual(requests, [(usage.USAGE_URL, ["application/json"])])

    def test_requires_existing_proxy_before_owner(self):
        with patch.object(usage.subscription_proxy, "url", return_value=None), patch.object(usage.pgstore, "PgOwnerStore") as store:
            with self.assertRaises(ValueError):
                usage.fetch_quota()
            store.assert_not_called()


if __name__ == "__main__":
    unittest.main()
