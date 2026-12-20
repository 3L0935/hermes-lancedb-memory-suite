import importlib.util
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import lancedb
import pyarrow as pa
from lancedb.index import FTS
from plugin.store import LanceDBStore

from server.maintenance import (
    MAINTENANCE_MAX_FRAGMENTS,
    MAINTENANCE_TABLES,
    _active_index_uuids,
    _physical_index_uuids,
    _try_lock_file_exclusive,
    _unlock_file,
    compact_lancedb,
    collect_health_diagnostics,
    compaction_plan,
    maintenance_lock_path,
    reindex_fts,
)


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("lancedb_viz_server_d5", ROOT / "server" / "server.py")
server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(server)


def create_fixture_database(path: Path) -> None:
    database = lancedb.connect(str(path))
    schema = pa.schema([pa.field("id", pa.string()), pa.field("content", pa.string())])
    for name in MAINTENANCE_TABLES:
        table = database.create_table(name, schema=schema)
        table.add([{"id": "aaaaaaaa-aaa", "content": "Project:Alpha state=active [Tier=2]"}])
        if name == "memories":
            # LanceDB 0.30.2 (the container) has no create_index(config=...).
            try:
                table.create_index("content", config=FTS(), replace=True)
            except TypeError:
                table.create_fts_index("content", replace=True)


class MaintenanceTests(unittest.TestCase):
    def test_protected_history_empty_indices_and_overhead_do_not_trigger(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch('server.maintenance.directory_size', return_value=24 * 1024**2):
                plan = compaction_plan(root, root / 'backups', estimated_after_bytes=1024,
                    diagnostics={'tables': {'memories': {
                        'current_version': 200, 'versions': 100, 'fragments': 12,
                        'cleanup_eligible_versions': 0}},
                        'fts': {'orphan_index_directories': 348}})
            self.assertFalse(plan['recommended'], plan)
            self.assertEqual({}, plan['actions'])

    def test_expired_history_can_trigger_without_a_new_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            backups = root / 'backups'
            backups.mkdir()
            (backups / '.lancedb-maintenance-state.json').write_text(json.dumps({
                'last_success_at': '2026-09-19T00:00:00',
                'table_versions': {'memories': 200}}))
            plan = compaction_plan(root, backups, estimated_after_bytes=0,
                now=lambda: datetime(2026, 9, 21), diagnostics={'tables': {'memories': {
                    'current_version': 200, 'versions': 100, 'fragments': 12,
                    'cleanup_eligible_versions': 12}}})
            self.assertTrue(plan['recommended'], plan)
            self.assertEqual({'memories': ['cleanup']}, plan['actions'])

    def test_routine_without_useful_work_creates_no_backup_or_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            create_fixture_database(root / 'db')
            with patch('server.maintenance.shutil.copytree') as copy:
                result = compact_lancedb(root / 'db', root / 'backups')
            self.assertTrue(result['success'], result)
            self.assertEqual('not_needed', result['action'])
            copy.assert_not_called()
            self.assertFalse((root / 'backups').exists())

    def test_history_diagnostics_exclude_current_and_tagged_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'db'
            create_fixture_database(path)
            db = lancedb.connect(str(path))
            table = db.open_table('memories')
            table.tags.create('protected', table.version)
            table.add([{'id': 'new', 'content': 'uniquelysearchable'}])
            with patch('server.maintenance.ROUTINE_HISTORY_RETENTION', timedelta(0)):
                health = collect_health_diagnostics(path, db, pipeline={},
                    ollama_probe=lambda: {}, table_names=['memories'])
            diagnostics = health['tables']['memories']
            self.assertEqual(len(table.list_versions()) - 2,
                             diagnostics['cleanup_eligible_versions'])

    def test_cleanup_only_preserves_fts_and_skips_second_backup_after_small_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'db'
            create_fixture_database(path)
            table = lancedb.connect(str(path)).open_table('memories')
            tagged_version = table.version
            table.tags.create('protected', tagged_version)
            table.add([{'id': 'new', 'content': 'uniquelysearchable'}])
            fragment_count = len(table.to_lance().get_fragments())
            # Cleanup alone is under test: the new row would also trip the FTS
            # lag trigger (half the table), covered by the reindex test below.
            with patch('server.maintenance.ROUTINE_HISTORY_RETENTION', timedelta(0)), \
                    patch('server.maintenance.MAINTENANCE_MAX_FTS_UNINDEXED_PCT', 100):
                first = compact_lancedb(path, root / 'backups')
                self.assertTrue(first['success'], first)
                self.assertEqual(['cleanup'], first['actions']['memories'])
                self.assertLessEqual(first['database_delta_bytes'], 0)
                latest = lancedb.connect(str(path)).open_table('memories')
                self.assertEqual(fragment_count, len(latest.to_lance().get_fragments()))
                self.assertEqual('new', latest.search('uniquelysearchable', query_type='fts').to_list()[0]['id'])
                latest.add([{'id': 'tiny', 'content': 'small subsequent write'}])
                second = compact_lancedb(path, root / 'backups')
            self.assertEqual('not_needed', second['action'], second)
            self.assertEqual(1, len(list((root / 'backups').glob('lancedb-pre-compact-*'))))
            retained = lancedb.connect(str(path)).open_table('memories')
            retained.checkout(tagged_version)
            self.assertEqual(1, retained.count_rows())

    def test_active_index_uuid_helper_accepts_dicts_and_attributes(self):
        first = str(uuid4())
        second = str(uuid4())

        class Dataset:
            def list_indices(self):
                return [{"uuid": first}, SimpleNamespace(uuid=second)]

        table = SimpleNamespace(to_lance=lambda: Dataset())

        self.assertEqual({first, second}, _active_index_uuids(table))

    def test_active_index_uuid_helper_falls_back_when_descriptions_lack_segments(self):
        active = str(uuid4())

        class Dataset:
            def describe_indices(self):
                return [SimpleNamespace(name="content_idx")]

            def list_indices(self):
                return [{"uuid": active}]

        table = SimpleNamespace(to_lance=lambda: Dataset())

        self.assertEqual({active}, _active_index_uuids(table))

    def test_active_index_uuid_helper_works_without_pylance(self):
        """The container has no lance module: to_lance() must not be the only path.

        Production symptom: to_lance() raises ImportError there, every caller got
        None, and both orphan cleanup and the bounded trigger silently never ran
        (orphan_index_directories=null on a database with 133 orphan directories).
        """
        active = str(uuid4())

        class Table:
            def list_indices(self):
                return [SimpleNamespace(index_uuid=active, index_type="FTS")]

            def to_lance(self):
                raise ImportError("The lance library is required to use this function")

        self.assertEqual({active}, _active_index_uuids(Table()))

    def test_active_index_uuid_helper_refuses_to_guess_when_uuid_is_unreadable(self):
        class Table:
            def list_indices(self):
                return [SimpleNamespace(index_type="FTS")]

            def to_lance(self):
                raise ImportError("no lance")

        self.assertIsNone(_active_index_uuids(Table()))

    def test_compaction_creates_atomic_backup_purges_only_old_compaction_backups_and_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            abandoned_index = (
                db_path / "memories.lance" / "_indices" / str(uuid4())
            )
            abandoned_index.mkdir(parents=True)
            (abandoned_index / "marker").write_text("abandoned")
            backups_path.mkdir()
            names = [
                "lancedb-pre-compact-20260909-010101",
                "lancedb-pre-compact-20260910-010101",
                "lancedb-pre-compact-20260911-010101",
            ]
            for index, name in enumerate(names):
                folder = backups_path / name
                folder.mkdir()
                (folder / "marker").write_text(name)
                os.utime(folder, (index + 1, index + 1))
            unrelated = backups_path / "pre-v41-migration"
            unrelated.mkdir()

            result = compact_lancedb(
                db_path,
                backups_path,
                mode="reclaim",
                now=lambda: datetime(2026, 9, 12, 2, 3, 4),
            )

            self.assertTrue(result["success"], result)
            self.assertEqual(names[:2], [Path(path).name for path in result["backups_deleted"]])
            self.assertTrue(Path(result["backup_created"]).is_dir())
            self.assertTrue((Path(result["backup_created"]) / "memories.lance").is_dir())
            self.assertTrue(
                (Path(result["backup_created"]) / "memories.lance" / "_indices"
                 / abandoned_index.name / "marker").is_file()
            )
            self.assertTrue(abandoned_index.exists())
            self.assertTrue(unrelated.is_dir())
            self.assertEqual(2, len(list(backups_path.glob("lancedb-pre-compact-*"))))
            self.assertEqual([], list(backups_path.glob(".*.tmp-*")))
            for name in MAINTENANCE_TABLES:
                self.assertEqual(1, result["rows"][name]["before"])
                self.assertEqual(1, result["rows"][name]["after"])
                self.assertTrue(result["rows"][name]["version_readable"])
            self.assertEqual(0, result["fts_num_unindexed_rows"])
            self.assertIsNone(result["orphan_index_directories_removed"]["memories"])
            self.assertEqual(
                "skipped_unproven_snapshot_reachability",
                result["manual_index_cleanup"],
            )
            memories = lancedb.connect(str(db_path)).open_table("memories")
            self.assertTrue(
                _active_index_uuids(memories).issubset(
                    _physical_index_uuids(db_path, "memories")
                )
            )

    def test_backup_failure_leaves_orphan_index_directory_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            orphan = db_path / "memories.lance" / "_indices" / str(uuid4())
            orphan.mkdir(parents=True)
            (orphan / "marker").write_text("must survive")

            with patch("server.maintenance.shutil.copytree", side_effect=OSError("copy failed")):
                result = compact_lancedb(db_path, backups_path, mode="reclaim")

            self.assertFalse(result["success"])
            self.assertEqual("backup", result["failed_step"])
            self.assertTrue((orphan / "marker").is_file())

    def test_manual_orphan_cleanup_is_never_attempted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            orphan = db_path / "memories.lance" / "_indices" / str(uuid4())
            orphan.mkdir(parents=True)

            result = compact_lancedb(db_path, backups_path, mode="reclaim")

            self.assertTrue(result["success"], result)
            self.assertTrue(Path(result["backup_created"]).is_dir())
            self.assertTrue(orphan.is_dir())

    def test_unknown_active_index_uuids_skip_cleanup_without_guessing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            orphan = db_path / "memories.lance" / "_indices" / str(uuid4())
            orphan.mkdir(parents=True)

            with patch("server.maintenance._active_index_uuids", return_value=None):
                result = compact_lancedb(db_path, backups_path, mode="reclaim")

            self.assertTrue(result["success"], result)
            self.assertIsNone(result["orphan_index_directories_removed"]["memories"])
            self.assertTrue(orphan.is_dir())

    def test_compaction_returns_busy_before_backup_when_writer_lock_is_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            lock_file = maintenance_lock_path(db_path).open("a+")
            _try_lock_file_exclusive(lock_file)
            try:
                result = compact_lancedb(db_path, backups_path, mode="reclaim")
            finally:
                _unlock_file(lock_file)
                lock_file.close()

            self.assertFalse(result["success"])
            self.assertEqual("lock", result["failed_step"])
            self.assertEqual("maintenance_lock_busy", result["code"])
            self.assertFalse(backups_path.exists())

    def test_store_writer_and_maintenance_share_the_mounted_database_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            store = LanceDBStore(db_path)

            self.assertEqual((db_path / ".write.lock").resolve(), Path(store.mutation_lock_path).resolve())
            self.assertEqual(Path(store.mutation_lock_path).resolve(), Path(maintenance_lock_path(db_path)).resolve())
            with store.write_batch():
                result = compact_lancedb(db_path, backups_path, mode="reclaim")

            self.assertFalse(result["success"])
            self.assertEqual("maintenance_lock_busy", result["code"])
            self.assertFalse(backups_path.exists())

    def test_compaction_refuses_insufficient_space_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            (db_path / "data.bin").write_bytes(b"x" * 64)

            result = compact_lancedb(
                db_path,
                backups_path,
                mode="reclaim",
                disk_usage=lambda _path: SimpleNamespace(free=100),
            )

            self.assertFalse(result["success"])
            self.assertEqual("disk_space", result["failed_step"])
            self.assertEqual(2 * result["size_before_bytes"], result["required_combined_bytes"])
            self.assertFalse(backups_path.exists())

    def test_plan_names_backup_and_exact_old_backups_to_purge_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            db_path.mkdir()
            (db_path / "data.bin").write_bytes(b"x" * 20)
            backups_path.mkdir()
            for index in range(3):
                folder = backups_path / f"lancedb-pre-compact-2026090{index + 1}-000000"
                folder.mkdir()
                os.utime(folder, (index + 1, index + 1))
            (backups_path / "lancedb-plugin-manual").mkdir()

            plan = compaction_plan(
                db_path, backups_path,
                estimated_after_bytes=5,
                mode="reclaim",
                now=lambda: datetime(2026, 9, 12, 2, 3, 4),
            )

            self.assertEqual("lancedb-pre-compact-20260912-020304", Path(plan["backup_to_create"]).name)
            self.assertEqual(2, len(plan["backups_to_delete"]))
            self.assertTrue(all("lancedb-pre-compact-" in path for path in plan["backups_to_delete"]))
            self.assertEqual(20, plan["size_before_bytes"])
            self.assertIsNone(plan["estimated_after_bytes"])
            self.assertTrue(plan["recommended"])
            self.assertEqual(["explicit_reclaim"], plan["trigger_reasons"])

    def test_plan_recommends_compaction_from_bounded_resource_thresholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            db_path.mkdir()

            plan = compaction_plan(
                db_path,
                backups_path,
                estimated_after_bytes=0,
                diagnostics={
                    "tables": {
                        "memories": {
                            "versions": 2,
                            "fragments": MAINTENANCE_MAX_FRAGMENTS + 1,
                        }
                    },
                    "fts": {"orphan_index_directories": None},
                },
            )

            self.assertTrue(plan["recommended"])
            self.assertEqual(1, len(plan["trigger_reasons"]))
            self.assertIn("memories.fragments", plan["trigger_reasons"][0])

    def test_overhead_estimate_does_not_promise_reclaim_or_trigger_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            db_path.mkdir()
            measured = 20 * 1024 * 1024
            with patch(
                "server.maintenance.directory_size",
                side_effect=lambda path: measured if Path(path) == db_path else 0,
            ):
                plan = compaction_plan(
                    db_path,
                    backups_path,
                    estimated_after_bytes=4 * 1024 * 1024,
                )

            self.assertFalse(plan["recommended"])
            self.assertIsNone(plan["reclaimable_bytes_estimate"])
            self.assertEqual(measured, plan["database_bytes"])
            self.assertEqual(
                measured - 4 * 1024 * 1024,
                plan["overhead_bytes_estimate"],
            )

    def test_success_state_enforces_cooldown_and_skips_unchanged_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            started = datetime(2026, 9, 12, 2, 3, 4)
            result = compact_lancedb(db_path, backups_path, mode="reclaim", now=lambda: started)
            self.assertTrue(result["success"], result)
            versions = {
                name: row["version"] for name, row in result["rows"].items()
            }
            diagnostics = {
                "tables": {
                    "memories": {
                        "current_version": versions["memories"] + 1,
                        "versions": 2,
                        "fragments": MAINTENANCE_MAX_FRAGMENTS + 1,
                    }
                }
            }
            cooldown = compaction_plan(
                db_path,
                backups_path,
                estimated_after_bytes=0,
                diagnostics=diagnostics,
                now=lambda: started + timedelta(minutes=30),
            )
            self.assertFalse(cooldown["recommended"])
            self.assertEqual("cooldown", cooldown["deferred_reason"])

            diagnostics["tables"] = {
                name: {
                    "current_version": version,
                    "versions": 99,
                    "fragments": 99,
                }
                for name, version in versions.items()
            }
            unchanged = compaction_plan(
                db_path,
                backups_path,
                estimated_after_bytes=0,
                diagnostics=diagnostics,
                now=lambda: started + timedelta(hours=2),
            )
            self.assertFalse(unchanged["recommended"])
            self.assertEqual("unchanged_since_last_success", unchanged["deferred_reason"])

    def test_routine_compaction_keeps_recent_snapshot_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            table = lancedb.connect(str(db_path)).open_table("memories")
            retained_version = int(table.version)
            table.add([{"id": "bbbbbbbb-bbb", "content": "Project:Beta state=active [Tier=2]"}])

            with patch("server.maintenance.MAINTENANCE_MAX_FRAGMENTS", 1):
                result = compact_lancedb(db_path, backups_path, mode="routine")

            self.assertTrue(result["success"], result)
            self.assertEqual(24 * 60 * 60, result["history_retention_seconds"])
            retained = lancedb.connect(str(db_path)).open_table("memories")
            retained.checkout(retained_version)
            self.assertEqual(1, retained.count_rows())

    def test_routine_compaction_reindexes_a_lagging_fts_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            table = lancedb.connect(str(db_path)).open_table("memories")
            # A tagged version made the old optimize()-based reindex fail.
            table.tags.create("protected", table.version)
            table.add([
                {"id": f"{index:08x}-new", "content": f"Project:Late{index} n={index} [Tier=3]"}
                for index in range(5)
            ])
            database = lancedb.connect(str(db_path))
            health = collect_health_diagnostics(
                db_path, database, pipeline={}, ollama_probe=lambda: {}
            )
            self.assertEqual(5, health["fts"]["num_unindexed_rows"])
            plan = compaction_plan(db_path, backups_path, estimated_after_bytes=0,
                                   diagnostics=health, mode="routine")
            self.assertIn("reindex", plan["actions"].get("memories", []), plan)

            result = compact_lancedb(db_path, backups_path, mode="routine")

            self.assertTrue(result["success"], result)
            self.assertIn("reindex", result["actions"].get("memories", []), result)
            after = collect_health_diagnostics(
                db_path, lancedb.connect(str(db_path)), pipeline={}, ollama_probe=lambda: {}
            )
            self.assertEqual(0, after["fts"]["num_unindexed_rows"])

    def test_manual_fts_reindex_folds_lagging_rows_without_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            create_fixture_database(db_path)
            table = lancedb.connect(str(db_path)).open_table("memories")
            table.tags.create("protected", table.version)
            table.add([{"id": f"{index:08x}-man", "content": f"Project:Manual{index} n={index} [Tier=3]"}
                       for index in range(3)])

            result = reindex_fts(db_path)

            self.assertTrue(result["success"], result)
            self.assertEqual("reindexed", result["action"])
            self.assertEqual(3, result["before"]["num_unindexed_rows"])
            self.assertEqual(0, result["after"]["num_unindexed_rows"])
            self.assertFalse((root / "backups").exists())
            self.assertEqual("not_needed", reindex_fts(db_path)["action"])

    def test_manual_fts_reindex_is_busy_while_a_writer_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lancedb"
            create_fixture_database(db_path)
            lock_file = maintenance_lock_path(db_path).open("a+")
            _try_lock_file_exclusive(lock_file)
            try:
                result = reindex_fts(db_path)
            finally:
                _unlock_file(lock_file)
                lock_file.close()

            self.assertFalse(result["success"])
            self.assertEqual("maintenance_lock_busy", result["code"])

    def test_explicit_reclaim_uses_zero_age_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)

            result = compact_lancedb(db_path, backups_path, mode="reclaim")

            self.assertTrue(result["success"], result)
            self.assertEqual(0, result["history_retention_seconds"])
            self.assertEqual("reclaim", result["mode"])

    def test_unreadable_new_backup_does_not_rotate_known_backups(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "lancedb"
            backups_path = root / "backups"
            create_fixture_database(db_path)
            backups_path.mkdir()
            for suffix in ("20260910-000000", "20260911-000000"):
                (backups_path / f"lancedb-pre-compact-{suffix}").mkdir()

            def reject_backup(path):
                if Path(path).resolve() != db_path.resolve():
                    raise OSError("unreadable copied database")
                return lancedb.connect(path)

            result = compact_lancedb(
                db_path,
                backups_path,
                mode="reclaim",
                connect=reject_backup,
                now=lambda: datetime(2026, 9, 12, 2, 3, 4),
            )

            self.assertFalse(result["success"])
            self.assertEqual("backup_verify", result["failed_step"])
            self.assertEqual([], result["backups_deleted"])
            self.assertEqual(3, len(list(backups_path.glob("lancedb-pre-compact-*"))))

    def test_server_rejects_second_compaction_and_compose_mounts_only_backup_root(self):
        self.assertTrue(server._compaction_lock.acquire(blocking=False))
        try:
            result = server.api_compact({"confirmed": True})
        finally:
            server._compaction_lock.release()

        self.assertEqual("compaction_in_progress", result["code"])
        compose = (ROOT / "docker-compose.yml").read_text()
        self.assertIn("- ${HERMES_HOME:-~/.hermes}/backups:/home/hermes/.hermes/backups:rw", compose)
        source = (ROOT / "server" / "server.py").read_text()
        html = (ROOT / "static" / "index.html").read_text()
        app = (ROOT / "static" / "app.js").read_text()
        self.assertIn('path == "/api/maintenance/compact"', source)
        self.assertIn('path == "/api/maintenance/compact/plan"', source)
        self.assertIn('id="compact-plan-button"', html)
        self.assertIn("loadCompactionPlan", app)
        self.assertIn("runCompaction", app)
        self.assertIn("hourly routine keeps 24 hours", html)


if __name__ == "__main__":
    unittest.main()
