"""Unit tests for filter_plugins/family_map.py and test_plugins/family_map.py."""
import importlib.util
import pathlib
import unittest

HERE = pathlib.Path(__file__).resolve().parent


def load(rel, name):
    spec = importlib.util.spec_from_file_location(name, HERE.parent / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


F = load("filter_plugins/family_map.py", "fm_filters")
T = load("test_plugins/family_map.py", "fm_tests")
PHONES = [{"user": "bob"}, {"user": "alice"}, {"user": "carol"}]


class FriendsTest(unittest.TestCase):
    def test_lines_sorted_self_included(self):
        lines = F.family_map_friends_lines(PHONES, {"alice": ["bob"], "bob": ["alice", "carol"]}, "phone")
        self.assertEqual(lines, [
            'alice-phone ["alice/phone","bob/phone"]',
            'bob-phone ["alice/phone","bob/phone","carol/phone"]',
            'carol-phone ["carol/phone"]',
        ])

    def test_default_nobody(self):
        self.assertEqual(F.family_map_friends_lines([{"user": "alice"}], {}, "phone"),
                         ['alice-phone ["alice/phone"]'])

    def test_unknown_friend_refused(self):
        with self.assertRaises(ValueError):
            F.family_map_friends_lines(PHONES, {"alice": ["mallory"]}, "phone")

    def test_unknown_owner_refused(self):
        with self.assertRaises(ValueError):
            F.family_map_friends_lines(PHONES, {"mallory": ["alice"]}, "phone")


class NetTest(unittest.TestCase):
    POOLS = [{"base": "172.20.0.0/14", "size": 24}, {"base": "172.24.0.0/14", "size": 24}]
    AVOID = ["172.17.0.1/16", "172.30.10.0/24"]

    def problems(self, subnet="172.29.17.0/28", gw="172.29.17.1", hosts=("172.29.17.2", "172.29.17.3", "172.29.17.4")):
        return F.family_map_net_problems(subnet, gw, list(hosts), "172.16.0.0/12", self.POOLS, self.AVOID)

    def test_default_fits(self):
        self.assertEqual(self.problems(), [])

    def test_inside_pool_refused(self):
        self.assertTrue(self.problems("172.20.5.0/28", "172.20.5.1", ("172.20.5.2", "172.20.5.3", "172.20.5.4")))

    def test_outside_range_refused(self):
        self.assertTrue(self.problems("10.0.0.0/28", "10.0.0.1", ("10.0.0.2", "10.0.0.3", "10.0.0.4")))

    def test_duplicate_or_outside_host_refused(self):
        self.assertTrue(self.problems(hosts=("172.29.17.2", "172.29.17.2", "172.29.17.4")))
        self.assertTrue(self.problems(hosts=("172.29.17.2", "172.29.17.3", "172.29.17.15")))

    def test_host_overlaps(self):
        lines = ["familymap 172.29.17.0/28", "research 172.29.16.0/28", "other 172.29.17.8/29"]
        self.assertEqual(F.family_map_network_overlaps("172.29.17.0/28", lines, "familymap"), ["other (172.29.17.8/29)"])


class UserTest(unittest.TestCase):
    def test_names(self):
        ok = ["alice", "a", "bob2", "a" * 32]
        bad = ["", "Alice", "2bob", "a-b", "a b", "a" * 33, None, "alice\n"]
        self.assertTrue(all(T.family_map_user(n) for n in ok))
        self.assertFalse(any(T.family_map_user(n) for n in bad))


if __name__ == "__main__":
    unittest.main()
