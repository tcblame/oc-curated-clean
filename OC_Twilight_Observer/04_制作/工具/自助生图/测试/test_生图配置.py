from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


TOOL_DIR = Path(__file__).resolve().parents[2]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from 生图配置 import DEFAULT_ENV_PATH, load_image_env


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


RUNNER = load_module("image_config_legacy_runner", TOOL_DIR / "自助生图" / "自助生图.py")
RENDERER = load_module(
    "image_config_official_renderer",
    TOOL_DIR.parents[2] / ".agents" / "skills" / "openai-4k" / "scripts" / "render.py",
)


class ImageConfigTests(unittest.TestCase):
    def test_one_env_parses_distinct_provider_keys_and_common_dotenv_syntax(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env.local"
            path.write_text(
                '\ufeff# Local only\nexport OPENAI_API_KEY="fixture-official" # owner\'s key\n'
                "AI_PAI_API_KEY='fixture-aipai'\nBOFT_API_KEY=fixture-boft # independent\n",
                encoding="utf-8",
            )
            self.assertEqual(load_image_env(path), {
                "OPENAI_API_KEY": "fixture-official",
                "AI_PAI_API_KEY": "fixture-aipai",
                "BOFT_API_KEY": "fixture-boft",
            })

    def test_invalid_assignments_and_duplicates_do_not_echo_values(self):
        for source in (
            "OPENAI_API_KEY=fixture-private-value\nOPENAI_API_KEY=second-private-value\n",
            "fixture-private-value\n",
            'OPENAI_API_KEY="fixture-private-value\n',
        ):
            with self.subTest(source_kind=source[:3]), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / ".env.local"
                path.write_text(source)
                with self.assertRaises(ValueError) as error:
                    load_image_env(path)
                self.assertNotIn("private-value", str(error.exception))

    def test_env_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target"
            target.write_text("OPENAI_API_KEY=fixture-private-value\n")
            alias = Path(directory) / "alias"
            alias.symlink_to(target)
            with self.assertRaises(ValueError):
                load_image_env(alias)

    def test_official_has_no_fallback_to_process_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            absent = Path(directory) / ".env.local"
            with mock.patch.object(RENDERER, "KEY_FILE", absent), mock.patch.dict(
                os.environ, {"OPENAI_API_KEY": "sk-" + "test-process-only"}
            ):
                with self.assertRaises(ValueError):
                    RENDERER.read_key()

    def test_official_reads_its_own_key_from_shared_env(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".env.local"
            official = "sk-" + "test-official"
            path.write_text(f"OPENAI_API_KEY={official}\nAI_PAI_API_KEY=fixture-aipai\n")
            with mock.patch.object(RENDERER, "KEY_FILE", path):
                self.assertEqual(RENDERER.read_key(), official)

    def test_legacy_sdk_receives_ai_pai_pair_without_using_official_key(self):
        env = {
            "OPENAI_API_KEY": "fixture-official",
            "OPENAI_BASE_URL": "https://api.openai.com/v1",
            "AI_PAI_API_KEY": "fixture-aipai",
            "AI_PAI_BASE_URL": "https://aipais.de/v1",
        }
        child, secrets = RUNNER.build_child_environment(env, "off", dry_run=False)
        self.assertEqual(child["OPENAI_API_KEY"], "fixture-aipai")
        self.assertEqual(child["OPENAI_BASE_URL"], "https://aipais.de/v1")
        self.assertNotIn("fixture-official", secrets)
        env.pop("AI_PAI_API_KEY")
        with self.assertRaises(RUNNER.ConfigError):
            RUNNER.build_child_environment(env, "off", dry_run=False)

    def test_explicit_legacy_env_keeps_its_original_pair(self):
        child, _ = RUNNER.build_child_environment({
            "OPENAI_API_KEY": "fixture-legacy",
            "OPENAI_BASE_URL": "https://aipais.de/v1",
        }, "off", dry_run=False)
        self.assertEqual(child["OPENAI_API_KEY"], "fixture-legacy")

    def test_boft_cli_reads_shared_env_without_env_argument(self):
        boft = load_module("image_config_boft", TOOL_DIR / "自助生图" / "BOFT直连生图.py")
        with (
            mock.patch.object(boft, "load_dotenv", return_value={"BOFT_API_KEY": "fixture-boft"}) as read,
            mock.patch.object(boft, "generate", return_value={"outputs": []}) as generate,
            mock.patch("builtins.print"),
        ):
            self.assertEqual(boft.main(["--prompt", "plain landscape"]), 0)
            read.assert_called_once_with(DEFAULT_ENV_PATH)
            self.assertEqual(generate.call_args.kwargs["env"], {"BOFT_API_KEY": "fixture-boft"})


if __name__ == "__main__":
    unittest.main()
