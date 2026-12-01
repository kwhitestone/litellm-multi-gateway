"""Owner configuration is an explicit set of verified GPT slugs, with no default."""

from manage import subscription_owner as owner

parse = getattr(owner, "model_routes", None)
assert callable(parse), "owner still has a fixed model"
for invalid in (
    None,
    [],
    "gpt-fixture",
    ["gpt-x", "gpt-x"],
    ["*"],
    ["openai/gpt-x"],
    ["gpt-x?url=x"],
    [None],
):
    try:
        parse(invalid)
    except ValueError:
        pass
    else:
        raise AssertionError("invalid model list accepted")
routes = parse(["gpt-fixture-a", "gpt-fixture-b"])
assert set(routes) == {"codex_subscription-gpt-fixture-a", "codex_subscription-gpt-fixture-b"}
assert len(set(routes.values())) == 2
print("CHECK explicit_model_config")
