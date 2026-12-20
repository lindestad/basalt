"""Operator pricing is validated at startup and advertised through model discovery."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path

from serve import server
from serve.config import build_parser, model_settings, pricing_from_config


ROOT = Path(__file__).resolve().parents[2]
CARD = {"prompt": "0.00000015", "completion": 4.7e-7, "input_cache_read": "0.000000016",
        "input_cache_write": "0.0000002", "request": "0"}


class PricingConfig(unittest.TestCase):
    def test_optional_and_preserved_values(self):
        for cfg in ({}, {"pricing": None}, {"pricing": {}}):
            self.assertEqual(pricing_from_config(cfg), {})
        card = {**CARD, "cache_read": 0, "cache_write": "2e-7", "extension": {"unit": "example"}}
        self.assertEqual(pricing_from_config({"pricing": card}), card)

    def test_invalid_blocks_and_rates(self):
        for value in (False, True, 0, "", [], [CARD]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "pricing: expected an object"):
                pricing_from_config({"pricing": value})
        for key in (*CARD, "cache_read", "cache_write"):
            for value in (-1, "-0.1", True, False, None, [], {}, "", "oops", "NaN", "sNaN", "Infinity",
                          "-Infinity", float("nan"), float("inf")):
                with self.subTest(key=key, value=value), self.assertRaisesRegex(
                        ValueError, rf"pricing\.{key}: expected a finite, nonnegative"):
                    pricing_from_config({"pricing": {key: value}})

    def test_zero_and_scientific_notation(self):
        for value in (0, 0.0, "0", "0.0", "1.5e-7"):
            card = {key: value for key in CARD}
            self.assertEqual(pricing_from_config({"pricing": card}), card)

    def test_bad_pricing_stops_before_loading_model(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"models": [{"model": "absent.basalt"}], "pricing": {"prompt": -1}}))
            result = subprocess.run([sys.executable, "-m", "serve.server", "--config", str(path),
                                     "--engine-bin", "bin/basalt"],
                                    cwd=ROOT, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 2)
        self.assertIn("pricing.prompt", result.stderr)
        self.assertNotIn("absent.basalt:", result.stderr)

    def test_server_alias_requires_one_model(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"models": [{"model": "a.basalt"}, {"model": "b.basalt"}],
                                        "server": {"model-alias": ["extra"]}}))
            with self.assertRaisesRegex(ValueError, "model-alias requires a single model"):
                model_settings(build_parser(), ["--config", str(path)])

    def test_config_metadata_is_not_an_engine_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"models": [{"model": "a.basalt"}], "pricing": CARD, "engine": {"max-context": 262144}}))
            args, _, file_words, cli_words = model_settings(build_parser(), ["--config", str(path)])[0]
        self.assertEqual(args.pricing, CARD)
        self.assertEqual(file_words, ["--max-context", "262144"])
        self.assertEqual(cli_words, [])


class PricingHTTP(unittest.TestCase):
    def listings(self, pricing, aliases=None):
        bodies = {}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            config = {"server": {"mock-engine": True, "port": 0},
                      "models": [{"model": "a.basalt", "alias": "local-qwen"}], **pricing}
            if aliases:
                config["server"]["model-alias"] = aliases
            path.write_text(json.dumps(config))
            args, argv, file_words, cli_words = model_settings(build_parser(), ["--config", str(path)])[0]
            cfg = server.check_model(args, file_words, cli_words, argv, None, None)
            svc = server.build_model(args, cfg, None, False, None)
            svc.api_key = "pricing-test-key"
            httpd = server.serve(svc, host="127.0.0.1", port=0)
            try:
                for endpoint in ("/models", "/v1/models"):
                    request = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}{endpoint}",
                                                     headers={"Authorization": "Bearer pricing-test-key"})
                    with urllib.request.urlopen(request, timeout=5) as response:
                        body = json.load(response)
                        for row in body["data"] + body["models"]:
                            row.pop("created")
                        bodies[endpoint] = json.dumps(body)
                if aliases:
                    request = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/props?model={aliases[0]}",
                                                     headers={"Authorization": "Bearer pricing-test-key"})
                    with urllib.request.urlopen(request, timeout=5) as response:
                        self.assertEqual(response.status, 200)
                    payload = json.dumps({"model": aliases[0], "messages": [{"role": "user", "content": "hello"}],
                                          "max_tokens": 64}).encode()
                    request = urllib.request.Request(f"http://127.0.0.1:{httpd.server_address[1]}/v1/chat/completions",
                                                     payload, {"Authorization": "Bearer pricing-test-key",
                                                               "Content-Type": "application/json"})
                    with urllib.request.urlopen(request, timeout=5) as response:
                        self.assertEqual(response.status, 200)
            finally:
                httpd.shutdown()
                httpd.server_close()
        return bodies

    def test_absent_null_and_empty_keep_listing_identical(self):
        baseline = self.listings({})
        for pricing in ({"pricing": None}, {"pricing": {}}):
            self.assertEqual(self.listings(pricing), baseline)
        self.assertEqual(baseline["/models"], baseline["/v1/models"])
        self.assertNotIn("pricing", json.loads(baseline["/models"])["data"][0])

    def test_pricing_is_advertised_for_served_alias(self):
        for card in (CARD, {"prompt": 0, "completion": "0"}, {"cache_read": "1.6e-8", "extension": [1]}):
            bodies = self.listings({"pricing": card})
            self.assertEqual(bodies["/models"], bodies["/v1/models"])
            model = json.loads(bodies["/models"])["data"][0]
            self.assertEqual(model["id"], "local-qwen")
            self.assertEqual(model["pricing"], card)

    def test_aliases_advertise_rates_and_accept_requests(self):
        bodies = self.listings({"pricing": CARD}, aliases=["hermes-qwen", "local-qwen", "hermes-qwen"])
        models = json.loads(bodies["/v1/models"])["data"]
        self.assertEqual([model["id"] for model in models], ["local-qwen", "hermes-qwen"])
        self.assertTrue(all(model["pricing"] == CARD for model in models))


if __name__ == "__main__":
    unittest.main()
