"""Native browser regression for Origin on form navigation. Uses only loopback."""
import os
import secrets
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parents[1]
password = secrets.token_urlsafe()
server = """
import os, uvicorn
from fastapi import Depends, FastAPI
from manage import auth, routes
app = FastAPI()
app.include_router(routes.router)
@app.get("/manage/subscription", dependencies=[Depends(auth.require_session)])
def subscription():
    return {"ok": True}
uvicorn.run(app, fd=int(os.environ["TEST_FD"]), log_level="error", access_log=False)
"""
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    run = subprocess.Popen([os.environ.get("ASGI_PYTHON", sys.executable), "-c", server],
                           cwd=root, pass_fds=(listener.fileno(),), env={
                               "TEST_FD": str(listener.fileno()), "UI_USERNAME": "fixture",
                               "UI_PASSWORD": password, "GATEWAY_MASTER_KEY": secrets.token_urlsafe(),
                               "PYTHONDONTWRITEBYTECODE": "1",
                           }, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                with urllib.request.urlopen(base + "/manage/login", timeout=1):
                    break
            except OSError:
                if run.poll() is not None:
                    raise RuntimeError("ASGI fixture exited")
                time.sleep(0.1)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("CHROMIUM"))
            page = browser.new_page()
            page.goto(base + "/manage/login?next=/manage/subscription")
            page.get_by_label("管理员账号").fill("fixture")
            page.get_by_label("密码", exact=True).fill(password)
            with page.expect_response(lambda r: r.request.method == "POST") as result:
                page.get_by_role("button", name="登录").click()
            assert result.value.status == 303, result.value.status
            page.wait_for_url(base + "/manage/subscription")
            assert page.locator("body").inner_text().strip() == '{"ok":true}'
            browser.close()
    finally:
        run.terminate()
        run.wait(timeout=10)
print("Native browser login passed")
