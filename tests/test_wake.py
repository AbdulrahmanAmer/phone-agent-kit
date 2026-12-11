"""Off-phone tests for the wake word's Android side (wake/android.py) and its microphone sharing.

adb is replaced by a function that answers like Android 15 does, so these check the logic, not the phone.
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "wake"))
import android
import listen

DUET = "com.anthropic.aibo"

APPOPS = """Current AppOps Service state:
  Uid 10234:
    Package com.termux:
      RECORD_AUDIO (allow):
        null=[
          Access: [fg-s] 2026-12-11 23:40:01.123 (-1s)
          Running start at: +5m3s ago
        ]
  Uid 10301:
    Package com.whatsapp:
      RECORD_AUDIO (allow):
        null=[
          Access: [top-s] 2026-12-11 22:00:00.000 (-1h40m) duration=+12s
        ]
{duet}"""
DUET_RECORDING = f"""  Uid 10412:
    Package {DUET}:
      RECORD_AUDIO (allow):
        null=[
          Running start at: +3s ago
        ]"""


def window(pkg: str, focus: str | None = None) -> str:
    focus = focus or f"{pkg}/{pkg}.MainActivity"
    return f"  mCurrentFocus=Window{{a1b2 u0 {focus}}}\n  mFocusedApp=ActivityRecord{{c3d4 u0 {pkg}/.Main t9}}\n"


class FakePhone:
    """Stands in for android.adb: answers the commands, notes them, and changes the front app on a launch."""

    def __init__(self, assistant: str = DUET, recording: bool = False, call: bool = False,
                 assist_opens: bool = True) -> None:
        self.assistant, self.recording, self.call, self.assist_opens = assistant, recording, call, assist_opens
        self.front, self.calls = "com.android.launcher3", []

    def __call__(self, cmd: str, timeout: float = 15) -> str:
        self.calls.append(cmd)
        appops = APPOPS.format(duet=DUET_RECORDING if self.recording else "")
        if cmd.startswith("dumpsys appops"):
            return f"{appops}\n@@\n  mCallState={int(self.call)}\n  mCallState=0\n" if "@@" in cmd else appops
        if cmd.startswith("settings get secure assistant"):
            return f"{self.assistant}/{self.assistant}.VoiceService\n"
        if cmd == "input keyevent KEYCODE_ASSIST" and self.assist_opens:
            self.front = DUET
        if cmd.startswith("cmd package resolve-activity"):
            return f"priority=0 preferredOrder=0\n{DUET}/{DUET}.MainActivity\n"
        if cmd.startswith("am start -n "):
            self.front = cmd.split()[3].partition("/")[0]
        if cmd.startswith("dumpsys window"):
            return window(self.front)
        return ""


class Parsing(unittest.TestCase):
    def test_recording_apps_are_the_running_ones(self):
        self.assertEqual(android.recording_apps(APPOPS.format(duet=DUET_RECORDING)), {"com.termux", DUET})
        self.assertEqual(android.recording_apps(APPOPS.format(duet="")), {"com.termux"})

    def test_a_call_on_either_sim(self):
        self.assertTrue(android.in_call("  mCallState=0\n  mCallState=2\n"))
        self.assertFalse(android.in_call("  mCallState=0\n  mCallState=0\n"))

    def test_front_app_from_the_focused_window_or_activity(self):
        self.assertEqual(android.focused(window(DUET)), DUET)
        self.assertEqual(android.focused(window(DUET, focus=DUET)), DUET)  # a voice window has no activity
        self.assertEqual(android.focused(window(DUET, focus="NotificationShade")), DUET)
        self.assertIsNone(android.focused(""))


class Microphone(unittest.TestCase):
    def busy(self, **phone) -> str | None:
        with mock.patch.object(android, "adb", FakePhone(**phone)):
            return android.mic_busy()

    def test_the_listener_itself_doesnt_count(self):
        self.assertIsNone(self.busy())

    def test_duet_or_a_call_needs_it(self):
        self.assertEqual(self.busy(recording=True), f"{DUET} is using the microphone")
        self.assertEqual(self.busy(call=True), "a phone call is on")

    def test_ignored_apps_may_record(self):
        with mock.patch.object(android, "adb", FakePhone(recording=True)):
            self.assertIsNone(android.mic_busy(frozenset({DUET})))


class Opening(unittest.TestCase):
    def open(self, mode="auto", **phone) -> tuple[str, FakePhone]:
        fake = FakePhone(**phone)
        with mock.patch.object(android, "adb", fake), mock.patch.object(android.time, "sleep"):
            return android.open_app(DUET, mode), fake

    def test_the_default_assistant_gets_its_voice_key(self):
        said, fake = self.open()
        self.assertEqual(said, f"{DUET} is in front (assist)")
        self.assertIn("input keyevent KEYCODE_ASSIST", fake.calls)
        self.assertFalse(any(c.startswith("am start") for c in fake.calls))

    def test_another_assistant_means_its_start_screen(self):
        said, fake = self.open(assistant="com.google.android.googlequicksearchbox")
        self.assertEqual(said, f"{DUET} is in front (app)")
        self.assertNotIn("input keyevent KEYCODE_ASSIST", fake.calls)
        self.assertIn(f"am start -n {DUET}/{DUET}.MainActivity -f 0x10200000", fake.calls)

    def test_when_the_key_shows_nothing_it_opens_the_app(self):
        said, _ = self.open(assist_opens=False)
        self.assertEqual(said, f"{DUET} is in front (app after assist)")

    def test_a_call_already_on_is_left_alone(self):
        said, fake = self.open(recording=True)
        self.assertIn("already listening", said)
        self.assertFalse(any("keyevent" in c or c.startswith("am start") for c in fake.calls))

    def test_it_says_when_nothing_came_up(self):
        with self.assertRaisesRegex(RuntimeError, "tried assist .* com.android.launcher3 is in front"):
            self.open(mode="assist", assist_opens=False)

    def test_no_phone_on_adb(self):
        with mock.patch.object(android.subprocess, "run",
                               return_value=mock.Mock(returncode=0, stdout="List of devices attached\n\n")):
            android._serial = None
            with self.assertRaisesRegex(android.NoAdb, "wireless debugging"):
                android.adb("true")

    def test_the_first_connected_phone_is_used(self):
        devices = "List of devices attached\nemulator-5554\toffline\n127.0.0.1:41234\tdevice\nadb-x._adb-tls\tdevice\n"
        run = mock.Mock(side_effect=[mock.Mock(returncode=0, stdout=devices), mock.Mock(returncode=0, stdout="ok")])
        with mock.patch.object(android.subprocess, "run", run):
            android._serial = None
            self.assertEqual(android.adb("echo ok"), "ok")
        self.assertEqual(run.call_args.args[0][:3], ["adb", "-s", "127.0.0.1:41234"])
        android._serial = None


class Sharing(unittest.TestCase):
    def test_guard_pauses_and_frees(self):
        reason, seen = ["Duet is using the microphone"], []
        guard = android.MicGuard(every=0.01, busy=lambda: reason[0], log=seen.append)
        time.sleep(0.05)
        self.assertEqual(guard.reason, reason[0])
        freed = threading.Thread(target=guard.wait_free)
        freed.start()
        reason[0] = None
        freed.join(1)
        self.assertFalse(freed.is_alive())

    def test_without_adb_it_never_pauses_and_says_so_once(self):
        def no_adb():
            raise android.NoAdb("no phone on adb")
        seen = []
        guard = android.MicGuard(every=0.01, busy=no_adb, log=seen.append)
        time.sleep(0.05)
        self.assertIsNone(guard.reason)
        self.assertEqual(len(seen), 1)
        self.assertIn("a Claude Duet call can lose the microphone", seen[0])

    def test_listener_lets_go_of_the_recorder_and_comes_back(self):
        class Guard:
            reason = None

            def wait_free(self):
                self.reason = None

        guard, starts = Guard(), []
        real_popen = listen.subprocess.Popen

        def popen(cmd, **kw):
            starts.append(cmd)
            return real_popen(cmd, **kw)

        with mock.patch.object(listen.subprocess, "Popen", popen), mock.patch.object(listen, "_pactl_suspend") as pa, \
                mock.patch("sys.stderr"):
            chunks = listen.mic_chunks("cat /dev/zero", guard)
            next(chunks)
            guard.reason = "a phone call is on"
            next(chunks)  # the recorder is stopped, it waits, then records again
            chunks.close()
        self.assertEqual(len(starts), 2)
        self.assertEqual([c.args for c in pa.call_args_list], [(True,), (False,)])


if __name__ == "__main__":
    unittest.main()
