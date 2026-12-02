"""Offline HTTP contracts using disposable credentials and an in-process ASGI app."""
import os
import secrets
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ["GATEWAY_MASTER_KEY"] = secrets.token_urlsafe()
from manage import auth, routes

ROOT = "https://gateway.test"
ORIGIN = {"Origin": ROOT}
FORM = "/manage/login"
API = "/manage/api/login"
app = FastAPI()
app.include_router(routes.router)


class LoginTests(unittest.TestCase):
    def setUp(self):
        self.password = secrets.token_urlsafe()
        self.user = "管理員"
        self.enterContext(patch.dict(os.environ, UI_USERNAME=self.user, UI_PASSWORD=self.password))
        self.audit = self.enterContext(patch.object(routes.audit, "log_login"))
        self.web = self.enterContext(TestClient(app, base_url=ROOT, follow_redirects=False))
        auth._login_failures.clear()

    def submit(self, **extra):
        return self.web.post(FORM, data={"username": self.user, "password": self.password, **extra}, headers=ORIGIN)

    def test_form_and_session(self):
        page = self.web.get(FORM).text
        for attr in ('name="username"', 'autocomplete="username"', 'name="password"', 'autocomplete="current-password"', 'method="post"'):
            self.assertIn(attr, page)
        self.assertNotIn('name="key"', page)
        r = self.submit(next="/manage/subscription")
        self.assertEqual((r.status_code, r.headers.get("location")), (303, "/manage/subscription"))
        cookie = r.headers["set-cookie"].lower()
        for flag in ("httponly", "secure", "samesite=lax", "path=/manage", f"max-age={auth.SESSION_TTL}"):
            self.assertIn(flag, cookie)
        self.assertTrue(auth.verify_session(self.web.cookies[auth.COOKIE_NAME]))
        self.assertNotIn("token", self.web.cookies)
        self.assertEqual(self.web.post("/manage/logout", headers=ORIGIN).status_code, 302)
        self.assertNotIn(auth.COOKIE_NAME, self.web.cookies)

    def test_indistinguishable_denials_and_missing_configuration(self):
        outcomes = []
        for user, password in ((self.user,"wrong"), ("other",self.password), ("",""), (self.user,""), ("",self.password), ("ordinary","user-password")):
            r = self.submit(username=user, password=password)
            outcomes.append((r.status_code, r.text))
            self.assertNotIn("set-cookie", r.headers)
        self.assertEqual(len(set(outcomes)), 1)
        self.assertEqual(outcomes[0][0], 401)
        self.assertNotIn(self.user, outcomes[0][1])
        self.assertNotIn(self.password, outcomes[0][1]+str(self.audit.call_args_list))
        for name in ("UI_USERNAME", "UI_PASSWORD"):
            with patch.dict(os.environ):
                del os.environ[name]
                self.assertNotIn("set-cookie", self.submit().headers)
        with patch.object(auth, "MASTER_KEY", ""):
            self.assertNotIn("set-cookie", self.submit().headers)

    def test_legacy_key_and_authorization(self):
        self.assertIn('name="key"', self.web.get(FORM+"?method=key").text)
        for body in ({"key":self.password}, {"key":"普通用户"}, {"key":auth.MASTER_KEY,"username":"other"}):
            self.assertEqual(self.web.post(API,json=body).status_code,401)
        self.assertEqual(self.web.post("/manage/api/new",json={}).status_code,302)
        self.assertEqual(self.web.post(API,json={"key":auth.MASTER_KEY}).status_code,200)
        self.assertTrue(auth.verify_session(self.web.cookies[auth.COOKIE_NAME]))
        self.assertEqual(self.web.post("/manage/logout",headers={"Origin":"https://other.test"}).status_code,403)

    def test_local_redirect_and_origin(self):
        for target in ("https://other.test/", "//other.test/", "/manage/../other", "invalid", "/manage/%2f", "<b>"):
            r=self.submit(next=target)
            self.assertEqual(r.headers.get("location"), "/manage/")
        for headers in ({"Origin":"https://other.test"},{"Sec-Fetch-Site":"same-site"},{}):
            self.assertEqual(self.web.post(FORM,data={"username":self.user,"password":self.password},headers=headers).status_code,403)
        self.assertEqual(self.web.post(API,json={"key":auth.MASTER_KEY},headers={"Origin":"null"}).status_code,403)

    def test_session_expiry_and_scope(self):
        self.assertFalse(auth.verify_session(auth.sign_session(int(auth.time.time()) - 1)))
        self.assertFalse(auth.verify_session("invalid"))
        with patch.object(auth, "MASTER_KEY", ""):
            self.assertFalse(auth.verify_session(auth.sign_session(int(auth.time.time()) + 99)))
        self.web.cookies.set("token", secrets.token_urlsafe())
        self.assertEqual(self.web.post("/manage/api/new", json={}).status_code, 302)
        r = self.web.post(FORM + "?method=key", data={"key": auth.MASTER_KEY}, headers=ORIGIN)
        self.assertEqual(r.status_code, 303)
        self.assertEqual(self.web.post("/manage/api/delete", json={}, headers={"Origin": "null"}).status_code, 403)
        for target in ("<b>", "//external.test/"):
            self.assertNotIn(target, self.web.post(FORM, data={"next": target}, headers=ORIGIN).text)

    def test_rate_limit_storage_bound(self):
        for i in range(1024):
            peer = str(i)
            self.assertFalse(auth.login_limited(peer))
            auth.record_login_failure(peer)
        self.assertTrue(auth.login_limited("additional"))
        self.assertEqual(len(auth._login_failures), 1024)
        with patch("manage.auth.time.monotonic", return_value=auth.time.monotonic()+61):
            self.assertFalse(auth.login_limited("additional"))
            self.assertEqual(len(auth._login_failures), 0)

    def test_bounded_login_limit(self):
        for _ in range(10):
            self.assertEqual(self.submit(password="wrong").status_code,401)
        self.assertEqual(self.web.post(API,json={"key":auth.MASTER_KEY}).status_code,429)
        self.assertEqual(self.web.get(FORM).status_code,200)
        with patch("manage.auth.time.monotonic",return_value=auth.time.monotonic()+61):
            self.assertEqual(self.submit().status_code,303)


if __name__ == "__main__":
    unittest.main()
