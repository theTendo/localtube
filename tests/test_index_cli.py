import contextlib
import io
import sys
from unittest.mock import patch

from localtube import cli, metadata
from tests.helpers import CatalogTestCase


class IndexCommandTests(CatalogTestCase):
    def invoke(self, *options):
        output = io.StringIO()
        with patch.object(sys, "argv", ["app.py", "reindex", *options]):
            with contextlib.redirect_stdout(output):
                cli.main()
        return output.getvalue()

    def test_default_command_reuses_cached_metadata(self):
        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            output = self.invoke()

        build.assert_not_called()
        self.assertIn("Metadata read: 0; reused: 6; removed: 0", output)

    def test_full_collection_command_reads_only_the_selected_scope(self):
        before = self.video("delta")
        with patch.object(metadata, "build_video_row", wraps=metadata.build_video_row) as build:
            output = self.invoke("--source", "channels", "--collection", "Shared", "--full")

        self.assertEqual(build.call_count, 3)
        self.assertEqual({call.kwargs["collection_dir"] for call in build.call_args_list},
                         {self.root / "channels/Shared"})
        self.assertIn("Metadata read: 3; reused: 0; removed: 0", output)
        self.assertEqual(self.video("delta"), before)

    def test_incomplete_or_invalid_scope_exits_without_changing_the_catalog(self):
        before = {name: self.video(name) for name in self.infos}
        for options in (("--collection", "Shared"), ("--source", "channels"),
                        ("--source", "channels", "--collection", "../Shared"),
                        ("--source", "channels", "--collection", "Missing")):
            with self.subTest(options=options), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    self.invoke(*options)
                self.assertEqual(error.exception.code, 2)
                self.assertEqual({name: self.video(name) for name in self.infos}, before)
