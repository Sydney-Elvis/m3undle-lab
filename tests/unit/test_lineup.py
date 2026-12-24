import sqlite3
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
