"""End-to-end tests: run the real bootgate CLI (real Host class) against a fake root.

Stub executables for systemctl, findmnt, udevadm, fsck, umount, rtcwake, docker and
homelab-notify sit first on PATH. They share a JSON 'world' file and log every call, so the
tests check the exact commands bootgate runs: that fsck only ever gets -n, that a reboot is
requested at most once, that --dry-run changes nothing, that sysfs re-bind writes land in the
right files. No root needed.

Run from the repo root:  python3 -m unittest discover -s roles/bootgate/files/tests -v
"""

from __future__ import annotations

import fcntl
import importlib.util
import io
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE.parent / "bootgate.py"
TEMPLATES = HERE.parents[1] / "templates"
NOTIFIER_DIR = HERE.parents[2] / "notifier/files"
UUID = "0f0e0d0c-1111-4222-8333-944445555666"  # synthetic test value, not a real disk

STUB = textwrap.dedent(
    """\
    #!{python}
    import json, os, sys
    root = os.environ["BOOTGATE_ROOT"]
    name = os.path.basename(sys.argv[0])
    args = sys.argv[1:]
    with open(os.path.join(root, "calls.jsonl"), "a") as fh:
        fh.write(json.dumps([name] + args) + "\\n")
    wpath = os.path.join(root, "world.json")
    world = json.load(open(wpath))
    dev = os.path.join(root, "dev/disk/by-uuid", world["uuid"])
    def save():
        json.dump(world, open(wpath, "w"))
    rc = 0
    if name == "systemctl":
        verb = args[0]
        units = [a for a in args[1:] if not a.startswith("-")]
        if verb == "is-system-running":
            print(world["system_state"])
        elif verb == "start" and units == ["media.mount"]:
            if os.path.exists(dev) and world.get("mount_ok", True):
                world["mounted"] = True
                save()
            else:
                print("Job for media.mount failed.", file=sys.stderr)
                rc = 1
        elif verb == "stop" and units == ["media.mount"]:
            world["mounted"] = False
            save()
    elif name == "findmnt":
        if world.get("mounted"):
            print('UUID="%s" SOURCE="/dev/sdz1" MAJ:MIN="8:1"' % world["uuid"])
        else:
            rc = 1
    elif name == "umount":
        world["mounted"] = False
        save()
    elif name == "fsck":
        print("fsck from util-linux (stub)")
        rc = world.get("fsck_rc", 0)
    sys.exit(rc)
    """
)


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.bin = self.root / "stubbin"
        self.bin.mkdir()
        stub = STUB.format(python=sys.executable)
        for name in ("systemctl", "findmnt", "udevadm", "fsck", "umount", "rtcwake", "docker", "homelab-notify"):
            path = self.bin / name
            path.write_text(stub)
            path.chmod(0o755)
        self.world = {"uuid": UUID, "system_state": "starting", "mounted": False}
        self.save_world()
        # the drive's mount point with its sentinel
        (self.root / "media").mkdir()
        (self.root / "media/.homelab-media-sentinel").write_text("homelab media drive\n")
        # sysfs: block device -> USB port 2-2 on root hub usb2
        dev_sys = (
            self.root / "sys/devices/pci0000:00/0000:00:14.0/usb2/2-2/2-2:1.0/host1/target1:0:0/1:0:0:0/block/sdz/sdz1"
        )
        dev_sys.mkdir(parents=True)
        (self.root / "sys/class/block").mkdir(parents=True)
        (self.root / "sys/class/block/sdz1").symlink_to(dev_sys)
        (self.root / "sys/bus/usb/devices/2-2").mkdir(parents=True)
        (self.root / "sys/bus/usb/drivers/usb").mkdir(parents=True)
        for f in ("bind", "unbind"):
            (self.root / "sys/bus/usb/drivers/usb" / f).write_text("")
        (self.root / "proc/sys/kernel/random").mkdir(parents=True)
        (self.root / "proc/sys/kernel/random/boot_id").write_text("e2e-boot\n")
        (self.root / "srv/homelab/stacks/media").mkdir(parents=True)
        (self.root / "srv/homelab/stacks/media/compose.yaml").write_text("services: {}\n")
        (self.root / "run/bootgate").mkdir(parents=True)
        (self.root / "dev").mkdir()
        (self.root / "dev/sdz1").write_text("")
        self.env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "BOOTGATE_ROOT": str(self.root),
            "BOOTGATE_UUID": UUID,
            "BOOTGATE_NOTIFY": str(self.bin / "homelab-notify"),
            "BOOTGATE_WAIT_SECONDS": "0.3",
            "BOOTGATE_RETRY_WAIT_SECONDS": "0.2",
            "BOOTGATE_UDEV_WAIT_SECONDS": "0.1",
            "BOOTGATE_REBIND_WAIT_SECONDS": "0.1",
            "BOOTGATE_POLL_SECONDS": "0.05",
            "BOOTGATE_USB_PAUSE_SECONDS": "0",
            "BOOTGATE_WATCH_CONFIRM_SECONDS": "0",
            "BOOTGATE_POWERCYCLE_GRACE_SECONDS": "0",
            "BOOTGATE_ALERT_RETRY_SECONDS": "0",
        }

    def tearDown(self):
        self.tmp.cleanup()

    # helpers
    def save_world(self):
        (self.root / "world.json").write_text(json.dumps(self.world))

    def plug(self):
        link = self.root / "dev/disk/by-uuid" / UUID
        link.parent.mkdir(parents=True, exist_ok=True)
        if not link.is_symlink():
            link.symlink_to("../../sdz1")

    def unplug(self):
        link = self.root / "dev/disk/by-uuid" / UUID
        if link.is_symlink():
            link.unlink()

    def run_gate(self, *args, **env):
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        return proc.returncode, proc.stdout + proc.stderr

    def calls(self, name=None):
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        return [r for r in rows if name is None or r[0] == name]

    def state(self, name):
        path = self.root / "var/lib/bootgate" / name
        return path.read_text().strip() if path.exists() else None

    def events(self):
        path = self.root / "var/lib/bootgate/history.jsonl"
        return [json.loads(x)["event"] for x in path.read_text().splitlines()] if path.exists() else []


class BootCli(CliTestCase):
    def test_boot_pass_mounts_verifies_and_records_port(self):
        self.plug()
        rc, out = self.run_gate("check", "--boot")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.state("status"), "ok")
        self.assertEqual(self.state("attempts"), "0")
        self.assertEqual(self.state("usb-port"), "2-2")
        self.assertEqual(self.events(), ["pass"])
        self.assertIn(["systemctl", "start", "--no-ask-password", "media.mount"], self.calls())
        self.assertFalse((self.root / "media/.bootgate-write-test").exists(), "write test cleans up")

    def test_boot_missing_reboots_once_then_fails_closed(self):
        (self.root / "var/lib/bootgate").mkdir(parents=True)
        (self.root / "var/lib/bootgate/usb-port").write_text("2-2\n")
        rc, out = self.run_gate("check", "--boot")
        # The stub 'reboot' returns and the host stays up, so the gate fails closed.
        self.assertEqual(rc, 1, out)
        reboots = [c for c in self.calls("systemctl") if c[1] == "reboot"]
        self.assertEqual(len(reboots), 1)
        self.assertEqual(self.state("attempts"), "1")
        self.assertEqual(self.events()[-2:], ["powercycle", "fail"])
        self.assertEqual((self.root / "sys/bus/usb/drivers/usb/unbind").read_text(), "2-2")
        self.assertEqual((self.root / "sys/bus/usb/drivers/usb/bind").read_text(), "2-2")
        self.assertIn(["udevadm", "trigger", "--action=add", "--subsystem-match=block"], self.calls())

        rc, out = self.run_gate("check", "--boot")  # the next boot, drive still missing
        self.assertEqual(rc, 1, out)
        reboots = [c for c in self.calls("systemctl") if c[1] == "reboot"]
        self.assertEqual(len(reboots), 1, "never a second power-cycle")
        self.assertEqual(self.state("status"), "failed")

    def test_rtcwake_command(self):
        rc, _ = self.run_gate("check", "--boot", BOOTGATE_POWERCYCLE_METHOD="rtcwake")
        self.assertEqual(rc, 1)
        self.assertEqual(self.calls("rtcwake"), [["rtcwake", "-m", "off", "-s", "60"]])

    def test_running_system_never_reboots(self):
        self.world["system_state"] = "degraded"
        self.save_world()
        rc, out = self.run_gate("check", "--boot")
        self.assertEqual(rc, 1, out)
        self.assertFalse([c for c in self.calls("systemctl") if c[1] == "reboot"])
        self.assertIsNone(self.state("attempts"))

    def test_fsck_is_only_ever_read_only(self):
        self.plug()
        self.world.update(mount_ok=False, fsck_rc=4, system_state="running")
        self.save_world()
        rc, out = self.run_gate("check", "--boot")
        self.assertEqual(rc, 1, out)
        fscks = self.calls("fsck")
        self.assertEqual(fscks, [["fsck", "-n", str(self.root / "dev/disk/by-uuid" / UUID)]])
        self.assertIn("run e2fsck by hand", out)

    def test_dry_run_changes_nothing(self):
        (self.root / "var/lib/bootgate").mkdir(parents=True)
        (self.root / "var/lib/bootgate/usb-port").write_text("2-2\n")
        rc, out = self.run_gate("--dry-run", "check", "--boot")
        self.assertEqual(rc, 1, out)
        self.assertEqual(sorted(os.listdir(self.root / "var/lib/bootgate")), ["usb-port"])
        mutating = [c for c in self.calls() if c[0] != "findmnt" and c[:2] != ["systemctl", "is-system-running"]]
        self.assertEqual(mutating, [], "dry-run ran a mutating command")
        self.assertEqual((self.root / "sys/bus/usb/drivers/usb/unbind").read_text(), "")
        self.assertIn("DRY-RUN would run: systemctl reboot", out)
        self.assertIn("DRY-RUN would write attempts='1'", out)

    def test_missing_config_fails_closed(self):
        rc, out = self.run_gate("check", "--boot", BOOTGATE_UUID="")
        self.assertEqual(rc, 1)
        self.assertIn("BOOTGATE_UUID", out)


class RetryWatchCli(CliTestCase):
    def test_rerun_trigger_is_consumed_and_retry_recovers(self):
        (self.root / "var/lib/bootgate").mkdir(parents=True)
        (self.root / "var/lib/bootgate/status").write_text("failed\n")
        (self.root / "var/lib/bootgate/attempts").write_text("1\n")
        (self.root / "run/bootgate/rerun").write_text("")
        self.plug()
        rc, out = self.run_gate("check", "--retry")
        self.assertEqual(rc, 0, out)
        self.assertFalse((self.root / "run/bootgate/rerun").exists())
        self.assertEqual(self.state("status"), "ok")
        self.assertEqual(self.state("attempts"), "0")
        self.assertIn(["systemctl", "start", "--no-ask-password", "docker.service"], self.calls())
        notes = self.calls("homelab-notify")
        self.assertEqual(notes[0][1:5], ["--tag", "bootgate", "--title", "Media drive back"])
        self.assertFalse([c for c in self.calls("systemctl") if c[1] == "reboot"])

    def test_watch_stops_media_stack_then_retry_brings_it_back(self):
        self.plug()
        self.assertEqual(self.run_gate("check", "--boot")[0], 0)
        self.unplug()  # the drive drops off the bus; the kernel mount goes stale
        self.world["mounted"] = True
        self.save_world()
        (self.root / "media/.homelab-media-sentinel").unlink()  # what a dead mount looks like here
        rc, out = self.run_gate("watch")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.state("status"), "media-lost")
        compose = str(self.root / "srv/homelab/stacks/media/compose.yaml")
        self.assertIn(["docker", "compose", "-f", "/srv/homelab/stacks/media/compose.yaml", "stop"], self.calls())
        self.assertTrue(pathlib.Path(compose).exists())
        title = self.calls("homelab-notify")[-1][4]
        self.assertEqual(title, "Media drive lost")

        (self.root / "media/.homelab-media-sentinel").write_text("homelab media drive\n")
        self.plug()
        rc, out = self.run_gate("check", "--retry")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.state("status"), "ok")
        self.assertIn(["docker", "compose", "-f", "/srv/homelab/stacks/media/compose.yaml", "up", "-d"], self.calls())
        self.assertEqual(self.events(), ["pass", "media-lost", "retry-pass"])

    def use_real_notifier(self, statuses, state_dir):
        """BOOTGATE_NOTIFY runs the notifier role's CLI; only the web push itself is stubbed. It
        answers with `statuses` in turn, then 201."""
        push = self.root / "push"
        push.mkdir()
        (push / "subscriptions.json").write_text(
            json.dumps([{"endpoint": "https://push.example.invalid/a", "keys": {"p256dh": "k", "auth": "a"}}])
        )
        (self.root / "notify.json").write_text(
            json.dumps({"push_dir": str(push), "state_dir": str(state_dir), "rehearsal_flag": str(self.root / "none")})
        )
        (self.root / "statuses.json").write_text(json.dumps(statuses))
        cli = self.bin / "homelab-notify"
        cli.write_text(
            textwrap.dedent(
                f"""\
                #!{sys.executable}
                import json, pathlib, sys
                sys.path.insert(0, {str(NOTIFIER_DIR)!r})
                sys.dont_write_bytecode = True
                import homelab_notify
                root = pathlib.Path({str(self.root)!r})
                def send(_sub, payload):
                    left = json.loads((root / "statuses.json").read_text())
                    status = left.pop(0) if left else 201
                    (root / "statuses.json").write_text(json.dumps(left))
                    with open(root / "pushes.jsonl", "a") as fh:
                        fh.write(json.dumps([json.loads(payload)["title"], status]) + "\\n")
                    return status
                sys.exit(homelab_notify.main(sender=send))
                """
            )
        )
        self.env.update(HOMELAB_NOTIFY_CONFIG=str(self.root / "notify.json"), HOMELAB_NOTIFY_SYSLOG="0")

    def pushes(self):
        path = self.root / "pushes.jsonl"
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def lose_drive_with_real_notifier(self, statuses, state_dir):
        self.use_real_notifier(statuses, state_dir)
        self.plug()
        self.run_gate("check", "--boot")
        self.world["mounted"] = False
        self.save_world()
        return [self.run_gate("watch") for _ in range(4)]

    def end_backoff(self):
        path = self.root / "var/lib/bootgate/lost-push-pending"
        path.write_text(json.dumps({**json.loads(path.read_text()), "due": 0}))

    def test_lost_push_goes_out_when_the_notifier_cannot_store_anything(self):
        (self.root / "blocked").write_text("")  # a file, so nothing can be created below it
        out = self.lose_drive_with_real_notifier([], self.root / "blocked/notify")
        self.assertEqual(self.pushes(), [["Media drive lost", 201]], out)

    def test_lost_push_is_retried_with_the_real_notifier(self):
        out = self.lose_drive_with_real_notifier([500, 500], self.root / "var/lib/homelab-notify")
        lost = "Media drive lost"
        self.assertEqual(self.pushes(), [[lost, 500], [lost, 500]], out)
        self.end_backoff()
        out = [self.run_gate("watch") for _ in range(2)]
        self.assertEqual(self.pushes(), [[lost, 500], [lost, 500], [lost, 201]], out)

    def test_status_command(self):
        self.plug()
        self.run_gate("check", "--boot")
        rc, out = self.run_gate("status")
        self.assertEqual(rc, 0)
        self.assertIn("status:   ok", out)
        self.assertIn("usb-port: 2-2", out)


class RerunTrigger(CliTestCase):
    """Whatever kind of entry is at the trigger path, it is removed and the check still runs."""

    def setUp(self):
        super().setUp()
        self.trigger = self.root / "run/bootgate/rerun"
        self.outside = self.root / "outside"
        self.outside.mkdir()
        (self.outside / "keep").write_text("keep\n")

    def make(self, kind):
        if kind == "file":
            self.trigger.write_text("")
        elif kind == "empty directory":
            self.trigger.mkdir()
        elif kind == "directory":
            (self.trigger / "sub").mkdir(parents=True)
            (self.trigger / "sub/file").write_text("")
            (self.trigger / "link").symlink_to(self.outside)
        elif kind == "fifo":
            os.mkfifo(self.trigger)
        elif kind == "symlink to a directory":
            self.trigger.symlink_to(self.outside)
        else:
            self.trigger.symlink_to(self.root / "nowhere")

    KINDS = ("file", "empty directory", "directory", "fifo", "symlink to a directory", "dangling symlink")

    def unit_command(self, key):
        """The command of the retry unit's `key` line, for this test's trigger path."""
        lines = (TEMPLATES / "bootgate-retry.service.j2").read_text().splitlines()
        (value,) = [line.partition("=")[2] for line in lines if line.startswith(key + "=")]
        self.assertTrue(value.startswith("-"), "a failure here must not stop the check")
        return shlex.split(value[1:].replace("{{ bootgate_run_dir }}", str(self.trigger.parent)))

    def test_the_check_removes_it_and_goes_on(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                self.make(kind)
                self.plug()
                (self.root / "var/lib/bootgate").mkdir(parents=True, exist_ok=True)
                (self.root / "var/lib/bootgate/status").write_text("failed\n")
                rc, out = self.run_gate("check", "--retry")
                self.assertEqual(rc, 0, out)
                self.assertEqual(self.state("status"), "ok", out)
                self.assertFalse(os.path.lexists(self.trigger))
                self.assertEqual((self.outside / "keep").read_text(), "keep\n")

    def test_the_unit_removes_it_first(self):
        for kind in self.KINDS:
            with self.subTest(kind=kind):
                self.make(kind)
                subprocess.run(self.unit_command("ExecStartPre"), check=True, timeout=30)
                self.assertFalse(os.path.lexists(self.trigger))
                self.assertEqual((self.outside / "keep").read_text(), "keep\n")

    def test_an_entry_that_stays_does_not_stop_the_check(self):
        bg = load_bootgate()
        self.make("directory")
        with mock.patch.dict(os.environ, self.env):
            log = bg.Log(stream=io.StringIO())
            host = bg.Host(bg.Config(), log)
        with mock.patch.object(bg.shutil, "rmtree", side_effect=OSError(16, "Device or resource busy")):
            self.assertTrue(host.clear_rerun_trigger())
        self.assertIn("could not remove", " ".join(log.lines))

    def test_the_unit_pauses_only_if_the_entry_stays(self):
        """PathExists= starts the unit again as soon as it is done, so an entry that can't be
        removed must slow it down. A request made during a run must not: it is served next."""
        (self.bin / "sleep").write_text('#!/bin/sh\necho "$@" >> "$BOOTGATE_ROOT/slept"\n')
        (self.bin / "sleep").chmod(0o755)
        command = self.unit_command("ExecStartPre")
        env = {k: self.env[k] for k in ("PATH", "BOOTGATE_ROOT")}
        for kind in (None, *self.KINDS):
            with self.subTest(kind=kind):
                if kind:
                    self.make(kind)
                subprocess.run(command, env=env, check=True, timeout=30)
                self.assertFalse((self.root / "slept").exists())
        (self.bin / "rm").write_text("#!/bin/sh\nexit 1\n")
        (self.bin / "rm").chmod(0o755)
        self.make("dangling symlink")
        subprocess.run(command, env=env, check=True, timeout=30)
        self.assertEqual((self.root / "slept").read_text(), "60\n")

    def test_the_unit_does_nothing_after_the_check(self):
        unit = (TEMPLATES / "bootgate-retry.service.j2").read_text()
        self.assertNotIn("ExecStopPost", unit)
        self.assertNotIn("ExecStartPost", unit)


def proc_stat(pid, state, start):
    """A /proc/<pid>/stat line; field 22 is the start time."""
    return f"{pid} (python3 (x) y) {state} " + " ".join(["0"] * 18) + f" {start} 0 0\n"


def load_bootgate():
    spec = importlib.util.spec_from_file_location("bootgate_inproc", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HungPopen:
    """A child stuck in uninterruptible I/O: never exits, ignores SIGKILL. wait() without a
    timeout would block forever, so here it fails the test instead of hanging the suite."""

    instances: list[HungPopen] = []

    def __init__(self, argv, **_kw):
        self.argv = argv
        self.pid = 4_000_000 + len(HungPopen.instances)
        self.killed = False
        self.returncode = None
        HungPopen.instances.append(self)

    def wait(self, timeout=None):
        if timeout is None:
            raise AssertionError("unbounded wait() on a child stuck in D-state")
        raise subprocess.TimeoutExpired(self.argv, timeout)

    def kill(self):
        self.killed = True  # SIGKILL is queued, but a D-state process does not die

    def poll(self):
        return None


class HungChildren(CliTestCase):
    """B1: a hung USB device must only ever hang a child, never the gate."""

    def setUp(self):
        super().setUp()
        HungPopen.instances = []
        self.bg = load_bootgate()
        self.real_popen = subprocess.Popen
        self.env.update(BOOTGATE_WRITE_TEST_TIMEOUT="0.2")
        self.environ = mock.patch.dict(os.environ, self.env)
        self.environ.start()
        self.out = io.StringIO()
        self.log = self.bg.Log(stream=self.out)

    def tearDown(self):
        self.environ.stop()
        super().tearDown()

    def popen_hanging(self, match):
        real = self.real_popen

        def factory(argv, **kw):
            if any(match in str(a) for a in argv):
                return HungPopen(argv, **kw)
            return real(argv, **kw)

        return mock.patch.object(self.bg.subprocess, "Popen", side_effect=factory)

    def test_run_abandons_a_child_that_ignores_sigkill(self):
        host = self.bg.Host(self.bg.Config(), self.log)
        with self.popen_hanging("hung-disk-tool"):
            started = time.monotonic()
            rc, out = host._run(["hung-disk-tool", "--read"], timeout=0.1)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(rc, 124)
        self.assertIn("could not be killed", out)
        self.assertTrue(HungPopen.instances[0].killed)
        self.assertEqual(host.last_abandoned_pid, HungPopen.instances[0].pid)

    def test_run_kills_a_merely_slow_child(self):
        host = self.bg.Host(self.bg.Config(), self.log)
        started = time.monotonic()
        rc, out = host._run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.3)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual((rc, host.last_abandoned_pid), (124, None))
        self.assertIn("killed", out)

    def test_run_captures_large_output_without_pipes(self):
        host = self.bg.Host(self.bg.Config(), self.log)
        rc, out = host._run([sys.executable, "-c", "print('x' * 1_000_000)"], timeout=30)
        self.assertEqual((rc, len(out)), (0, 1_000_000))

    def test_watch_with_a_hung_drive_reports_media_lost_and_releases_the_lock(self):
        self.plug()
        self.assertEqual(self.run_gate("check", "--boot")[0], 0)  # gate passed earlier
        # From now on every drive probe hangs in D-state (sentinel stat / write never return).
        (self.root / "proc/4000000").mkdir(parents=True)
        (self.root / "proc/4000000/stat").write_text(proc_stat(4000000, "D", 777))
        with self.popen_hanging("_probe"):
            started = time.monotonic()
            rc = self.bg.main(["watch"], log=self.log)
        self.assertLess(time.monotonic() - started, 10.0)
        self.assertEqual(rc, 0, self.out.getvalue())
        self.assertEqual(self.state("status"), "media-lost")
        last = json.loads((self.root / "var/lib/bootgate/history.jsonl").read_text().splitlines()[-1])
        self.assertEqual(last["event"], "media-lost")
        self.assertIn("still stuck", last["detail"])  # the 5 s re-check refused to stack a second probe
        self.assertIn("drive probe hung", self.out.getvalue())  # the first check
        self.assertEqual(len(HungPopen.instances), 1, "the re-check must not start a second stuck probe")
        self.assertIn("still stuck", self.out.getvalue())
        self.assertEqual((self.root / "run/bootgate-state/stuck-probe").read_text(), "4000000 777\n")
        self.assertIn(["docker", "compose", "-f", "/srv/homelab/stacks/media/compose.yaml", "stop"], self.calls())
        self.assertEqual(self.calls("homelab-notify")[-1][4], "Media drive lost")
        fd = os.open(self.root / "run/bootgate-state/.lock", os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if watch() still held it
        finally:
            os.close(fd)

    def test_sentinel_is_checked_in_the_child_not_in_the_gate(self):
        self.plug()
        self.world["mounted"] = True
        self.save_world()
        host = self.bg.Host(self.bg.Config(), self.log)
        host.cfg.write_test_timeout = 30  # a real probe runs here; 0.2 s is too short on a busy machine
        real_stat = os.stat
        sentinel = str(self.root / "media/.homelab-media-sentinel")

        def guarded_stat(path, *a, **kw):
            if str(path) == sentinel:
                raise AssertionError("the gate process touched the drive's filesystem")
            return real_stat(path, *a, **kw)

        with mock.patch.object(self.bg.os, "stat", side_effect=guarded_stat):
            self.assertEqual(host.probe_drive(), (True, "ok"))
        (self.root / "media/.homelab-media-sentinel").unlink()
        self.assertEqual(host.probe_drive(), (False, "sentinel .homelab-media-sentinel is missing"))

    def record_stuck(self, text):
        path = self.root / "run/bootgate-state/stuck-probe"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def test_stuck_record_only_counts_for_the_same_live_process(self):
        host = self.bg.Host(self.bg.Config(), self.log)
        stat = self.root / "proc/4000123/stat"
        path = self.record_stuck("4000123 777\n")  # no such /proc entry
        self.assertIsNone(host._stuck_probe())
        self.assertFalse(path.exists())
        stat.parent.mkdir(parents=True)
        for state, start, expected in (("D", 777, 4000123), ("D", 778, None), ("Z", 777, None)):
            self.record_stuck("4000123 777\n")
            stat.write_text(proc_stat(4000123, state, start))
            self.assertEqual(host._stuck_probe(), expected, (state, start))

    def test_only_the_trigger_is_used_from_the_group_writable_directory(self):
        self.plug()
        (self.root / "proc/4000123").mkdir(parents=True)
        (self.root / "proc/4000123/stat").write_text(proc_stat(4000123, "S", 777))
        (self.root / "proc/4000123/cmdline").write_bytes(b"x\0_probe\0")
        old = self.root / "run/bootgate/stuck-probe"
        for text in ("4000123\n", "4000123 777\n"):
            old.write_text(text)
            rc, out = self.run_gate("check", "--boot")
            self.assertEqual((rc, self.state("status")), (0, "ok"), out)
        self.assertEqual(old.read_text(), "4000123 777\n")

    def test_commands_need_no_temp_file(self):
        self.plug()
        rc, out = self.run_gate("check", "--boot", TMPDIR="/nonexistent")
        self.assertEqual(rc, 0, out)
        host = self.bg.Host(self.bg.Config(), self.log)
        with mock.patch("tempfile.TemporaryFile", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(host._run(["echo", "hi"]), (0, "hi"))


if __name__ == "__main__":
    unittest.main()
