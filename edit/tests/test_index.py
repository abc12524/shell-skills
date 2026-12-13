import os
import tempfile
import unittest

import _bootstrap  # noqa: F401
from edit._script_impl import script_editor


class _Env:
    def __init__(self, **kw):
        self.kw = kw
        self.old = {}

    def __enter__(self):
        for k, v in self.kw.items():
            self.old[k] = os.environ.get(k)
            os.environ[k] = str(v)
        return self

    def __exit__(self, *exc):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = tempfile.TemporaryDirectory()
        self.addCleanup(self.cache.cleanup)
        self.env = _Env(EDIT_INDEX_DIR=self.cache.name, EDIT_CACHE="0")
        self.env.__enter__()
        self.addCleanup(self.env.__exit__)

    def _write(self, name, text):
        path = os.path.join(self.tmp.name, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return path

    def _read(self, name):
        with open(os.path.join(self.tmp.name, name), encoding="utf-8") as f:
            return f.read()

    def test_file_id_is_short_and_usable(self):
        path = self._write("a.py", "x = 1\n")
        body = script_editor(action="read", path=path)["result"]
        self.assertEqual(len(body["file_id"]), 12)
        self._write("a.py", "x = 2\n")
        bad = script_editor(action="edit", path=path, old_code="x = 2", new_code="x = 3",
                            expected_sha256=body["file_id"])
        self.assertEqual(bad["code"], "stale_file")
        # 短 id 长度不足 8 位不参与前缀匹配
        tiny = script_editor(action="edit", path=path, old_code="x = 2", new_code="x = 3",
                             expected_sha256="ab")
        self.assertEqual(tiny["code"], "stale_file")

    def test_search_across_files(self):
        self._write("a.py", "class Greeter:\n    def hello(self):\n        pass\n")
        self._write("b.py", "def other():\n    return 1\n")
        res = script_editor(action="search", path=self.tmp.name, symbol="Greeter")
        self.assertEqual(res["status"], "ok", res)
        rows = res["result"]["symbols"]
        self.assertEqual(rows[0]["file"], "a.py")
        self.assertIn("class Greeter", rows[0]["signature"])
        # 目录本身不是可读文件，search 必须走索引而不是 read_file
        self.assertEqual(res["result"]["files_indexed"], 2)

    def test_references(self):
        self._write("a.py", "def target():\n    return 1\n")
        self._write("b.py", "from a import target\n\ndef run():\n    return target()\n")
        res = script_editor(action="references", path=self.tmp.name, symbol="target")
        self.assertEqual(res["status"], "ok", res)
        files = [r["file"] for r in res["result"]["references"]]
        self.assertIn("a.py", files)
        self.assertIn("b.py", files)
        self.assertTrue(any(r["snippet"].startswith("return target()")
                            or "target()" in r["snippet"]
                            for r in res["result"]["references"]))

    def test_cross_file_rename_and_dry_run(self):
        self._write("a.py", "def greet():\n    return 1\n")
        self._write("b.py", "from a import greet\n\ndef run():\n    return greet()\n")
        dry = script_editor(action="rename_symbol", path=self.tmp.name,
                            symbol="greet", new_name="hello", dry_run=True)
        self.assertEqual(dry["status"], "ok", dry)
        self.assertEqual(dry["result"]["files_changed"], 2)
        self.assertIn("greet", self._read("a.py"))
        res = script_editor(action="rename_symbol", path=self.tmp.name,
                            symbol="greet", new_name="hello")
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("def hello", self._read("a.py"))
        self.assertIn("from a import hello", self._read("b.py"))
        self.assertIn("hello()", self._read("b.py"))

    def test_cross_file_rename_rolls_back_on_write_error(self):
        a = self._write("a.py", "def greet():\n    return 1\n")
        b = self._write("b.py", "from a import greet\n\ndef run():\n    return greet()\n")
        before_a = self._read("a.py")
        before_b = self._read("b.py")
        import edit._script_impl as impl
        orig = impl.write_file
        state = {"n": 0}

        def flaky(path, text, enc, nl):
            state["n"] += 1
            if state["n"] == 2:
                return "simulated failure"
            return orig(path, text, enc, nl)

        impl.write_file = flaky
        try:
            res = script_editor(action="rename_symbol", path=self.tmp.name,
                                symbol="greet", new_name="hello")
        finally:
            impl.write_file = orig
        self.assertEqual(res["code"], "io_error")
        self.assertEqual(self._read("a.py"), before_a)
        self.assertEqual(self._read("b.py"), before_b)

    def test_cross_file_rename_missing_symbol(self):
        self._write("a.py", "def greet():\n    return 1\n")
        res = script_editor(action="rename_symbol", path=self.tmp.name,
                            symbol="missing", new_name="other")
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["code"], "symbol_not_found")


class SafetyAndParserTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = tempfile.TemporaryDirectory()
        self.addCleanup(self.cache.cleanup)

    def _write(self, name, text):
        path = os.path.join(self.tmp.name, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        return path

    def test_edit_root_blocks_outside_writes(self):
        inside = os.path.join(self.tmp.name, "repo")
        outside = os.path.join(self.tmp.name, "outside.py")
        os.makedirs(inside)
        with open(outside, "w", encoding="utf-8") as f:
            f.write("x = 1\n")
        with _Env(EDIT_ROOT=inside):
            res = script_editor(action="edit", path=outside, old_code="x = 1",
                                new_code="x = 2")
        self.assertEqual(res["code"], "outside_root")
        with open(outside, encoding="utf-8") as f:
            self.assertEqual(f.read(), "x = 1\n")

    def test_write_size_guard(self):
        path = self._write("big.py", "x = " + "1" * 40 + "\n")
        with _Env(EDIT_MAX_WRITE_BYTES="10"):
            res = script_editor(action="edit", path=path, old_code="x = " + "1" * 40,
                                new_code="x = 2")
        self.assertEqual(res["code"], "file_too_large")

    def test_token_level_fuzzy_match(self):
        path = self._write("a.py", "def f():\n    x = foo(1,\n            2)\n")
        res = script_editor(action="edit", path=path, old_code="x = foo(1, 2)",
                            new_code="x = bar(1, 2)")
        self.assertEqual(res["status"], "ok", res)
        with open(path, encoding="utf-8") as f:
            self.assertIn("bar", f.read())

    def test_js_regex_does_not_break_outline(self):
        path = self._write("a.js", "const re = /[}{]/g;\nfunction f() {\n  return 1;\n}\n")
        res = script_editor(action="outline", path=path)
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("function f", res["result"]["result"])
        self.assertNotIn("warning", res["result"])

    def test_js_template_interpolation_is_renamed(self):
        root = os.path.join(self.tmp.name, "web")
        os.makedirs(root)
        with open(os.path.join(root, "a.js"), "w", encoding="utf-8") as f:
            f.write("export function greet() { return 1; }\n")
        with open(os.path.join(root, "b.ts"), "w", encoding="utf-8") as f:
            f.write('import { greet } from "./a";\nconst s = `x ${greet()}`;\n')
        res = script_editor(action="rename_symbol", path=root, symbol="greet", new_name="hello")
        self.assertEqual(res["status"], "ok", res)
        with open(os.path.join(root, "b.ts"), encoding="utf-8") as f:
            self.assertIn("${hello()}", f.read())

    def test_kotlin_triple_quote_keeps_following_symbols(self):
        path = self._write("a.kt",
                           'val s = """{\nclass Fake {\n}"""\n\nfun real(): Int {\n    return 1\n}\n')
        res = script_editor(action="outline", path=path)
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("real", res["result"]["result"])

    def test_unbalanced_braces_warns(self):
        path = self._write("a.js", "function f() {\n  return 1;\n")
        res = script_editor(action="outline", path=path)
        self.assertEqual(res["status"], "ok", res)
        self.assertIn("warning", res["result"])
        self.assertIn("未配平", res["result"]["warning"])
