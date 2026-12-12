"""Unit tests for files/family_map_friends_sync.py (docs/CONTRACTS.md §18.9): the root oneshot that trusts nothing
in the friends file the network-facing accounts service writes. Run: python3 -m unittest (from this dir)."""
import importlib.util
import os
import pathlib
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("fsync", HERE.parent / "files" / "family_map_friends_sync.py")
fs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fs)

GOOD = 'anna-phone ["andy/phone","anna/phone"]\nandy-phone ["andy/phone","anna/phone"]\n'


class FakeOcat:
    """Stands in for `docker exec <c> ocat`: a dict as the friends database, with ocat's load rules."""

    def __init__(self, db=None, load_err="", stuck=False):
        self.db, self.load_err, self.stuck, self.calls = dict(db or {}), load_err, stuck, []

    def __call__(self, argv, input=None, **kw):
        self.calls.append((argv, input))
        assert argv[:2] == ["docker", "exec"] and "ocat" in argv
        if argv[-1] == "--dump=friends":
            out = "".join("%s %s\n" % kv for kv in sorted(self.db.items()))
            return subprocess.CompletedProcess(argv, 0, out, "")
        if argv[-1] == "--load=friends":
            if not self.stuck:
                for ln in input.splitlines():
                    k, _, v = ln.partition(" ")
                    if v == "DELETE":
                        self.db.pop(k, None)
                    else:
                        self.db[k] = v
            return subprocess.CompletedProcess(argv, 0, "", self.load_err)
        raise AssertionError(argv)


class ParseTest(unittest.TestCase):
    def test_good(self):
        self.assertEqual(fs.parse_wanted(GOOD), {"anna-phone": '["andy/phone","anna/phone"]',
                                                 "andy-phone": '["andy/phone","anna/phone"]'})

    def test_refusals(self):
        for text in ('anna-phone ["andy/phone"]\n',                       # not themselves
                     'anna-phone ["anna/phone","anna/phone"]\n',          # duplicate friend
                     'anna-phone ["anna/phone"]\nanna-phone ["anna/phone"]\n',
                     'anna-phone []\n', 'anna-phone {"a":1}\n', 'anna-phone [1]\n',
                     'anna-phone ["anna/phone",\n', 'anna-tablet ["anna/tablet"]\n',
                     'Anna-phone ["Anna/phone"]\n', 'an-phone ["an/phone"]\n',
                     'anna-phone  ["anna/phone"]\n', 'anna-phone ["anna/phone"] x\n',
                     'anna-phone ["anna/phone","../x/phone"]\n', 'anna-phone ["anna/phone"]\r\n',
                     '--load=x ["a/phone"]\n', 'anna-phone DELETE\n',
                     'anna-phone ["anna/phone"]\x00\n'):
            with self.assertRaises(fs.Bad, msg=repr(text)):
                fs.parse_wanted(text)

    def test_limits(self):
        many = ",".join('"u%03d/phone"' % i for i in range(fs.MAX_FRIENDS))
        with self.assertRaises(fs.Bad):
            fs.parse_wanted('anna-phone ["anna/phone",%s]\n' % many)
        lines = "".join('u%04d-phone ["u%04d/phone"]\n' % (i, i) for i in range(fs.MAX_LINES + 1))
        with self.assertRaises(fs.Bad):
            fs.parse_wanted(lines)

    def test_plan_deletes_gone_keys(self):
        self.assertEqual(fs.plan({"anna-phone": '["anna/phone"]'},
                                 {"anna-phone": '["anna/phone"]', "gone-phone": '["gone/phone"]'}),
                         ["gone-phone DELETE"])


class ReadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.d = pathlib.Path(self.tmp.name)
        self.uid = os.getuid()

    def test_regular_file(self):
        p = self.d / "f"
        p.write_text(GOOD)
        os.chmod(p, 0o600)
        self.assertEqual(fs.read_wanted(str(p), self.uid), GOOD)

    def test_refusals(self):
        p = self.d / "f"
        p.write_text(GOOD)
        os.chmod(p, 0o620)
        with self.assertRaises(fs.Bad):
            fs.read_wanted(str(p), self.uid)                    # group writable
        os.chmod(p, 0o600)
        with self.assertRaises(fs.Bad):
            fs.read_wanted(str(p), self.uid + 1)                # wrong owner
        big = self.d / "big"
        big.write_text("x" * (fs.MAX_BYTES + 1))
        os.chmod(big, 0o600)
        with self.assertRaises(fs.Bad):
            fs.read_wanted(str(big), self.uid)
        link = self.d / "link"
        link.symlink_to(p)
        with self.assertRaises(OSError):
            fs.read_wanted(str(link), self.uid)                 # O_NOFOLLOW
        fifo = self.d / "fifo"
        os.mkfifo(fifo, 0o600)
        with self.assertRaises(fs.Bad):
            fs.read_wanted(str(fifo), self.uid)                 # refused at once, not a hang
        with self.assertRaises(fs.Bad):
            fs.read_wanted(str(self.d), self.uid)               # a directory


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.p = pathlib.Path(self.tmp.name) / "friends.wanted"
        self.p.write_text(GOOD)
        os.chmod(self.p, 0o600)

    def sync(self, fake):
        return fs.sync(str(self.p), "family-map-recorder", os.getuid(), run=fake)

    def test_loads_differences_and_deletes(self):
        fake = FakeOcat({"gone-phone": '["gone/phone"]', "anna-phone": '["andy/phone","anna/phone"]'})
        self.assertEqual(self.sync(fake), 0)
        loaded = [i for a, i in fake.calls if a[-1] == "--load=friends"]
        self.assertEqual(loaded, ['andy-phone ["andy/phone","anna/phone"]\ngone-phone DELETE\n'])
        self.assertEqual(fs.parse_dump("".join("%s %s\n" % kv for kv in fake.db.items())), fs.parse_wanted(GOOD))
        fake.calls.clear()
        self.assertEqual(self.sync(fake), 0)                    # in sync: dump only
        self.assertEqual([a[-1] for a, _ in fake.calls], ["--dump=friends"])

    def test_mismatch_after_load_fails(self):
        self.assertEqual(self.sync(FakeOcat(stuck=True)), 1)

    def test_load_stderr_fails(self):
        self.assertEqual(self.sync(FakeOcat(load_err="mdb_put: error")), 1)

    def test_bad_file_loads_nothing(self):
        self.p.write_text('anna-phone ["bob/phone"]\n')
        fake = FakeOcat()
        self.assertEqual(self.sync(fake), 1)
        self.assertEqual(fake.calls, [])

    def test_missing_file_is_fine(self):
        self.p.unlink()
        fake = FakeOcat()
        self.assertEqual(self.sync(fake), 0)
        self.assertEqual(fake.calls, [])

    def test_container_name_is_one_argument(self):
        fake = FakeOcat()
        fs.sync(str(self.p), "x; rm -rf /", os.getuid(), run=fake)
        self.assertIn("x; rm -rf /", fake.calls[0][0])         # argv list, no shell


if __name__ == "__main__":
    unittest.main()
