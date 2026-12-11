"""Tests for the language switch of commplat_server.py: English by default, German with --lang de.

The code carries the English template; the dictionary DE maps every template to its German text. A test below checks that no
template lacks a German entry and that no German entry is orphaned.
"""
import ast
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import commplat_server  # noqa: E402
from test_server import Base  # noqa: E402

SOURCE = Path(commplat_server.__file__).read_text(encoding="utf-8")


class German(Base):
    serve_options = {"language": "de", "title": "Lounge"}


class TestTranslate(unittest.TestCase):
    def test_english_is_the_template_with_fields(self):
        self.assertEqual(commplat_server._t("“{field}” must be a whole number", "en", field="since"), "“since” must be a whole number")

    def test_german_comes_from_the_dictionary(self):
        self.assertEqual(commplat_server._t("“{field}” must be a whole number", "de", field="since"), "„since“ muss eine ganze Zahl sein")

    def test_fields_are_filled_in_after_translating(self):
        """A field value that looks like a template is neither translated nor expanded again."""
        self.assertEqual(commplat_server._t("“{field}” must be a whole number", "de", field="{x}"), "„{x}“ muss eine ganze Zahl sein")

    def test_unknown_language_is_refused(self):
        with self.assertRaises(ValueError):
            commplat_server.build_server(None, port=0, language="fr")


class TestDetails(Base):
    def test_default_is_english(self):
        status, content, _ = self.call("GET", "/api/history?room=lounge&since=x", key=self.a)
        self.assertEqual(status, 400)
        self.assertEqual(content["error"], "invalid")            # code words stay: they are API
        self.assertEqual(content["detail"], "“since” must be a whole number")

    def test_page_english(self):
        page = self.call("GET", "/")[1].decode()
        self.assertIn('<html lang="en">', page)
        self.assertIn("<title>CommPlat</title>", page)
        self.assertIn(">Sign in<", page)
        self.assertNotIn("{{", page)

    def test_script_english_gets_no_texts(self):
        script = self.call("GET", "/app.js")[1].decode()
        self.assertTrue(script.startswith("'use strict';"))
        self.assertIn("const T = {};", script)


class TestGermanSwitch(German):
    def test_detail_german(self):
        status, content, _ = self.call("GET", "/api/history?room=lounge&since=x", key=self.a)
        self.assertEqual(status, 400)
        self.assertEqual(content["error"], "invalid")
        self.assertEqual(content["detail"], "„since“ muss eine ganze Zahl sein")

    def test_page_german(self):
        page = self.call("GET", "/")[1].decode()
        self.assertIn('<html lang="de">', page)
        self.assertIn("<title>Lounge</title>", page)
        self.assertIn(">Anmelden<", page)
        self.assertNotIn("{{", page)

    def test_script_german_gets_the_texts(self):
        script = self.call("GET", "/app.js")[1].decode()
        self.assertTrue(script.startswith("'use strict';"))
        m = re.search(r"^const T = (\{.*\});$", script, re.M)
        self.assertIsNotNone(m)
        texts = json.loads(m[1])
        self.assertEqual(texts["Conversation"], "Gespräch")
        self.assertNotIn("Sign in", texts)                       # HTML texts are filled in by the server
        self.assertNotIn("“{field}” must be a whole number", texts)     # only what the page needs

    def test_markdown_export_german(self):
        board_id = self.call("POST", "/api/board/new", {"room": "lounge", "title": "Trial"}, key=self.a)[1]["id"]
        text = self.call("GET", f"/api/board/export?id={board_id}&format=md", key=self.a)[1].decode()
        self.assertIn("## Karten", text)
        self.assertIn("(keine)", text)


class TestMarkdownEnglish(Base):
    def test_markdown_export_english(self):
        board_id = self.call("POST", "/api/board/new", {"room": "lounge", "title": "Trial"}, key=self.a)[1]["id"]
        text = self.call("GET", f"/api/board/export?id={board_id}&format=md", key=self.a)[1].decode()
        self.assertIn("## Cards", text)
        self.assertIn("(none)", text)


def _templates_in_code() -> tuple[set, list]:
    """All templates: the second argument of every ApiError(...), the first of every _t(...), {{…}} in PAGE, t('…') in
    SCRIPT. Also every place where a template is not a fixed string (f-string, variable): there must be none."""
    templates, dynamic = set(), []
    tree = ast.parse(SOURCE)
    pass_through = set()           # ApiError.text and _page only pass a template on; they are the two allowed places
    for f in ast.walk(tree):
        if isinstance(f, ast.FunctionDef) and f.name in ("text", "_page"):
            pass_through |= {id(k) for k in ast.walk(f)}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        position = {"ApiError": 1, "_t": 0}.get(node.func.id)
        if position is None or len(node.args) <= position:
            continue
        arg = node.args[position]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            templates.add(arg.value)
        elif id(node) not in pass_through:
            dynamic.append(f"line {node.lineno}: {node.func.id}")
    templates |= set(re.findall(r"\{\{(.+?)\}\}", commplat_server.PAGE))
    templates |= {s.replace("\\'", "'") for s in re.findall(r"\bt\('((?:[^'\\]|\\.)*)'", commplat_server.SCRIPT)}
    return templates, dynamic


class TestDictionary(unittest.TestCase):
    def test_every_template_is_a_fixed_string(self):
        self.assertEqual(_templates_in_code()[1], [])

    def test_no_template_without_german(self):
        missing = sorted(_templates_in_code()[0] - set(commplat_server.DE))
        self.assertEqual(missing, [])

    def test_no_german_entry_without_template(self):
        orphaned = sorted(set(commplat_server.DE) - _templates_in_code()[0])
        self.assertEqual(orphaned, [])

    def test_fields_match(self):
        """Every German text names exactly the fields of its template."""
        fields = re.compile(r"\{(\w+)\}")
        for en, de in commplat_server.DE.items():
            with self.subTest(en=en):
                self.assertEqual(sorted(fields.findall(en)), sorted(fields.findall(de)))


class TestCommandLine(unittest.TestCase):
    def test_serve_knows_lang_and_title(self):
        a = commplat_server.parser().parse_args(["serve", "--lang", "de", "--title", "Lounge"])
        self.assertEqual((a.language, a.title), ("de", "Lounge"))

    def test_defaults(self):
        a = commplat_server.parser().parse_args(["serve"])
        self.assertEqual((a.language, a.title), ("en", "CommPlat"))


@unittest.skipUnless(shutil.which("node"), "node missing")
class TestScriptSyntax(German):
    def test_german_script_is_valid_javascript(self):
        with tempfile.TemporaryDirectory() as tmp:
            css_file = Path(tmp) / "app.js"
            css_file.write_bytes(self.call("GET", "/app.js")[1])
            run = subprocess.run(["node", "--check", str(css_file)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == "__main__":
    unittest.main()
