import contextlib
import tempfile
import unittest
from pathlib import Path

from video_groups import catalog_cte
from localtube import catalog, config, database
from query_indexes import QUERY_INDEXES, ensure_query_indexes
from tests.helpers import CatalogTestCase
from video_filters import VideoFilters


class QueryIndexTests(CatalogTestCase):
    def setUp(self):
        super().setUp()
        self.write_video("alpha_copy", "playlists", "Archive", "a" * 11,
                         "Alternative alpha metadata", mtime=9000)
        self.write_video("invalid", "channels", "Shared", "invalid-id",
                         "Separate invalid identity", media_size=10)
        self.reindex()
        with contextlib.closing(database.connect_db()) as con:
            con.execute("UPDATE videos SET is_paywalled = 1 WHERE youtube_id = ?", ("b" * 11,))
            for name in QUERY_INDEXES:
                con.execute(f"DROP INDEX IF EXISTS {name}")
            con.commit()

    def plan(self, con, query, params=()):
        return "\n".join(row["detail"] for row in con.execute("EXPLAIN QUERY PLAN " + query, params))

    def test_existing_catalog_migration_is_idempotent_and_keeps_rows(self):
        with contextlib.closing(database.connect_db()) as con:
            before = [tuple(row) for row in con.execute("SELECT * FROM videos ORDER BY id")]
            ensure_query_indexes(con)
            schema = [tuple(row) for row in con.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' ORDER BY name"
            )]
            ensure_query_indexes(con)
            self.assertEqual(schema, [tuple(row) for row in con.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' ORDER BY name"
            )])
            self.assertTrue(set(QUERY_INDEXES).issubset({row[0] for row in schema}))
            self.assertEqual(before, [tuple(row) for row in con.execute("SELECT * FROM videos ORDER BY id")])

    def test_index_migration_does_not_commit_callers_changes(self):
        with contextlib.closing(database.connect_db()) as con:
            con.execute("UPDATE videos SET title = 'Uncommitted title' WHERE id = ?",
                        (self.video("alpha")["id"],))
            ensure_query_indexes(con)
            self.assertTrue(con.in_transaction)
            con.rollback()
            self.assertEqual(con.execute("SELECT title FROM videos WHERE id = ?",
                                        (self.video("alpha")["id"],)).fetchone()[0],
                             "Alpha orbit — Observación")
            self.assertFalse(set(QUERY_INDEXES).intersection(
                row["name"] for row in con.execute("PRAGMA index_list(videos)")
            ))

    def test_grouping_filters_all_sort_orders_and_pagination_keep_the_same_results(self):
        cases = [
            {}, {"source_kind": "channels", "collection_name": "Shared"},
            {"source_kind": "playlists", "collection_name": "Archive"},
            {"media": "available"}, {"media": "missing"},
            {"media": "missing", "exclude_paywalled": True},
            {"q": "Alternative"}, {"filters": VideoFilters(duration_min=1)},
        ]
        with contextlib.closing(database.connect_db()) as con:
            def snapshots():
                result = []
                for filters in cases:
                    for sort in catalog.SORTS:
                        for items, page in (("all", 1), ("paged", 1), ("paged", 2)):
                            result.append(catalog.fetch_video_page(con, sort=sort, items=items,
                                                               page=page, **filters))
                    result.append(catalog.count_matching_videos(con, **filters))
                    result.append(catalog.select_matching_video_ids(con, **filters))
                return result

            before = snapshots()
            ensure_query_indexes(con)
            self.assertEqual(before, snapshots())

    def test_resolved_queries_use_preference_and_paywall_indexes_without_media_sort(self):
        with contextlib.closing(database.connect_db()) as con:
            ensure_query_indexes(con)
            plan = self.plan(con, catalog_cte(config.VIDEO_COLS) +
                             "SELECT * FROM resolved_videos WHERE id = ?", (self.video("alpha")["id"],))
            self.assertIn("idx_videos_media_preference", plan)
            self.assertIn("idx_videos_paywalled", plan)
            self.assertNotIn("TEMP B-TREE FOR", plan)

    def test_collection_queries_and_membership_use_their_lookup_indexes(self):
        with contextlib.closing(database.connect_db()) as con:
            ensure_query_indexes(con)
            query = catalog_cte(config.VIDEO_COLS) + """
                SELECT COUNT(DISTINCT video_group_key) FROM resolved_videos
                WHERE is_collection_meta = 0 AND collection_rel = ?
            """
            plan = self.plan(con, query, ("channels/Shared",))
            self.assertIn("idx_videos_collection_groups (collection_rel=?)", plan)
            query = catalog_cte(config.VIDEO_COLS) + """
                SELECT DISTINCT source_kind, collection_name FROM resolved_videos
                WHERE is_collection_meta = 0 AND video_group_key = ?
            """
            plan = self.plan(con, query, ("youtube:" + "a" * 11,))
            self.assertIn("idx_videos_group_key (<expr>=?)", plan)

    def test_collection_counts_group_in_index_order(self):
        with contextlib.closing(database.connect_db()) as con:
            queries = []
            con.set_trace_callback(queries.append)
            try:
                before = catalog.enrich_collection_counts(con, [
                    {"rel_path": "channels/Shared"}, {"rel_path": "playlists/Archive"},
                ])
            finally:
                con.set_trace_callback(None)
            query = queries[-1]
            before_plan = self.plan(con, query)
            ensure_query_indexes(con)
            self.assertEqual(before, catalog.enrich_collection_counts(con, [
                {"rel_path": "channels/Shared"}, {"rel_path": "playlists/Archive"},
            ]))
            after_plan = self.plan(con, query)
            self.assertIn("idx_videos_collection_groups (collection_rel=?)", after_plan)
            # The outer aggregation still groups collection totals, but the
            # larger inner aggregation reads identities directly in index order.
            self.assertEqual(before_plan.count("TEMP B-TREE FOR GROUP BY"), 2)
            self.assertEqual(after_plan.count("TEMP B-TREE FOR GROUP BY"), 1)

    def test_actual_grouped_page_queries_use_indexes(self):
        with contextlib.closing(database.connect_db()) as con:
            ensure_query_indexes(con)
            queries = []
            con.set_trace_callback(queries.append)
            try:
                catalog.fetch_video_page(con)
            finally:
                con.set_trace_callback(None)
            self.assertEqual(len(queries), 2)
            for query in queries:
                plan = self.plan(con, query)
                self.assertIn("idx_videos_media_preference", plan)
                self.assertIn("idx_videos_paywalled", plan)
                self.assertIn("idx_videos_group_key", plan)
                self.assertNotIn("TEMP B-TREE FOR LAST 4 TERMS OF ORDER BY", plan)


class QueryIndexWorkTests(unittest.TestCase):
    """Measure SQLite work for real browsing queries without timing assumptions."""

    def test_grouped_browsing_reduces_work_and_preserves_results(self):
        with tempfile.TemporaryDirectory(prefix="localtube-query-indexes-") as directory:
            db_path = Path(directory) / "catalog.sqlite3"
            database.init_db(db_path=db_path)
            with contextlib.closing(database.connect_db(db_path)) as con:
                # Copies across collections exercise media resolution and
                # grouping; some identities are missing or marked as paid.
                con.executemany(
                    "INSERT INTO videos (source_kind, collection_name, collection_rel, "
                    "info_rel, media_rel, thumb_rel, title, youtube_id, mtime, timestamp, "
                    "is_paywalled) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        (
                            "channels" if copy == 0 else "playlists", f"Collection {number % 20}",
                            f"{'channels' if copy == 0 else 'playlists'}/Collection {number % 20}",
                            f"{number}-{copy}.info.json", f"{number}.mp4" if number % 4 else None,
                            f"{number}.jpg" if number % 2 else None, f"Video {number:05}",
                            f"{number:011}", number, number * 2, number % 11 == 0,
                        )
                        for number in range(1800) for copy in range(2)
                    ),
                )
                con.commit()
                for name in QUERY_INDEXES:
                    con.execute(f"DROP INDEX {name}")

                def measure(filters):
                    batches = 0

                    def progress():
                        nonlocal batches
                        batches += 1

                    con.set_progress_handler(progress, 100)
                    try:
                        result = catalog.fetch_video_page(con, **filters)
                    finally:
                        con.set_progress_handler(None, 0)
                    return result, batches

                cases = (
                    {}, {"source_kind": "channels", "collection_name": "Collection 1"},
                    {"media": "missing", "exclude_paywalled": True},
                )
                before = [measure(filters) for filters in cases]
                ensure_query_indexes(con)
                for filters, (expected, baseline_work) in zip(cases, before):
                    with self.subTest(filters=filters):
                        result, indexed_work = measure(filters)
                        self.assertEqual(expected, result)
                        # Compare VM work, not elapsed time: scheduling and disk
                        # caches cannot make this check pass or fail.
                        self.assertLess(indexed_work, baseline_work * 0.95)
