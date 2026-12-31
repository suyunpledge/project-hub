import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from hub import search


def project(pid, name=None, **fields):
    return {"id": pid, "name": name or pid, "path": "C:\\Documents\\Workspace\\" + pid,
            "group": "g", "tags": [], **fields}


class ProjectSearchTests(unittest.TestCase):
    def matches(self, projects, query, **filters):
        catalog = {"projects": projects, "groups": [{"id": "g", "name": "研发"}]}
        with patch.object(search.core, "load_catalog", return_value=catalog):
            return search.search_projects(query, **filters)

    def test_short_words_require_boundary(self):
        items = [project("rapid"), project("draft", description="rapid prototyping"),
                 project("订单HTTPServer", tags=["API"]), project("clientAPI")]
        self.assertEqual([r["id"] for r in self.matches(items, "api")], ["clientAPI", "订单HTTPServer"])
        self.assertEqual(self.matches(items, "doc"), [])  # every project is under Documents

    def test_partial_acronym_and_single_edit_after_literal_hits(self):
        items = [project("MyToolKit", tags=["shipping"]), project("source", description="mtk shipping"),
                 project("male", tags=["tool", "kit", "shipping"])]
        hits = self.matches(items, "mtk shipping")
        self.assertEqual([(r["id"], r.get("fuzzy", False)) for r in hits], [("source", False), ("MyToolKit", True)])
        self.assertEqual([r["id"] for r in self.matches(items, "mtk shipping", fuzzy=False)], ["source"])
        inventory = [project("inventory", tags=["仓储"]), project("archive", description="inventory")]
        for query in ["inventroy", "invntory", "inventxry", "inventtory"]:
            self.assertEqual([r["ref"] for r in self.matches(inventory, query + " 仓储")], ["id:inventory"])
        self.assertEqual(self.matches(inventory, "ineory"), [])

    def test_separators_compatibility_and_project_references(self):
        items = [project("alpha", "Project Hub", tags=["ＰＹＴＨＯＮ"]), project("beta", "ＰｒｏｊｅｃｔＨｕｂ"),
                 project("alpha-old", "alpha")]
        for query in ["projecthub", "PROJECT-HUB", "Project Hub"]:
            self.assertEqual({r["id"] for r in self.matches(items, query)}, {"alpha", "beta"})
        self.assertEqual([r["id"] for r in self.matches(items, "projecthub", tags=["python"])], ["alpha"])
        self.assertEqual([r["id"] for r in self.matches(items, "projecthub", group="Ｇ", tags=["python"])], ["alpha"])
        self.assertEqual([r["id"] for r in self.matches(items, "id:alpha")], ["alpha"])
        self.assertEqual(self.matches(items, "id:alph"), [])
        self.assertEqual(self.matches(items, "c:/documents/workspace/alpha")[0]["id"], "alpha")

    def test_type_detection_only_for_text_candidates(self):
        items = [project("inventory"), project("calendar"), project("music")]
        with patch("hub.search.os.path.isdir", return_value=True) as exists, \
                patch.object(search.core, "detect", return_value={"kinds": ["python"]}) as detect:
            self.assertEqual([r["id"] for r in self.matches(items, "inventory", kind="Python")], ["inventory"])
            detect.assert_called_once_with(items[0]["path"])
            exists.assert_called_once_with(items[0]["path"])

    def test_product_title_and_manifests_find_legacy_names_without_executing_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = root / "legacy"
            old.mkdir()
            other = root / "writer"
            other.mkdir()
            (old / "README.md").write_text("# Revon\n\nSee ScienceClaw for details", encoding="utf-8")
            (old / "pyproject.toml").write_text('[project]\nname = "pledge-revon"\n', encoding="utf-8")
            (other / "README.md").write_text("# 墨匠 · AI 小说写作台\n", encoding="utf-8-sig")
            (other / "package.json").write_text('{"productName":"Studio Writer","name":"@app/revon-tools"}')
            items = [project("legacy", path=str(old), tags=["desktop"]), project("writer", path=str(other))]
            rows = self.matches(items, "Revon", tags=["desktop"], fuzzy=False)
            self.assertEqual(self.matches(list(reversed(items)), "Revon")[0]["ref"], "id:legacy")
            self.assertEqual([(r["ref"], r["matchedName"], r["matchSource"]) for r in rows],
                             [("id:legacy", "Revon", "README.md")])
            self.assertEqual(self.matches(items, "墨匠")[0]["ref"], "id:writer")
            self.assertEqual(self.matches(items, "Revon desktop")[0]["ref"], "id:legacy")
            self.assertEqual(self.matches(items, "pledge-revon")[0]["matchSource"], "pyproject.toml")
            self.assertEqual(self.matches(items, "StudioWriter")[0]["matchedName"], "Studio Writer")
            self.assertEqual(self.matches(items, "id:revon"), [])
            self.assertEqual(self.matches(items, "ScienceClaw"), [])
            self.assertEqual(self.matches(items, "evon"), [])
            self.assertEqual(self.matches(items, "墨匠", tags=["desktop"]), [])
            self.assertNotIn("matchedName", items[0])
            with patch("hub.project_names.candidates", side_effect=AssertionError("should use registry")):
                self.assertEqual(self.matches(items, "legacy")[0]["ref"], "id:legacy")

    def test_product_lookup_invalidates_cache_skips_bad_inputs_and_shares(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "README.md"
            path.write_text("# Lantern\n", encoding="utf8")
            items = [project("archive", path=str(root))]
            self.assertEqual(len(self.matches(items, "Lantern")), 1)
            path.write_text("# Snowflower\n", encoding="utf8")
            self.assertEqual(self.matches(items, "Lantern"), [])
            self.assertEqual(len(self.matches(items, "Snowflower")), 1)
            with patch("hub.project_names._read", side_effect=AssertionError("no network storage")):
                self.assertEqual(self.matches([dict(items[0], networkWorktree=True)], "Snowflower"), [])
            path.write_text("example:\n~~~\n# Snowflower\n~~~", encoding="utf8")
            (root / "package.json").write_text('{"name":"Snowflower",' + " "*65536 + '"bad":1}')
            (root / "pyproject.toml").write_text("[invalid\n", encoding="utf8")
            self.assertEqual(self.matches(items, "Snowflower"), [])
            path.unlink()
            external = root / "not-a-readme"
            external.write_text("# External Product\n", encoding="utf8")
            try:
                path.symlink_to(external)
            except OSError:
                return
            self.assertEqual(self.matches(items, "External Product"), [])
