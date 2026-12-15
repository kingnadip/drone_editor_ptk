import tempfile, unittest
from pathlib import Path
from app.core.config import paths
from app.services import editorial_workspace as ew

class EditorialWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp=Path(tempfile.mkdtemp(prefix="dvp-editorial-test-"))
        self.old=(paths.database,paths.database_dir)
        paths.database=self.tmp/"test.sqlite3";paths.database_dir=self.tmp

    def tearDown(self):
        paths.database,paths.database_dir=self.old

    def test_template_versions_are_immutable_and_increment(self):
        a=ew.create_template("Institutional",{"tracks":[],"clips":[{"text":"A"}]})
        b=ew.create_template("Institutional",{"tracks":[],"clips":[{"text":"B"}]})
        self.assertEqual((a["version"],b["version"]),(1,2))
        self.assertNotEqual(a["sha256"],b["sha256"])
        self.assertEqual(len(ew.list_templates()),1)
        self.assertEqual(ew.get_template(a["id"])["version"],1)

    def test_revision_request_lifecycle(self):
        row=ew.add_revision_request("p1","Perbaiki opening")
        self.assertEqual(row["status"],"open")
        updated=ew.update_revision_request(row["id"],"resolved","Opening diperbarui")
        self.assertEqual(updated["status"],"resolved")

    def test_protected_master_blocks_edit_until_explicit_unprotect(self):
        project={"id":"p1","clips":[],"settings":{}}
        ew.approve_master(project,"operator","final")
        with self.assertRaises(ValueError): ew.assert_editable("p1")
        self.assertTrue(ew.master_status(project)["integrity_ok"])
        ew.unprotect_master("p1","revisi resmi")
        ew.assert_editable("p1")

    def test_nested_and_adjustment_metadata_persist(self):
        nested=ew.add_nested_record("p1","p2",12.5,["c1","c2"],"a"*64)
        self.assertEqual(ew.list_nested("p1")[0]["inserted_clip_ids"],["c1","c2"])
        adj=ew.add_adjustment("p1","Grade",0,8,{"contrast":1.1})
        self.assertEqual(ew.list_adjustments("p1")[0]["payload"]["contrast"],1.1)
        self.assertEqual(nested["child_project_id"],"p2")

if __name__=="__main__": unittest.main()
