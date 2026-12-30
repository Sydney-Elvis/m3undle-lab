import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from m3undle_lab import lineup

M3U = (
    "#EXTM3U\n"
    '#EXTINF:-1 tvg-id="one.example" tvg-chno="100" group-title="News, World",Channel, One\n'
    "http://127.0.0.1:8080/stream/abc_-123\n"
)


class LineupTests(unittest.TestCase):
    def test_parse_m3u_reads_identity(self) -> None:
        self.assertEqual(
            [lineup.Entry("Channel, One", "News, World", "100", "one.example", "/stream/abc_-123")],
            lineup.parse_m3u(M3U),
        )

    def test_has_multi_source_follows_the_applied_migrations(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            database = sqlite3.connect(Path(temp) / "m3undle.db")
            database.execute("CREATE TABLE __EFMigrationsHistory (MigrationId TEXT)")
            database.commit()
            self.assertFalse(lineup.has_multi_source(Path(temp)))
            database.execute("INSERT INTO __EFMigrationsHistory VALUES ('1_AddPublishedChannelIdentity')")
            database.commit()
            self.assertTrue(lineup.has_multi_source(Path(temp)))
            database.close()

    def test_capability_checks_skip_old_builds_but_not_faults(self) -> None:
        client = mock.Mock(profile_id="profile")
        for status, supported in ((200, True), (404, False), (405, False)):
            client.get.return_value = (status, None)
            self.assertIs(supported, lineup.has_backup_sources(client))
        for status, supported in ((400, True), (404, False), (405, False)):
            client._request.return_value = (status, None)
            self.assertIs(supported, lineup.has_provider_order(client))

        for status in (0, 401, 500):
            client.get.return_value = client._request.return_value = (status, None)
            with self.assertRaises(RuntimeError):
                lineup.has_backup_sources(client)
            with self.assertRaises(RuntimeError):
                lineup.has_provider_order(client)

    def test_wait_published_reports_whether_the_lineup_came(self) -> None:
        with mock.patch.object(lineup, "published", side_effect=[{}, {"One": 1}]), mock.patch.object(lineup.time, "sleep"):
            self.assertEqual((True, {"One": 1}), lineup.wait_published(mock.Mock(), bool))
        with mock.patch.object(lineup, "published", return_value={}):
            self.assertEqual((False, {}), lineup.wait_published(mock.Mock(), bool, timeout_seconds=0.0))


if __name__ == "__main__":
    unittest.main()
