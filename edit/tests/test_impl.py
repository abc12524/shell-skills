import os
import tempfile
import time
import unittest

import _bootstrap  # noqa: F401
from edit._script_impl import (_DeadlineExceeded, _check_deadline, _deadline,
                                 script_editor)
from edit.skill import run


class ScriptEditorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _write(self, name, text, enc="utf-8"):
        path = os.path.join(self.tmp.name, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding=enc, newline="") as f:
            f.write(text)
        return path

    def _read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def test_read_symbol(self):
        path = self._write("a.py", "def f():\n    return 1\n")
        result = script_editor(action="read", file_path=path, symbol="f")
        self.assertEqual(result["status"], "ok")
        body = result["result"]
        self.assertIn("# f (function) L1-2", body["result"])
        self.assertIn("return 1", body["result"])
        self.assertIn("file_id", body)

    def test_outline(self):
        path = self._write("a.py", "class A:\n    def m(self):\n        pass\n")
        result = script_editor(action="outline", file_path=path)
        self.assertEqual(result["status"], "ok")
        self.assertIn("class A", result["result"]["result"])

    def test_relative_path_uses_base_dir_and_returns_absolute_path(self):
        path = self._write("sub/a.py", "def f():\n    return 1\n")
        result = script_editor(action="read", path="sub/a.py", base_dir=self.tmp.name)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["result"]["path"], os.path.abspath(path))

        created = script_editor(action="create", path="sub/new.py", base_dir=self.tmp.name,
                                new_code="x = 1\n")
        self.assertEqual(created["status"], "ok", created)
        new_path = os.path.join(self.tmp.name, "sub", "new.py")
        self.assertEqual(created["result"]["path"], os.path.abspath(new_path))

        renamed = script_editor(action="patch", files=[{
            "path": "sub/new.py",
            "edits": [{"old_code": "x = 1", "new_code": "x = 2"}],
            "rename_to": "sub/renamed.py",
        }], base_dir=self.tmp.name)
        self.assertEqual(renamed["status"], "ok", renamed)
        renamed_path = os.path.join(self.tmp.name, "sub", "renamed.py")
        row = renamed["result"]["files"][0]
        self.assertEqual(row["path"], os.path.abspath(new_path))
        self.assertEqual(row["renamed_to_path"], os.path.abspath(renamed_path))
        self.assertEqual(self._read(renamed_path), "x = 2\n")

    def test_cwd_alias_resolves_relative_path(self):
        path = self._write("sub/b.py", "y = 1\n")
        result = run({"action": "read", "path": "sub/b.py", "cwd": self.tmp.name})
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["result"]["path"], os.path.abspath(path))

    def test_stale_sha_rejected(self):
        path = self._write("a.py", "x = 1\n")
        first = script_editor(action="read", file_path=path)["result"]["file_id"]
        self._write("a.py", "x = 2\n")
        result = script_editor(action="edit", file_path=path, old_code="x = 2",
                               new_code="x = 3", expected_sha256=first)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "stale_file")
        self.assertEqual(self._read(path), "x = 2\n")

    def test_validate_auto_refuses_broken_edit(self):
        path = self._write("a.py", "def f():\n    return 1\n")
        result = script_editor(action="edit", file_path=path, old_code="return 1",
                               new_code="return (")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "parse_failed")
        self.assertEqual(self._read(path), "def f():\n    return 1\n")

    def test_validate_off_allows_broken_edit(self):
        path = self._write("a.py", "def f():\n    return 1\n")
        result = script_editor(action="edit", file_path=path, old_code="return 1",
                               new_code="return (", validate="off")
        self.assertEqual(result["status"], "ok")
        self.assertIn("return (", self._read(path))

    def test_create_checks_syntax(self):
        path = os.path.join(self.tmp.name, "bad.py")
        result = script_editor(action="create", file_path=path, new_code="def f(:\n",
                               language="python")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "parse_failed")
        self.assertFalse(os.path.exists(path))

    def test_read_symbol_list(self):
        path = self._write("a.py", "def a():\n    pass\n\ndef b():\n    pass\n")
        result = script_editor(action="read", file_path=path, symbol=["a", "b"])
        self.assertEqual(result["status"], "ok")
        self.assertIn("# a (function)", result["result"]["result"])
        self.assertIn("# b (function)", result["result"]["result"])

    def test_outline_with_calls(self):
        path = self._write("a.py", "def a():\n    return b()\n\ndef b():\n    return 1\n")
        result = script_editor(action="outline", file_path=path, with_calls=True)
        self.assertEqual(result["status"], "ok")
        self.assertIn("calls:", result["result"]["result"])
        self.assertIn("a -> b", result["result"]["result"])

    def test_gbk_encoding_roundtrip(self):
        path = os.path.join(self.tmp.name, "gbk.txt")
        with open(path, "wb") as f:
            f.write("中文内容\n".encode("gb18030"))
        result = script_editor(action="edit", file_path=path,
                               old_code="中文内容", new_code="中文内容2")
        self.assertEqual(result["status"], "ok", result)
        with open(path, "rb") as f:
            self.assertEqual(f.read().decode("gb18030"), "中文内容2\n")

    def test_patch_single_file_top_level(self):
        path = self._write("a.py", "x = 1\n")
        result = script_editor(action="patch", file_path=path,
                               edits=[{"old_code": "x = 1", "new_code": "x = 2"}])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self._read(path), "x = 2\n")

    def test_patch_multiple_files_and_rename(self):
        a = self._write("a.py", "def a():\n    return 1\n")
        b = self._write("b.py", "def b():\n    return 2\n")
        a2 = os.path.join(self.tmp.name, "renamed.py")
        result = script_editor(action="patch", files=[
            {"file_path": a, "edits": [{"old_code": "return 1", "new_code": "return 10"}],
             "rename_to": a2},
            {"file_path": b, "edits": [{"old_code": "return 2", "new_code": "return 20"}]},
        ])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["result"]["files_changed"], 2)
        self.assertFalse(os.path.exists(a))
        self.assertIn("return 10", self._read(a2))
        self.assertIn("return 20", self._read(b))

    def test_patch_rolls_back_on_failure(self):
        a = self._write("a.py", "def a():\n    return 1\n")
        b = self._write("b.py", "def b():\n    return 2\n")
        result = script_editor(action="patch", files=[
            {"file_path": a, "edits": [{"old_code": "return 1", "new_code": "return 10"}]},
            {"file_path": b, "edits": [{"old_code": "missing text", "new_code": "x"}]},
        ])
        self.assertEqual(result["status"], "error")
        # 失败发生在落盘前：a 不应被修改
        self.assertEqual(self._read(a), "def a():\n    return 1\n")

    def test_patch_rolls_back_written_files(self):
        from unittest import mock
        from edit import _script_impl
        a = self._write("a.py", "def a():\n    return 1\n")
        b = self._write("b.py", "def b():\n    return 2\n")
        real = _script_impl.write_file
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                return "模拟第二次写入失败"
            return real(*args, **kwargs)

        with mock.patch.object(_script_impl, "write_file", side_effect=flaky):
            result = script_editor(action="patch", files=[
                {"file_path": a, "edits": [{"old_code": "return 1", "new_code": "return 10"}]},
                {"file_path": b, "edits": [{"old_code": "return 2", "new_code": "return 20"}]},
            ])
        self.assertEqual(result["status"], "error")
        self.assertEqual(self._read(a), "def a():\n    return 1\n")
        self.assertEqual(self._read(b), "def b():\n    return 2\n")

    def test_rename_symbol_python(self):
        path = self._write("a.py",
                           'def greet(name):\n    return "hi " + name\n\n'
                           'def main():\n    return greet("x")\n')
        result = script_editor(action="rename_symbol", file_path=path,
                               symbol="greet", new_name="hello")
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["result"]["renamed"], 2)
        body = self._read(path)
        self.assertIn("def hello(", body)
        self.assertIn('return hello("x")', body)
        self.assertIn('"hi "', body)          # 字符串内容不受影响

    def test_rename_symbol_typescript(self):
        path = self._write("a.ts",
                           "export function greet(x) { return helper(x); }\n"
                           "function helper(y) { return y; }\n")
        result = script_editor(action="rename_symbol", file_path=path,
                               symbol="greet", new_name="hello")
        self.assertEqual(result["status"], "ok", result)
        body = self._read(path)
        self.assertIn("function hello", body)
        self.assertNotIn("function greet", body)
        self.assertIn("function helper", body)

    def test_deadline_check(self):
        deadline = _deadline(1)
        time.sleep(0.01)
        with self.assertRaises(_DeadlineExceeded):
            _check_deadline(deadline)

    def test_unknown_argument_rejected(self):
        result = run({"action": "read", "bogus": 1})
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "unknown_argument")

    def test_shifted_drift_match(self):
        from edit import _edits
        src = "a=1\nb=2\nc=0\nd=4\ne=5\n"
        old = "a=1\nb=2\nc=3\nd=4\ne=5"
        out, _count, err, _code, meta = _edits._replace(src, old, "a=1\nb=2\nc=9\nd=4\ne=5")
        self.assertIsNone(err)
        self.assertEqual(meta, {"matched": "shifted"})
        self.assertIn("c=9", out)

    def test_line_shifted_rescue(self):
        path = self._write("a.py", "def f():\n    a = 1\n    b = 2\n")
        result = script_editor(action="edit", file_path=path, start_line=1, end_line=2,
                               old_code="a = 1\n    b = 2", new_code="a = 9\n    b = 2")
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["result"]["line_shifted"], "1-2")
        self.assertIn("a = 9", self._read(path))

    def test_block_read_and_edit_python(self):
        path = self._write("a.py", "def f():\n    if x:\n        a = 1\n        b = 2\n    return 0\n")
        read = script_editor(action="read", file_path=path, block=True, start_line=3)
        self.assertEqual(read["status"], "ok", read)
        self.assertIn("L2-4", read["result"].get("note", ""))
        self.assertIn("if x:", read["result"]["result"])
        edit = script_editor(action="edit", file_path=path, block=True, start_line=3,
                             new_code="if x:\n    a = 9\n    b = 2")
        self.assertEqual(edit["status"], "ok", edit)
        self.assertIn("a = 9", self._read(path))
        self.assertIn("return 0", self._read(path))

    def test_block_edit_c(self):
        path = self._write("a.c", "int f() {\n  if (x) {\n    a = 1;\n  }\n}\n")
        edit = script_editor(action="edit", file_path=path, block=True, start_line=3,
                             new_code="if (x) {\n  a = 2;\n}")
        self.assertEqual(edit["status"], "ok", edit)
        self.assertIn("a = 2;", self._read(path))

    def test_register_capture_paste_single_file(self):
        path = self._write("a.py", "def helper():\n    return 1\n\n# slot\n")
        result = script_editor(action="edit", file_path=path, replacements=[
            {"old_code": "def helper():\n    return 1\n", "capture": "fn"},
            {"old_code": "# slot", "paste": "fn"},
        ])
        self.assertEqual(result["status"], "ok", result)
        body = self._read(path)
        self.assertNotIn("# slot", body)
        self.assertIn("def helper():", body)

    def test_register_shared_across_patch_files(self):
        a = self._write("a.py", "def helper():\n    return 1\n")
        b = self._write("b.py", "# slot\n")
        result = script_editor(action="patch", files=[
            {"file_path": a,
             "edits": [{"old_code": "def helper():\n    return 1\n", "capture": "fn"}]},
            {"file_path": b, "edits": [{"old_code": "# slot", "paste": "fn"}]},
        ])
        self.assertEqual(result["status"], "ok", result)
        self.assertIn("def helper():", self._read(b))

    def test_missing_register_rejected(self):
        path = self._write("a.py", "x = 1\n")
        result = script_editor(action="edit", file_path=path, replacements=[
            {"old_code": "x = 1", "paste": "nope"},
        ])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "empty_register")

    def test_strip_read_prefixes_on_create(self):
        path = os.path.join(self.tmp.name, "pref.py")
        result = script_editor(action="create", file_path=path,
                               new_code="1: def f():\n2:     return 1\n")
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(result["result"].get("stripped_prefixes"))
        self.assertEqual(self._read(path), "def f():\n    return 1\n")

    def test_strip_prefixes_can_be_disabled(self):
        path = os.path.join(self.tmp.name, "pref2.txt")
        result = script_editor(action="create", file_path=path,
                               new_code="1: print(1)\n", strip_prefixes=False)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self._read(path), "1: print(1)\n")

    def test_write_target_guard(self):
        path = self._write("a.py", "x = 1\n")
        result = script_editor(action="create", file_path=path + ":1-2", new_code="x\n")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "looks_like_read_target")

    def test_block_conflicts_with_symbol(self):
        path = self._write("a.py", "def f():\n    pass\n")
        result = script_editor(action="read", file_path=path, block=True, start_line=1,
                               symbol="f")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "conflicting_target")

    def test_path_alias(self):
        path = self._write("a.py", "x = 1\n")
        result = run({"action": "read", "path": path})
        self.assertEqual(result["status"], "ok", result)

    def test_edits_unified_single_edit(self):
        path = self._write("a.py", "x = 1\n")
        result = script_editor(action="edit", path=path,
                               edits=[{"old_code": "x = 1", "new_code": "x = 2"}])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self._read(path), "x = 2\n")

    def test_edit_files_routes_patch(self):
        a = self._write("a.py", "x = 1\n")
        b = self._write("b.py", "y = 2\n")
        result = script_editor(action="edit", files=[
            {"path": a, "edits": [{"old_code": "x = 1", "new_code": "x = 3"}]},
            {"path": b, "edits": [{"old_code": "y = 2", "new_code": "y = 4"}]},
        ])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["result"]["files_changed"], 2)
        self.assertIn("x = 3", self._read(a))
        self.assertIn("y = 4", self._read(b))

    def test_edit_new_name_routes_rename(self):
        path = self._write("a.py", "def greet():\n    pass\n\ndef main():\n    greet()\n")
        result = script_editor(action="edit", path=path, symbol="greet", new_name="hello")
        self.assertEqual(result["status"], "ok", result)
        self.assertIn("def hello", self._read(path))
        self.assertIn("hello()", self._read(path))

    def test_legacy_file_path_and_replacements(self):
        path = self._write("a.py", "x = 1\n")
        result = run({"action": "edit", "file_path": path,
                      "replacements": [{"old_code": "x = 1", "new_code": "x = 2"}]})
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self._read(path), "x = 2\n")

    def test_changes_carried_for_edit(self):
        """编辑器（ACP）靠 result.changes 打开真实文件 diff，写成功必须带上。"""
        path = self._write("a.py", "x = 1\n")
        result = script_editor(action="edit", path=path,
                               edits=[{"old_code": "x = 1", "new_code": "x = 2"}])
        self.assertEqual(result["status"], "ok", result)
        changes = result["result"]["changes"]
        self.assertEqual(len(changes), 1, changes)
        c = changes[0]
        self.assertEqual(c["path"], os.path.abspath(path))
        self.assertIn("x = 1", c["old_text"])
        self.assertIn("x = 2", c["new_text"])
        self.assertNotIn("truncated", c)

    def test_changes_on_create_and_delete(self):
        path = os.path.join(self.tmp.name, "new.py")
        created = script_editor(action="create", path=path, new_code="y = 1\n")
        self.assertEqual(created["status"], "ok", created)
        self.assertEqual(created["result"]["changes"][0]["old_text"], "")
        self.assertIn("y = 1", created["result"]["changes"][0]["new_text"])

        deleted = script_editor(action="delete", path=path, force=True)
        self.assertEqual(deleted["status"], "ok", deleted)
        self.assertIn("y = 1", deleted["result"]["changes"][0]["old_text"])
        self.assertEqual(deleted["result"]["changes"][0]["new_text"], "")

    def test_changes_truncated_for_big_file(self):
        """超过单侧上限要截断并标 truncated：截断后的 old/new 不是完整文件了"""
        from edit._edits import CHANGE_TEXT_LIMIT
        path = self._write("big.txt", "x" * (CHANGE_TEXT_LIMIT + 10) + "\nTARGET = 1\n")
        result = script_editor(action="edit", path=path,
                               old_code="TARGET = 1", new_code="TARGET = 2")
        self.assertEqual(result["status"], "ok", result)
        c = result["result"]["changes"][0]
        self.assertTrue(c["truncated"])
        self.assertLessEqual(len(c["new_text"].encode("utf-8")), CHANGE_TEXT_LIMIT)
        self.assertNotIn("TARGET = 2", c["new_text"])     # 尾部被切掉了

    def test_changes_per_file_for_patch(self):
        a = self._write("a.py", "x = 1\n")
        b = self._write("b.py", "y = 2\n")
        result = script_editor(action="edit", files=[
            {"path": a, "edits": [{"old_code": "x = 1", "new_code": "x = 3"}]},
            {"path": b, "edits": [{"old_code": "y = 2", "new_code": "y = 4"}]},
        ])
        self.assertEqual(result["status"], "ok", result)
        paths = sorted(c["path"] for c in result["result"]["changes"])
        self.assertEqual(paths, sorted([os.path.abspath(a), os.path.abspath(b)]))

    def test_deferred_write_hands_content_back(self):
        """ACP 模式下不落盘，把新内容交回 st 走 fs/write_text_file（编辑器里才看得到改动）。"""
        path = self._write("a.py", "x = 1\n")
        os.environ["EDIT_DEFER_WRITE"] = "1"
        try:
            result = script_editor(action="edit", path=path,
                                   edits=[{"old_code": "x = 1", "new_code": "x = 2"}])
        finally:
            os.environ.pop("EDIT_DEFER_WRITE", None)
        self.assertEqual(result["status"], "ok", result)
        body = result["result"]
        self.assertEqual(self._read(path), "x = 1\n")          # 磁盘还没动
        self.assertEqual(len(body["deferred"]), 1, body)
        self.assertEqual(body["deferred"][0]["path"], os.path.abspath(path))
        self.assertEqual(body["deferred"][0]["text"], "x = 2\n")
        # file_id 得按「将要写出」的内容算，否则下一次编辑会自判 file changed
        import hashlib
        self.assertEqual(body["file_id"],
                         hashlib.sha256(b"x = 2\n").hexdigest()[:12])

    def test_deferred_write_skipped_for_crlf(self):
        """CRLF 文件不交给客户端：客户端的保存策略会把行尾改掉。"""
        path = self._write("c.txt", "l1\r\nl2\r\n")
        os.environ["EDIT_DEFER_WRITE"] = "1"
        try:
            result = script_editor(action="edit", path=path,
                                   old_code="l2", new_code="l3")
        finally:
            os.environ.pop("EDIT_DEFER_WRITE", None)
        self.assertEqual(result["status"], "ok", result)
        self.assertNotIn("deferred", result["result"])
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"l1\r\nl3\r\n")

    def test_deferred_write_for_create(self):
        path = os.path.join(self.tmp.name, "new.py")
        os.environ["EDIT_DEFER_WRITE"] = "1"
        try:
            result = script_editor(action="create", path=path, new_code="z = 1\n")
        finally:
            os.environ.pop("EDIT_DEFER_WRITE", None)
        self.assertEqual(result["status"], "ok", result)
        self.assertFalse(os.path.exists(path))                  # 交给客户端建
        self.assertEqual(result["result"]["deferred"][0]["text"], "z = 1\n")

    def test_hidden_params_still_accepted(self):
        path = self._write("a.py", "x = 1\n")
        result = run({"action": "read", "path": path, "limit": 10})
        self.assertEqual(result["status"], "ok", result)

    def test_path_conflict(self):
        path = self._write("a.py", "x = 1\n")
        result = run({"action": "read", "path": path, "file_path": path})
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "conflicting_target")

    def test_core_args_surface(self):
        from edit.skill import _ALIAS_ARGS, _CORE_ARGS
        for hidden in ("file_path", "url", "content", "code", "replacements", "limit",
                       "diff_context", "deadline_ms", "strip_prefixes", "encoding"):
            self.assertNotIn(hidden, _CORE_ARGS)
            self.assertIn(hidden, _ALIAS_ARGS)
        for core in ("path", "edits", "files", "new_name", "block", "expected_sha256",
                     "force"):
            self.assertIn(core, _CORE_ARGS)

    def test_rust_lifetime_outline(self):
        code = ("pub fn header_of<'a>(response: &'a Response, name: &str) -> Option<&'a str> {\n"
                "    response.headers().get(name)\n"
                "}\n\n"
                "pub async fn multipart_request(req: &mut Request) -> Result<()> {\n"
                "    Ok(())\n"
                "}\n\n"
                "pub fn uploaded_log_file_is_compressed(name: &str) -> bool {\n"
                "    name.ends_with(\".gz\")\n"
                "}\n")
        path = self._write("a.rs", code)
        result = script_editor(action="outline", path=path)
        self.assertEqual(result["status"], "ok", result)
        body = result["result"]["result"]
        self.assertIn("header_of<'a>", body)
        self.assertIn("L1-3", body)
        self.assertIn("multipart_request", body)
        self.assertIn("L5-7", body)
        self.assertIn("uploaded_log_file_is_compressed", body)
        self.assertIn("L9-11", body)

    def test_delete_whole_file_requires_force(self):
        path = self._write("a.py", "x = 1\n")
        result = script_editor(action="delete", path=path)
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["code"], "missing_argument")
        self.assertTrue(os.path.exists(path))

    def test_delete_whole_file_with_force(self):
        path = self._write("a.py", "x = 1\n")
        result = script_editor(action="delete", path=path, force=True)
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(result["result"]["deleted_file"])
        self.assertFalse(os.path.exists(path))
        self.assertIn("-x = 1", result["result"]["diff"])

    def test_delete_whole_file_dry_run(self):
        path = self._write("a.py", "x = 1\n")
        result = script_editor(action="delete", path=path, force=True, dry_run=True)
        self.assertEqual(result["status"], "ok", result)
        self.assertTrue(result["result"]["dry_run"])
        self.assertTrue(os.path.exists(path))

    def test_code_alias(self):
        path = os.path.join(self.tmp.name, "alias.py")
        result = run({"action": "create", "path": path, "code": "x = 1\n"})
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(self._read(path), "x = 1\n")


if __name__ == "__main__":
    unittest.main()