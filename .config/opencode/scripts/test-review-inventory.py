import json
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("review-inventory.py")


class InventoryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.write("storage/existing_record.ts", "export const x = 1;\n")
        self.write("catalog/product_labels.ts", "export const x = 1;\n")
        self.write("catalog/product_details.ts", "export const x = 1;\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def write(self, name, contents):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)

    def inventory(self, *args, cwd=None):
        return json.loads(subprocess.check_output(["python3", str(SCRIPT), *args], cwd=cwd or self.root))

    def test_worktree_and_committed_comparison(self):
        self.write("storage/get_product_labels.ts", "processItems(items, { concurrency: 4 });\n")
        (self.root / "storage/existing_record.ts").unlink()
        result = self.inventory("HEAD", cwd=self.root / "storage")
        self.assertIn("storage/existing_record.ts", result["changed_files"])
        module = result["new_modules"][0]
        self.assertEqual(module["related_filename_candidates"][0], "catalog/product_labels.ts")
        self.assertEqual(result["operational_candidates"][0]["value"], "4")
        self.git("add", "-A")
        self.git("commit", "-qm", "change")
        committed = self.inventory("HEAD^", "--head", "HEAD")
        self.assertEqual(committed["operational_candidates"][0]["line"], 1)
        self.assertEqual(module["id"], committed["new_modules"][0]["id"])

    def test_symlink_is_not_scanned_and_coverage_check(self):
        self.write("outside.txt", "concurrency: 42\n")
        (self.root / "storage/link.ts").symlink_to(self.root / "outside.txt")
        self.write("storage/new.ts", "const opts = { timeout: 5 };\n")
        result = self.inventory("HEAD")
        self.assertFalse(any(item["path"] == "storage/link.ts" for item in result["operational_candidates"]))
        self.write("inventory.json", json.dumps(result))
        ids = [item["id"] for key in ("new_modules", "operational_candidates") for item in result[key]]
        self.assertGreaterEqual(len(ids), 2)
        self.write("review.md", "## Finding: Timeout\nThe timeout needs investigation.\n")
        assessments = [
            {"id": item_id, "classification": "consistent", "disposition": "none",
             "evidence": "Checked against existing behavior."}
            for item_id in ids
        ]

        def check(entries):
            self.write("assessment.json", json.dumps({"assessments": entries}))
            cmd = ["python3", str(SCRIPT), "--check-coverage", "inventory.json",
                   "assessment.json", "review.md"]
            return subprocess.run(cmd, cwd=self.root, capture_output=True)

        self.assertEqual(check(assessments).returncode, 0)
        for classification in ("consistent", "justified", "irrelevant"):
            with self.subTest(classification=classification):
                entry = dict(assessments[0], classification=classification)
                self.assertEqual(check([entry, *assessments[1:]]).returncode, 0)
        for classification, disposition in (
            ("unexplained", "finding"),
            ("unexplained", "question"),
            ("insufficient_evidence", "uncertainty"),
        ):
            with self.subTest(classification=classification):
                heading = f"## {disposition.title()}: Timeout"
                self.write("review.md", heading + "\nDetails.\n")
                entry = dict(assessments[0], classification=classification,
                             disposition=disposition, output_ref=heading.removeprefix("## "))
                self.assertEqual(check([entry, *assessments[1:]]).returncode, 0)

        self.write("review.md", "## Finding: Timeout\nDetails.\n")
        invalid = {
            "missing ID": assessments[1:],
            "duplicate ID": [*assessments, assessments[0]],
            "unexplained silently ignored": [
                dict(assessments[0], classification="unexplained"), *assessments[1:]
            ],
            "missing evidence": [dict(assessments[0], evidence=""), *assessments[1:]],
            "absent evidence": [
                {key: value for key, value in assessments[0].items() if key != "evidence"},
                *assessments[1:]
            ],
            "missing heading": [
                dict(assessments[0], classification="unexplained", disposition="finding",
                     output_ref="Finding: Missing"),
                *assessments[1:]
            ],
            "missing output reference": [
                dict(assessments[0], classification="unexplained", disposition="finding"),
                *assessments[1:]
            ],
        }
        for reason, entries in invalid.items():
            with self.subTest(reason=reason):
                self.assertNotEqual(check(entries).returncode, 0)

    def test_base_convention_and_deviation_validation(self):
        self.write("storage/another_record.ts", "export const x = 1;\n")
        self.write("storage/third_record.ts", "export const x = 1;\n")
        self.write("storage/index.ts", "export {};\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base convention")
        self.write("storage/new_labels.ts", "import { x } from '../catalog/product_labels';\n")
        self.write("storage/extra_record.ts", "export const x = 1;\n")
        self.write("catalog/__tests__/new_labels.test.ts", "export {};\n")
        result = self.inventory("HEAD")
        deviations = result["convention_deviations"]
        self.assertEqual(len(deviations), 1)
        deviation = deviations[0]
        self.assertEqual(deviation["path"], "storage/new_labels.ts")
        self.assertEqual(deviation["expected_suffix"], "_record.ts")
        self.assertEqual(deviation["support"]["total"], 3)
        module = next(item for item in result["new_modules"] if item["path"] == deviation["path"])
        self.assertEqual(module["related_filename_candidates"][0], "catalog/product_labels.ts")
        self.assertNotIn("catalog/__tests__/new_labels.test.ts", module["related_filename_candidates"])
        self.assertLessEqual(len(module["related_filename_candidates"]), 5)
        self.write("inventory.json", json.dumps(result))
        self.write("review.md", "## Design questions\n### Why this directory?\nQuestion.\n")
        ids = [item["id"] for key in ("new_modules", "operational_candidates", "convention_deviations")
               for item in result[key]]
        entries = [{"id": key, "classification": "consistent", "disposition": "none",
                    "evidence": "Compared against base."} for key in ids]
        entry = next(item for item in entries if item["id"] == deviation["id"])
        cmd = ["python3", str(SCRIPT), "--check-coverage", "inventory.json", "assessment.json", "review.md"]

        def check():
            self.write("assessment.json", json.dumps({"assessments": entries}))
            return subprocess.run(cmd, cwd=self.root, capture_output=True).returncode

        self.assertNotEqual(check(), 0)  # A mechanically observed deviation cannot be consistent.
        entry.update(classification="unexplained", disposition="question", output_ref="Why this directory?")
        self.assertEqual(check(), 0)
        entry.update(classification="false_positive", disposition="none", evidence="")
        self.assertNotEqual(check(), 0)
        entry["evidence"] = "The new module is a documented special case."
        self.assertEqual(check(), 0)
        self.git("add", ".")
        self.git("commit", "-qm", "head")
        committed = self.inventory("HEAD^", "--head", "HEAD")
        self.assertEqual(committed["convention_deviations"][0]["id"], deviation["id"])


if __name__ == "__main__":
    unittest.main()
