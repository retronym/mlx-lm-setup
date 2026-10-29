import os, tempfile, unittest
from unittest import mock
from pathlib import Path
from gateway.catalog import CatalogError, load, parse

BASE = Path("/base")
OK = {
    "gateway": {"memory_budget_gb": 28, "default_llm": "a"},
    "backends": {
        "a": {"adapter": "mlx_lm", "python": "/py/bin/python", "model": "org/model", "est_mem_gb": 10, "ttl_s": 60},
        "b": {"adapter": "jevstyle", "python": "venv/bin/python", "model_dir": "models/j", "est_mem_gb": 3},
        "c": {"adapter": "openjev_nli", "python": "venv/bin/python", "root": "models/o", "subfolder": "sf", "est_mem_gb": 9},
        "d": {"adapter": "command", "command": ["serve", "--port", "{port}"], "kind": "llm", "est_mem_gb": 1, "pinned": True},
    },
}


def bad(**patch):
    import copy
    d = copy.deepcopy(OK)
    for path, v in patch.items():
        cur = d
        *ks, last = path.split("__")
        for k in ks:
            cur = cur[k]
        if v is None:
            cur.pop(last, None)
        else:
            cur[last] = v
    return d


class CatalogTests(unittest.TestCase):
    def test_ok_and_ports_and_commands(self):
        c = parse(OK, BASE)
        self.assertEqual([s.port for s in c.backends.values()], [18101, 18102, 18103, 18104])
        a, b, _, d = c.backends.values()
        self.assertEqual(a.command(), ["/py/bin/python", "-m", "mlx_lm.server", "--model", "org/model", "--host", "127.0.0.1", "--port", "18101"])
        self.assertEqual(b.python, "/base/venv/bin/python")                       # relative paths resolve against the catalog dir
        self.assertIn("/base/models/j", b.command())
        self.assertEqual(d.command(), ["serve", "--port", "18104"])               # {port} substituted
        self.assertTrue(d.pinned)
        self.assertEqual((a.kind, b.kind, d.kind), ("llm", "decision", "llm"))

    def test_adding_a_model_is_config_only(self):
        d = bad()
        d["backends"]["gpt-oss"] = {"adapter": "mlx_lm", "python": "/py", "model": "x/y", "est_mem_gb": 13}
        self.assertIn("gpt-oss", parse(d, BASE).backends)

    def test_errors(self):
        for patch, frag in [
            ({"backends__a__adapter": "nope"}, "is not one of"),
            ({"backends__a__model": None}, "missing required keys ['model']"),
            ({"backends__a__est_mem_gb": None}, "est_mem_gb is required"),
            ({"backends__a__est_mem_gb": "10"}, "expected int/float"),
            ({"backends__a__est_mem_gb": 99}, "exceeds the whole memory budget"),
            ({"backends__a__ttl_s": -1}, "ttl_s must be >= 0"),
            ({"backends__a__surprise": 1}, "unknown keys ['surprise']"),
            ({"backends__d__command": []}, "non-empty list"),
            ({"gateway__host": "0.0.0.0"}, "loopback"),
            ({"gateway__default_llm": "b"}, "must name an llm backend"),
            ({"gateway__typo": 1}, "unknown keys"),
            ({"gateway__room_timeout_s": 0}, "room_timeout_s must be a positive number"),
            ({"gateway__min_free_pct": 100}, "min_free_pct must be an integer"),
            ({"gateway__pressure_eviction": "yes"}, "pressure_eviction must be true or false"),
            ({"backends__a__start_timeout_s": 0}, "start_timeout_s must be > 0"),
            ({"backends__a__concurrency": 0}, "concurrency must be >= 1"),
        ]:
            with self.subTest(patch=patch):
                with self.assertRaises(CatalogError) as cm:
                    parse(bad(**patch), BASE)
                self.assertIn(frag, str(cm.exception))

    def test_shipped_gateway_toml_is_valid(self):
        c = load(Path(__file__).resolve().parents[2] / "gateway.toml")
        self.assertLessEqual({"qwen3-coder", "openjev-4b", "jevstyle-2b"}, set(c.backends))   # the catalog grows; don't pin the set
        self.assertEqual(c.gateway.port, 8090)

    def test_public_url_from_the_environment(self):
        with mock.patch.dict(os.environ, {"MLX_LOCAL_MODEL_SERVER_URL": ""}):
            self.assertEqual(parse(OK, BASE).gateway.url, "http://127.0.0.1:8090")
        with mock.patch.dict(os.environ, {"MLX_LOCAL_MODEL_SERVER_URL": "https://mlxlocal.localhost/"}):
            self.assertEqual(parse(OK, BASE).gateway.url, "https://mlxlocal.localhost")
        for url in ("https://evil.example", "https://mlxlocal.localhost/x", "ftp://mlxlocal.localhost", "mlxlocal.localhost"):
            with mock.patch.dict(os.environ, {"MLX_LOCAL_MODEL_SERVER_URL": url}), self.assertRaises(CatalogError, msg=url):
                parse(OK, BASE)

    def test_defaults_and_overrides(self):
        d = bad(**{"backends__a__start_timeout_s": 5, "backends__a__concurrency": 2})
        c = parse(d, BASE)
        a, b = list(c.backends.values())[:2]
        self.assertEqual((a.start_timeout_s, a.concurrency), (5, 2))
        self.assertEqual((b.start_timeout_s, b.concurrency), (180, 1))

    def test_aliases_and_find(self):
        d = bad(**{"backends__b__aliases": ["decider"]})
        c = parse(d, BASE)
        self.assertEqual(c.find("decider", "decision").name, "b")
        self.assertEqual(c.find("org/model", "llm").name, "a")             # an mlx_lm model id is an implicit alias
        self.assertEqual(c.find(None, "llm").name, "a")                    # default_llm
        self.assertEqual(c.find(None, "nli").name, "c")                    # first backend of the kind
        with self.assertRaises(ValueError):
            c.find("b", "llm")                                             # right name, wrong kind
        with self.assertRaises(KeyError):
            c.find("nope", "llm")

    def test_duplicate_alias_rejected(self):
        with self.assertRaises(CatalogError) as cm:
            parse(bad(**{"backends__b__aliases": ["a"]}), BASE)
        self.assertIn("used by both", str(cm.exception))

    def test_pinned_backends_cannot_exceed_the_budget(self):
        d = bad(**{"gateway__memory_budget_gb": 12, "backends__a__pinned": True, "backends__c__pinned": True})   # a (10) + c (9) + d (1, pinned in the fixture)
        with self.assertRaises(CatalogError) as cm:
            parse(d, BASE)
        self.assertIn("pinned backends need 20", str(cm.exception))

    def test_pressure_settings_have_sane_defaults(self):
        g = parse(OK, BASE).gateway
        self.assertEqual((g.room_timeout_s, g.pressure_eviction, g.swap_growth_gb, g.min_free_pct), (20.0, True, 1.0, 12))

    def test_invalid_toml(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "x.toml"; p.write_text("[gateway\n")
            with self.assertRaises(CatalogError):
                load(p)


if __name__ == "__main__":
    unittest.main()


class SpeechAdapterTests(unittest.TestCase):
    def parse(self, **b):
        return parse({"backends": {"v": {"adapter": "mlx_audio_tts", "python": "py", "model": "org/tts", "est_mem_gb": 2, **b}}}, Path("/base"))

    def test_tts_command_and_default_directories(self):
        s = self.parse(voice="af_heart", voices=["af_heart", "bm_george"]).backends["v"]
        self.assertEqual(s.kind, "tts")
        cmd = s.command()
        self.assertEqual(cmd[cmd.index("--output-dir") + 1], "/base/data/audio")
        self.assertEqual(cmd[cmd.index("--refs-dir") + 1], "/base/data/voices")
        self.assertEqual(cmd[cmd.index("--voice") + 1], "af_heart")
        self.assertEqual(s.options["voices"], ["af_heart", "bm_george"])

    def test_mflux_image_adapter(self):
        b = {"adapter": "mflux_image", "python": "py", "family": "flux2", "config": "flux2_klein_4b", "quantize": 8, "steps": 4, "est_mem_gb": 12}
        s = parse({"backends": {"i": b}}, Path("/base")).backends["i"]
        self.assertEqual(s.kind, "image")
        cmd = s.command()
        self.assertTrue(cmd[1].endswith("image_server.py"))
        self.assertEqual([cmd[cmd.index(f) + 1] for f in ("--family", "--config", "--quantize", "--steps", "--output-dir")],
                         ["flux2", "flux2_klein_4b", "8", "4", "/base/data/images"])
        with self.assertRaises(CatalogError):
            parse({"backends": {"i": {**b, "family": "sd"}}}, Path("/base"))

    def test_mlx_lm_score_adapter(self):
        s = parse({"backends": {"s": {"adapter": "mlx_lm_score", "python": "py", "model": "org/llm", "est_mem_gb": 17}}}, Path("/base")).backends["s"]
        self.assertEqual(s.kind, "score")
        cmd = s.command()
        self.assertTrue(cmd[1].endswith("lmscore_server.py"))
        self.assertEqual(cmd[cmd.index("--model") + 1], "org/llm")

    def test_search_adapter(self):
        s = parse({"backends": {"q": {"adapter": "search", "python": "py", "index_dir": "pipelines/search", "est_mem_gb": 4}}}, Path("/base")).backends["q"]
        self.assertEqual(s.kind, "search")
        cmd = s.command()
        self.assertTrue(cmd[1].endswith("search_server.py"))
        self.assertEqual(cmd[cmd.index("--index-dir") + 1], "/base/pipelines/search")
        self.assertNotIn("--config-dir", cmd)                                                         # defaults to <index_dir>/config
        s = parse({"backends": {"q": {"adapter": "search", "python": "py", "index_dir": "i", "config_dir": "elsewhere/cfg", "est_mem_gb": 4}}}, Path("/base")).backends["q"]
        self.assertEqual(s.command()[s.command().index("--config-dir") + 1], "/base/elsewhere/cfg")

    def test_stt_and_validation(self):
        s = parse({"backends": {"w": {"adapter": "mlx_audio_stt", "python": "py", "model": "org/stt", "est_mem_gb": 3}}}, Path("/base")).backends["w"]
        self.assertEqual(s.kind, "stt")
        self.assertIn("--audio-dir", s.command())
        with self.assertRaises(CatalogError):
            self.parse(voices="af_heart")
        with self.assertRaises(CatalogError):
            self.parse(nonsense=1)
