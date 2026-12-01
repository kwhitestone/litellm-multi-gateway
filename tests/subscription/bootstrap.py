"""Import the packaged server entry point synchronously without starting a listener or DB."""

import hashlib
import json
import os
import runpy
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

root = Path(tempfile.mkdtemp())
os.environ.update(
    PRISMA_SCHEMA_PATH="/tmp/nonexistent-schema",
    BACKENDS_PATH="/tmp/fixture-backends.yaml",
    LITELLM_CONFIG_PATH="/tmp/fixture-config.yaml",
    GEN_CONFIG_PATH="/src/litellm/profiles/gen_config.py",
)
Path(os.environ["BACKENDS_PATH"]).write_text("backends: {}\n")
if sys.argv[1] in ("owner", "owner-pg"):
    os.environ.update(
        SUBSCRIPTION_OWNER_DIR=str(root),
        SUBSCRIPTION_VERIFIED_MODELS=json.dumps(["gpt-fixture-a"]),
        SUBSCRIPTION_APPROVED_REFS=json.dumps(
            {name: hashlib.sha256(name.encode()).hexdigest() for name in ("lbw-key", "djq-key", "wyl-key")}
        ),
    )
if sys.argv[1] == "owner-pg":
    os.environ["DATABASE_URL"] = "postgresql://127.0.0.1:9/fixture"
    with patch("manage.backends_store.load_on_boot"):
        app = runpy.run_path("/app/server.py")["app"]
    from manage.subscription_allowlist import PgAllowlist
    assert isinstance(app.state.subscription_allowlist, PgAllowlist)
else:
    app = runpy.run_path("/app/server.py")["app"]
if sys.argv[1] == "peer":
    # Disabled/prepared state: no refs/models -> no overlay, but the admin login entry exists.
    paths = {getattr(r, "path", "") for r in app.routes}
    assert "/manage/api/subscription/login" in paths and "/manage/subscription" in paths

from litellm.proxy.auth.user_api_key_auth import user_api_key_auth

assert (user_api_key_auth in app.dependency_overrides) == (sys.argv[1] in ("owner", "owner-pg"))
assert Path(os.environ["LITELLM_CONFIG_PATH"]).is_file()
assert "chatgpt/" not in Path(os.environ["LITELLM_CONFIG_PATH"]).read_text()
assert not list(root.iterdir())
print(
    json.dumps(
        {
            "entry": sys.argv[1],
            "native_auth_overlay": user_api_key_auth in app.dependency_overrides,
            "generated_config_has_subscription": False,
            "credential_files_created": 0,
        }
    )
)
