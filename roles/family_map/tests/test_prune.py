"""Unit tests for files/family_map_prune.py (docs/CONTRACTS.md §18.5). Run: python3 -m unittest (from this dir)."""
import importlib.util
import os
import pathlib
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("prune", HERE.parent / "files" / "family_map_prune.py")
prune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune)

NOW = "2026-12-12T03:40:00Z"   # cutoff 2026-11-12T03:40:00Z
NOW_EPOCH = 1797046800          # NOW as a Unix time


def line(ts):
    return '%s\t*                 \t{"_type":"location","lat":1,"lon":2}\n' % ts


class PruneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = pathlib.Path(self.tmp.name)
        self.dev = self.store / "rec" / "alice" / "phone"
        self.dev.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, *stamps, mode=0o600, age=86400):
        """Writes the file and dates its mtime `age` seconds before NOW (default a day: settled)."""
        p = self.dev / name
        p.write_text("".join(line(s) for s in stamps))
        os.chmod(p, mode)
        os.utime(p, (NOW_EPOCH - age, NOW_EPOCH - age))
        return p

    def run_prune(self):
        return prune.main(["--store", str(self.store), "--days", "30", "--now", NOW])

    def test_old_month_deleted(self):
        p = self.write("2026-10.rec", "2026-10-01T00:00:00Z", "2026-10-31T23:59:59Z")
        self.assertEqual(self.run_prune(), 0)
        self.assertFalse(p.exists())

    def test_boundary_month_rewritten_keeps_mode(self):
        p = self.write("2026-11.rec", "2026-11-01T00:00:00Z", "2026-11-12T03:39:59Z",
                       "2026-11-12T03:40:00Z", "2026-11-30T12:00:00Z", mode=0o640)
        self.assertEqual(self.run_prune(), 0)
        self.assertEqual(p.read_text(), line("2026-11-12T03:40:00Z") + line("2026-11-30T12:00:00Z"))
        self.assertEqual(p.stat().st_mode & 0o777, 0o640)
        self.assertEqual([x.name for x in self.dev.iterdir()], ["2026-11.rec"])  # no temp file left

    def test_current_month_untouched(self):
        p = self.write("2026-12.rec", "2026-12-01T00:00:00Z")
        before = p.read_bytes()
        self.run_prune()
        self.assertEqual(p.read_bytes(), before)

    def test_current_month_never_pruned_even_if_old_lines(self):
        # Clock skew or late uploads: the file the Recorder appends to is never rewritten.
        p = self.write("2026-12.rec", "2025-01-01T00:00:00Z")
        self.run_prune()
        self.assertTrue(p.exists())

    def test_untimestamped_lines_kept(self):
        p = self.dev / "2026-10.rec"
        p.write_text("garbage\n" + line("2026-10-01T00:00:00Z"))
        os.utime(p, (NOW_EPOCH - 86400, NOW_EPOCH - 86400))
        self.run_prune()
        self.assertEqual(p.read_text(), "garbage\n")

    def test_symlink_and_other_files_skipped(self):
        target = self.store / "outside.rec"
        target.write_text(line("2020-01-01T00:00:00Z"))
        (self.dev / "2020-01.rec").symlink_to(target)
        other = self.dev / "notes.txt"
        other.write_text(line("2020-01-01T00:00:00Z"))
        self.assertEqual(self.run_prune(), 0)
        self.assertTrue(target.exists())
        self.assertEqual(target.read_text(), line("2020-01-01T00:00:00Z"))
        self.assertTrue(other.exists())

    def test_symlinked_dir_not_followed(self):
        outside = self.store / "elsewhere"
        outside.mkdir()
        victim = outside / "2020-01.rec"
        victim.write_text(line("2020-01-01T00:00:00Z"))
        (self.store / "rec" / "bob").symlink_to(outside)
        self.run_prune()
        self.assertTrue(victim.exists())

    def test_recently_modified_file_left_alone(self):
        # A phone back online appends to an older month: give it an hour to settle.
        p = self.write("2026-10.rec", "2026-10-01T00:00:00Z", age=600)
        self.assertEqual(self.run_prune(), 0)
        self.assertTrue(p.exists())

    def test_far_future_file_dropped(self):
        # A phone with its clock months ahead: the Recorder files by the phone's timestamp, so 2027-03.rec.
        p = self.write("2027-03.rec", "2027-03-01T00:00:00Z")
        self.assertEqual(self.run_prune(), 0)
        self.assertFalse(p.exists())

    def test_next_month_within_a_day_kept(self):
        # A clock a few hours ahead around midnight on the 31st is normal, not an error.
        p = self.write("2027-01.rec", "2026-12-13T01:00:00Z")
        self.assertEqual(self.run_prune(), 0)
        self.assertTrue(p.exists())

    def test_changed_during_read_left_for_next_run(self):
        p = self.write("2026-11.rec", "2026-11-01T00:00:00Z", "2026-11-20T00:00:00Z")
        real_open = open

        def appending_open(path, *a, **kw):
            fh = real_open(path, *a, **kw)
            if str(path) == str(p) and "r" in (a[0] if a else kw.get("mode", "r")):
                with real_open(p, "a") as w:
                    w.write(line("2026-11-21T00:00:00Z"))
            return fh
        prune.open = appending_open
        try:
            self.assertEqual(self.run_prune(), 0)
        finally:
            del prune.open
        self.assertIn("2026-11-01T00:00:00Z", p.read_text())
        self.assertIn("2026-11-21T00:00:00Z", p.read_text())

    def test_missing_rec_dir_is_fine(self):
        empty = tempfile.TemporaryDirectory()
        self.addCleanup(empty.cleanup)
        self.assertEqual(prune.main(["--store", empty.name, "--days", "30", "--now", NOW]), 0)

    def test_days_must_be_positive(self):
        with self.assertRaises(SystemExit):
            prune.main(["--store", str(self.store), "--days", "0"])


if __name__ == "__main__":
    unittest.main()
