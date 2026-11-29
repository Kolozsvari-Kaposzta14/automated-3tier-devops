"""Offline tests for the production lifecycle transaction journal."""

import json
import stat
import tempfile
import unittest
from pathlib import Path

from production_lifecycle import (
    create_transaction,
    load_transaction,
    transition_transaction,
)


class TransactionTests(unittest.TestCase):
    """Test journal behavior without touching real infrastructure."""

    def setUp(self):
        # Every test receives an independent temporary directory.
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

        self.root = Path(self.temp.name)
        self.journal = self.root / "production-transaction.json"

        self.source = "sha-aaaaaaaaaaaa-100-1"
        self.target = "sha-bbbbbbbbbbbb-200-1"

    def create(self):
        return create_transaction(
            self.journal,
            operation="update",
            source_release=self.source,
            target_release=self.target,
        )

    def test_create_prepared_transaction(self):
        record = self.create()

        self.assertEqual(record["status"], "prepared")
        self.assertEqual(record["operation"], "update")
        self.assertEqual(record["source_release"], self.source)
        self.assertEqual(record["target_release"], self.target)
        self.assertEqual(load_transaction(self.journal), record)

    def test_private_file_permissions(self):
        self.create()

        mode = stat.S_IMODE(self.journal.stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_existing_transaction_cannot_be_overwritten(self):
        original = self.create()

        with self.assertRaises((RuntimeError, FileExistsError)):
            self.create()

        self.assertEqual(load_transaction(self.journal), original)

    def test_same_release_is_rejected(self):
        with self.assertRaises((RuntimeError, ValueError)):
            create_transaction(
                self.journal,
                operation="update",
                source_release=self.source,
                target_release=self.source,
            )

        self.assertFalse(self.journal.exists())

    def test_invalid_operation_is_rejected(self):
        with self.assertRaises((RuntimeError, ValueError)):
            create_transaction(
                self.journal,
                operation="invalid",
                source_release=self.source,
                target_release=self.target,
            )

    def test_invalid_release_tag_is_rejected(self):
        with self.assertRaises((RuntimeError, ValueError)):
            create_transaction(
                self.journal,
                operation="update",
                source_release=self.source,
                target_release="../../invalid",
            )

    def test_valid_update_transitions(self):
        self.create()

        for status in (
            "authorized",
            "applying",
            "validation_pending",
            "accepted",
        ):
            transition_transaction(self.journal, status)

            self.assertEqual(
                load_transaction(self.journal)["status"],
                status,
            )

    def test_cannot_skip_authorization(self):
        original = self.create()

        with self.assertRaises((RuntimeError, ValueError)):
            transition_transaction(self.journal, "applying")

        self.assertEqual(load_transaction(self.journal), original)

    def test_cannot_skip_validation(self):
        self.create()
        transition_transaction(self.journal, "authorized")
        transition_transaction(self.journal, "applying")

        with self.assertRaises((RuntimeError, ValueError)):
            transition_transaction(self.journal, "accepted")

    def test_failed_update_requires_recovery(self):
        self.create()
        transition_transaction(self.journal, "authorized")
        transition_transaction(self.journal, "applying")
        transition_transaction(self.journal, "recovery_required")

        self.assertEqual(
            load_transaction(self.journal)["status"],
            "recovery_required",
        )

    def test_recovery_cannot_be_silently_accepted(self):
        self.create()
        transition_transaction(self.journal, "authorized")
        transition_transaction(self.journal, "applying")
        transition_transaction(self.journal, "recovery_required")

        with self.assertRaises((RuntimeError, ValueError)):
            transition_transaction(self.journal, "accepted")

    def test_accepted_transaction_is_terminal(self):
        self.create()

        for status in (
            "authorized",
            "applying",
            "validation_pending",
            "accepted",
        ):
            transition_transaction(self.journal, status)

        with self.assertRaises((RuntimeError, ValueError)):
            transition_transaction(self.journal, "applying")

    def test_corrupted_journal_is_rejected(self):
        self.create()
        self.journal.write_text("{invalid JSON")

        with self.assertRaises((RuntimeError, ValueError)):
            load_transaction(self.journal)

    def test_unknown_status_is_rejected(self):
        record = self.create()
        record["status"] = "unknown"
        self.journal.write_text(json.dumps(record))

        with self.assertRaises((RuntimeError, ValueError)):
            load_transaction(self.journal)

    def test_insecure_permissions_are_rejected(self):
        self.create()
        self.journal.chmod(0o644)

        with self.assertRaises((RuntimeError, ValueError)):
            load_transaction(self.journal)

    def test_symlink_journal_is_rejected(self):
        self.create()

        alias = self.root / "alias.json"
        alias.symlink_to(self.journal)

        with self.assertRaises((RuntimeError, ValueError)):
            load_transaction(alias)


class JournalSecurityTests(unittest.TestCase):
    """Exercise unsafe inputs and interrupted filesystem operations."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

        self.root = Path(self.temp.name)
        self.journal = self.root / "production-transaction.json"

    def create(self, operation="update"):
        return create_transaction(
            self.journal,
            operation=operation,
            source_release="sha-aaaaaaaaaaaa-100-1",
            target_release="sha-bbbbbbbbbbbb-200-1",
        )

    def advance_to_validation(self):
        for status in (
            "authorized",
            "applying",
            "validation_pending",
        ):
            transition_transaction(self.journal, status)

    def test_successful_rollback(self):
        self.create(operation="rollback")
        self.advance_to_validation()

        result = transition_transaction(
            self.journal, "rolled_back"
        )

        self.assertEqual(result["status"], "rolled_back")

        with self.assertRaises(RuntimeError):
            transition_transaction(self.journal, "applying")

    def test_update_cannot_be_marked_rolled_back(self):
        self.create()
        self.advance_to_validation()

        original = self.journal.read_bytes()

        with self.assertRaises(RuntimeError):
            transition_transaction(self.journal, "rolled_back")

        self.assertEqual(self.journal.read_bytes(), original)

    def test_rollback_cannot_be_marked_accepted(self):
        self.create(operation="rollback")
        self.advance_to_validation()

        original = self.journal.read_bytes()

        with self.assertRaises(RuntimeError):
            transition_transaction(self.journal, "accepted")

        self.assertEqual(self.journal.read_bytes(), original)

    def test_duplicate_json_keys(self):
        self.create()

        raw = self.journal.read_text()
        raw = raw.replace(
            '"status": "prepared"',
            '"status": "prepared", "status": "accepted"',
        )

        self.journal.write_text(raw)

        with self.assertRaisesRegex(RuntimeError, "Duplicate"):
            load_transaction(self.journal)

    def test_oversized_journal(self):
        self.create()
        self.journal.write_bytes(b"x" * 65537)

        with self.assertRaisesRegex(RuntimeError, "size limit"):
            load_transaction(self.journal)

    def test_fifo_rejected(self):
        import os

        os.mkfifo(self.journal, 0o600)

        with self.assertRaises(RuntimeError):
            load_transaction(self.journal)

    def test_directory_rejected(self):
        self.journal.mkdir(mode=0o700)

        with self.assertRaises(RuntimeError):
            load_transaction(self.journal)

    def test_invalid_schema_versions(self):
        original = self.create()

        for version in (0, 2, True, "1", None):
            with self.subTest(version=version):
                record = dict(original)
                record["schema_version"] = version
                self.journal.write_text(json.dumps(record))

                with self.assertRaises(RuntimeError):
                    load_transaction(self.journal)

    def test_unexpected_fields_rejected(self):
        record = self.create()
        record["unexpected"] = True

        self.journal.write_text(json.dumps(record))

        with self.assertRaises(RuntimeError):
            load_transaction(self.journal)

    def test_missing_fields_rejected(self):
        record = self.create()
        del record["transaction_id"]

        self.journal.write_text(json.dumps(record))

        with self.assertRaises(RuntimeError):
            load_transaction(self.journal)

    def test_invalid_timestamps(self):
        original = self.create()

        for created, updated in (
            (0, 1),
            (2, 1),
            (True, 2),
            ("1", 2),
        ):
            with self.subTest(created=created, updated=updated):
                record = dict(original)
                record["created_at_epoch"] = created
                record["updated_at_epoch"] = updated

                self.journal.write_text(json.dumps(record))

                with self.assertRaises(RuntimeError):
                    load_transaction(self.journal)

    def test_backwards_clock(self):
        from unittest.mock import patch

        original = self.create()

        with patch("production_lifecycle.time.time", return_value=1):
            updated = transition_transaction(
                self.journal, "authorized"
            )

        self.assertEqual(
            updated["updated_at_epoch"],
            original["updated_at_epoch"],
        )

    def test_atomic_replace_failure_preserves_original(self):
        from unittest.mock import patch

        self.create()
        original = self.journal.read_bytes()

        # Simulate failure before atomic publication.
        with patch(
            "production_lifecycle.os.replace",
            side_effect=OSError("Simulated replacement failure"),
        ):
            with self.assertRaises(OSError):
                transition_transaction(self.journal, "authorized")

        self.assertEqual(self.journal.read_bytes(), original)

        # Failed operations must clean up temporary files.
        self.assertEqual(
            list(self.root.glob(".production-transaction-*.tmp")),
            [],
        )

    def test_file_fsync_failure_preserves_original(self):
        from unittest.mock import patch

        self.create()
        original = self.journal.read_bytes()

        # Simulate failure while synchronizing the temporary file.
        with patch(
            "production_lifecycle.os.fsync",
            side_effect=OSError("Simulated fsync failure"),
        ):
            with self.assertRaises(OSError):
                transition_transaction(self.journal, "authorized")

        self.assertEqual(self.journal.read_bytes(), original)

    def test_concurrent_creation_has_one_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        barrier = Barrier(8)

        def worker():
            barrier.wait(timeout=10)

            try:
                self.create()
                return True
            except FileExistsError:
                return False

        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(
                lambda _: worker(), range(8)
            ))

        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 7)

        self.assertEqual(
            load_transaction(self.journal)["status"],
            "prepared",
        )

    def test_interrupted_writer_preserves_original(self):
        import subprocess
        import sys

        self.create()
        original = self.journal.read_bytes()

        # Terminate a separate process immediately before
        # it publishes the replacement journal.
        child_code = """
import os
import sys
from unittest.mock import patch
from production_lifecycle import transition_transaction

with patch(
    "production_lifecycle.os.replace",
    side_effect=lambda *args: os._exit(73),
):
    transition_transaction(sys.argv[1], "authorized")
"""

        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                child_code,
                str(self.journal),
            ],
            timeout=10,
            check=False,
        )

        self.assertEqual(result.returncode, 73)
        self.assertEqual(self.journal.read_bytes(), original)

        self.assertEqual(
            load_transaction(self.journal)["status"],
            "prepared",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
