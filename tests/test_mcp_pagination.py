"""MCP list tools page their results with a bounded limit and an opaque cursor."""

import unittest
from unittest.mock import patch

from costguard import mcp_server
from mcp.server.mcpserver.exceptions import ToolError


def fake_rows(total):
    rows = [{"id": f"r{i}"} for i in range(total)]

    def fetch(limit=50, offset=0):
        return rows[offset:offset + limit]
    return fetch


class McpPaginationTests(unittest.TestCase):
    def setUp(self):
        patcher = patch("costguard.db.is_db_online", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def list_runs(self, total, **kwargs):
        with patch("costguard.db.list_artifacts", side_effect=fake_rows(total)) as mocked:
            return mcp_server.list_runs(**kwargs), mocked

    def test_defaults_to_50_and_reports_more(self):
        page, mocked = self.list_runs(120)
        self.assertEqual(len(page["items"]), 50)
        self.assertIsNotNone(page["next_cursor"])
        mocked.assert_called_once_with(limit=51, offset=0)  # one extra row detects another page

    def test_follows_cursor_to_the_end_without_gaps_or_repeats(self):
        seen, cursor, pages = [], None, 0
        with patch("costguard.db.list_comparisons", side_effect=fake_rows(7)):
            while True:
                page = mcp_server.list_reports(limit=3, cursor=cursor)
                seen += [row["id"] for row in page["items"]]
                pages += 1
                cursor = page["next_cursor"]
                if cursor is None:
                    break
        self.assertEqual(seen, [f"r{i}" for i in range(7)])
        self.assertEqual(pages, 3)

    def test_exact_multiple_has_no_trailing_cursor(self):
        page, _ = self.list_runs(50)
        self.assertEqual(len(page["items"]), 50)
        self.assertIsNone(page["next_cursor"])

    def test_empty_result(self):
        page, _ = self.list_runs(0)
        self.assertEqual(page, {"items": [], "next_cursor": None})

    def test_limit_is_capped_at_200_and_must_be_positive(self):
        page, mocked = self.list_runs(500, limit=10_000)
        self.assertEqual(len(page["items"]), 200)
        mocked.assert_called_once_with(limit=201, offset=0)
        for bad in (0, -5):
            with patch("costguard.db.list_artifacts", side_effect=fake_rows(3)):
                with self.assertRaises(ToolError):
                    mcp_server.list_runs(limit=bad)

    def test_invalid_cursor_is_a_tool_error(self):
        for bad in ("!!!", "bm90LWEtY3Vyc29y", mcp_server._encode_cursor(-1)):
            with patch("costguard.db.list_artifacts", side_effect=fake_rows(3)) as mocked:
                with self.assertRaises(ToolError, msg=bad):
                    mcp_server.list_runs(cursor=bad)
                mocked.assert_not_called()

    def test_cursor_round_trips_and_is_opaque_text(self):
        cursor = mcp_server._encode_cursor(150)
        self.assertEqual(mcp_server._decode_cursor(cursor), 150)
        self.assertNotIn("150", cursor)
        self.assertEqual(mcp_server._decode_cursor(None), 0)

    def test_investigations_use_the_same_paging(self):
        with patch("costguard.db.list_investigations", side_effect=fake_rows(4)):
            page = mcp_server.list_investigations(limit=2)
        self.assertEqual([row["id"] for row in page["items"]], ["r0", "r1"])
        self.assertIsNotNone(page["next_cursor"])


class DbListSignatureTests(unittest.TestCase):
    def test_offset_defaults_keep_existing_callers_unchanged(self):
        import inspect
        from costguard import db
        for fn in (db.list_artifacts, db.list_comparisons, db.list_investigations):
            params = inspect.signature(fn).parameters
            self.assertEqual((params["limit"].default, params["offset"].default), (50, 0))


if __name__ == "__main__":
    unittest.main()
