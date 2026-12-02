import unittest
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
