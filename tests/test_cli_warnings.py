"""Exercise CLI reporting with synthetic files and no external converter."""

import io
import json
import tempfile
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cli import md2docx_cli as cli
from core.result_model import WarningItem


def fake_convert(source, output, config, **kwargs):
    if source.parent.name == "broken":
        raise cli.CoreError("PANDOC_CONVERSION_FAILED", "fixture failure", stage="pandoc")
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("word/document.xml", "<w:document><w:p></w:p></w:document>")
    return [WarningItem("fixture", "sample warning")]


class WarningReportTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.inputs = self.root / "inputs"
        self.outputs = self.root / "outputs"
        self.reports = self.root / "warning reports"

    def source(self, name):
        path = self.inputs / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Sample", encoding="utf-8")
        return path

    def invoke(self, *args, expected=cli.EXIT_OK):
        config = cli.PROJECT_ROOT / "core" / "defaults.json"
        stdout = io.StringIO()
        with (
            patch.object(cli.core, "convert", fake_convert),
            patch.object(cli, "JsonlLogger"),
            redirect_stdout(stdout),
            redirect_stderr(io.StringIO()),
        ):
            code = cli.main([*map(str, args), "--config", str(config)])
        self.assertEqual(code, expected, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def test_default_report_stays_next_to_the_docx(self):
        output = self.outputs / "note.docx"
        result = self.invoke("convert", self.source("input.md"), "--output", output)
        report = output.with_suffix(".warnings.json")
        self.assertEqual(result["warningReports"], [str(report)])
        self.assertTrue(report.is_file())

    def test_convert_uses_final_output_name_and_keeps_existing_reports(self):
        source = self.source("input.md")
        output = self.outputs / "note.docx"
        self.invoke("convert", source, "--output", output)
        result = self.invoke("convert", source, "--output", output, "--on-conflict", "rename",
                             "--warnings-dir", self.reports)
        report = self.reports / "note (1).warnings.json"
        self.assertEqual(result["warningReports"], [str(report)])
        self.assertEqual(result["items"][0]["warningReport"], str(report))
        self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["warnings"], result["warnings"])
        self.assertTrue((self.outputs / "note.warnings.json").exists())
        self.assertFalse((self.outputs / report.name).exists())

    def test_batch_preserves_subdirectories_for_success_and_failure(self):
        self.source("broken/note.md")
        self.source("good/note.md")
        result = self.invoke("batch", self.inputs, self.outputs, "--warnings-dir", self.reports,
                             expected=cli.EXIT_PARTIAL)
        reports = [self.reports / folder / "note.warnings.json" for folder in ("broken", "good")]
        self.assertEqual(result["warningReports"], list(map(str, reports)))
        for item, path in zip(result["items"], reports):
            self.assertEqual(item["warningReport"], str(path))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["success"], item["success"])
        self.assertFalse(list(self.outputs.rglob("*.warnings.json")))

    def test_input_list_uses_disambiguated_names_and_skips_existing_outputs(self):
        files = [self.source("a/note.md"), self.source("b/note.md")]
        listing = self.root / "files.json"
        listing.write_text(json.dumps(list(map(str, files))), encoding="utf-8")
        args = ("batch", "--input-list", listing, "--output-dir", self.outputs, "--warnings-dir", self.reports)
        result = self.invoke(*args)
        paths = [self.reports / f"{name}.warnings.json" for name in ("note", "note (1)")]
        self.assertEqual(result["warningReports"], list(map(str, paths)))
        for path, source in zip(paths, files):
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["source"], str(source))
        skipped = self.invoke(*args)
        self.assertEqual(skipped["warningReports"], [])
        self.assertTrue(all(item["skipped"] for item in skipped["items"]))

    def test_file_in_place_of_directory_returns_an_output_error(self):
        self.reports.write_text("keep", encoding="utf-8")
        result = self.invoke("convert", self.source("note.md"), "--output", self.outputs / "note.docx",
                             "--warnings-dir", self.reports, expected=cli.EXIT_OUTPUT)
        self.assertEqual(result["errors"][0]["category"], "output")
        self.assertEqual(self.reports.read_text(encoding="utf-8"), "keep")

    def test_batch_continues_when_a_report_subdirectory_is_blocked(self):
        self.source("broken/note.md")
        self.source("good/note.md")
        self.reports.mkdir()
        blocked = self.reports / "broken"
        blocked.write_text("keep", encoding="utf-8")
        result = self.invoke("batch", self.inputs, self.outputs, "--warnings-dir", self.reports,
                             expected=cli.EXIT_PARTIAL)
        self.assertEqual([error["category"] for error in result["errors"]], ["conversion", "output"])
        self.assertNotIn("warningReport", result["items"][0])
        self.assertEqual(result["warningReports"], [str(self.reports / "good/note.warnings.json")])
        self.assertEqual(blocked.read_text(encoding="utf-8"), "keep")

    def test_batch_stops_without_retrying_an_unwritable_report(self):
        self.source("a.md")
        self.source("b.md")
        with patch.object(cli, "write_json_atomic", side_effect=PermissionError("locked")) as write:
            result = self.invoke("batch", self.inputs, self.outputs, "--warnings-dir", self.reports,
                                 "--batch-errors", "stop", expected=cli.EXIT_PARTIAL)
        write.assert_called_once()
        self.assertEqual(result["errors"][0]["category"], "output")
        self.assertEqual(result["warningReports"], [])
        self.assertEqual(result["unprocessed"], 1)
