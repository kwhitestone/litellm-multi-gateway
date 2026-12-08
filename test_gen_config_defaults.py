#!/usr/bin/env python3
"""gen_config.py 的 spec 级 default_max_tokens 自测（不连网、不起容器）。

覆盖：
  1. 不写 default_max_tokens 时生成结果与改前逐字节一致（无副作用）
  2. 写了 default_max_tokens 的条目输出 litellm_params.max_tokens，别的条目不带
  3. max_output_tokens（model_info 声明）与 default_max_tokens（线上默认值）互不替代
  4. 仓内 backends.yaml：恰好 8 条 glm 条目带 max_tokens: 131072，其余 56 条不带

线上行为（LiteLLM 1.98.0，mock 上游实测，见 docs/glm-max-output-20261208.md）：
  anthropic 线不传 max_tokens 时，网关用 AnthropicConfig.get_max_tokens_for_model(裸模型名)
  查内置价目表，查不到回退 DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS（默认 4096）；
  model_info.max_output_tokens 不参与；litellm_params.max_tokens 只在客户端未传时生效，
  客户端显式的 max_tokens / max_completion_tokens 仍然优先。

运行：python3 test_gen_config_defaults.py
"""
import re
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent / "litellm" / "profiles"))

import gen_config  # noqa: E402

REPO_BACKENDS = Path(__file__).resolve().parent / "litellm" / "profiles" / "backends.yaml"

BACKENDS = """\
backends:
  zai:
    api_base: https://example.invalid/anthropic
    key_env: Z_AI_API_KEY
    needs_vision: true
    models:
      glm:
        litellm_model: anthropic/glm-5.3
        max_output_tokens: 131072
        default_max_tokens: 131072
      glm-flash:
        litellm_model: anthropic/glm-5.3-flash
        needs_vision: false
  claude:
    api_base: https://example.invalid
    key_env: CLAUDE_CODE_KEY
    needs_vision: false
    models:
      claude-opus-5:
        litellm_model: anthropic/claude-opus-5
        max_output_tokens: 64000
    mapping:
      '*': claude-opus-5
"""


def _gen(text: str) -> str:
    with tempfile.TemporaryDirectory() as td:
        b = Path(td) / "backends.yaml"
        b.write_text(text, encoding="utf-8")
        return gen_config.gen_multi_yaml(gen_config.load_backends(b))


def _litellm_params(text: str) -> dict[str, dict]:
    cfg = yaml.safe_load(text)
    return {m["model_name"]: m["litellm_params"] for m in cfg["model_list"]}


class DefaultMaxTokensTest(unittest.TestCase):
    def test_noop_without_key(self):
        """没有任何条目写 default_max_tokens -> 与「删掉该键的等价配置」生成结果逐字节相同。"""
        with_key = _gen(BACKENDS)
        stripped = BACKENDS.replace("        default_max_tokens: 131072\n", "")
        self.assertNotEqual(stripped, BACKENDS)
        self.assertEqual(_gen(stripped), with_key.replace(", max_tokens: 131072", ""))
        # 删键后没有任何条目带 litellm_params.max_tokens
        self.assertFalse(any("max_tokens" in v for v in _litellm_params(_gen(stripped)).values()))

    def test_only_tagged_entry_gets_litellm_params_max_tokens(self):
        """写了键的条目 litellm_params.max_tokens == 键值；没写的条目没有这个字段。"""
        lp = _litellm_params(_gen(BACKENDS))
        self.assertEqual(lp["zai-glm"]["max_tokens"], 131072)
        self.assertNotIn("max_tokens", lp["zai-glm-flash"])
        self.assertNotIn("max_tokens", lp["claude-opus-5"])

    def test_model_info_and_litellm_params_are_independent(self):
        """max_output_tokens 只进 model_info，default_max_tokens 只进 litellm_params。"""
        text = _gen(BACKENDS)
        cfg = yaml.safe_load(text)
        by = {m["model_name"]: m for m in cfg["model_list"]}
        self.assertEqual(by["zai-glm"]["model_info"]["max_output_tokens"], 131072)
        self.assertEqual(by["zai-glm"]["litellm_params"]["max_tokens"], 131072)
        # 只声明上限、不设线上默认值的条目：有 model_info，无 litellm_params.max_tokens
        self.assertEqual(by["claude-opus-5"]["model_info"]["max_output_tokens"], 64000)
        self.assertNotIn("max_tokens", by["claude-opus-5"]["litellm_params"])
        # 两者都没写的条目连 model_info 段都不生成
        self.assertNotIn("model_info", by["zai-glm-flash"])

    def test_repo_backends_yaml_scope(self):
        """仓内真相源：恰好 8 条 glm 条目带 default_max_tokens，且与 max_output_tokens 同值。"""
        cfg = yaml.safe_load(REPO_BACKENDS.read_text(encoding="utf-8"))
        tagged = []
        for backend, b in cfg["backends"].items():
            for model, spec in b["models"].items():
                if "default_max_tokens" in spec:
                    tagged.append((backend, model, spec["default_max_tokens"], spec.get("max_output_tokens")))
                    self.assertIn("glm", model, f"{backend}/{model} 不应设置线上默认 max_tokens")
                    self.assertEqual(spec["default_max_tokens"], spec.get("max_output_tokens"))
        self.assertEqual(len(tagged), 8, tagged)
        lp = _litellm_params(_gen(REPO_BACKENDS.read_text(encoding="utf-8")))
        self.assertEqual(sum(1 for v in lp.values() if "max_tokens" in v), 8)
        self.assertEqual(len(lp), 64)

    def test_generated_line_shape(self):
        """生成行保持原有 flow 风格；max_tokens 追加在末尾，便于 diff 审阅。"""
        line = next(l for l in _gen(BACKENDS).splitlines() if "litellm_params" in l and "glm-5.3," in l)
        self.assertRegex(line, r"^\s+litellm_params: \{ model: anthropic/glm-5\.3, api_base: \S+, api_key: os\.environ/Z_AI_API_KEY, max_tokens: 131072 \}$")
        self.assertEqual(line.count("max_tokens"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
