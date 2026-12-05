import asyncio
import threading
import unittest

from bdh_sdk import events


class MatchTests(unittest.TestCase):
    def test_wildcards(self):
        cases = [
            ("ha/state/binary_sensor.front_door", "ha/state/binary_sensor.front_door", True),
            ("ha/state/+", "ha/state/binary_sensor.front_door", True),
            ("ha/#", "ha/state/binary_sensor.front_door", True),
            ("#", "cameras/doorbell/front", True),
            ("ha/state/+", "ha/state", False),
            ("ha/state/+", "ha/state/a/b", False),
            ("ha/state/light.x", "ha/state/binary_sensor.front_door", False),
            ("sunpeaks/#", "ha/state/light.x", False),
        ]
        for pattern, topic, expected in cases:
            with self.subTest(pattern=pattern, topic=topic):
                self.assertEqual(events.matches(pattern, topic), expected)

    def test_rejects_bad_topics(self):
        for pattern in ("", "ha//x", "ha/#/x", "ha/st+", "ha/#x"):
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                events.subscribe(pattern, print)
        for topic in ("ha/+", "ha/#", "", "/ha"):
            with self.subTest(topic=topic), self.assertRaises(ValueError):
                events.publish(topic)


class BusTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(events.reset)

    def test_sync_and_async_handlers_get_matching_events(self):
        got = []

        async def slow(event):
            await asyncio.sleep(0.05)
            got.append(("async", event.topic, event.data))

        events.subscribe("ha/state/+", lambda e: got.append(("sync", e.topic, e.data)))
        events.subscribe("ha/#", slow)
        events.publish("ha/state/binary_sensor.front_door", {"new": "on"})
        events.publish("cameras/doorbell/front")
        self.assertTrue(events.flush())
        self.assertEqual(sorted(got), [
            ("async", "ha/state/binary_sensor.front_door", {"new": "on"}),
            ("sync", "ha/state/binary_sensor.front_door", {"new": "on"}),
        ])

    def test_failing_handler_does_not_stop_the_others(self):
        got = []

        def boom(event):
            raise RuntimeError("boom")

        events.subscribe("x/#", boom)
        events.subscribe("x/#", lambda e: got.append(e.source))
        with self.assertLogs("bdh_sdk.events", "ERROR"):
            events.publish("x/y")
            events.flush()
        self.assertEqual(got, ["x"])

    def test_cancel_and_listeners(self):
        seen = []
        remove = events.add_listener(seen.append)
        sub = events.subscribe("ha/state/light.x", print)
        events.subscribe("ha/state/+", print)
        sub.cancel()
        remove()
        events.subscribe("other/x", print)
        self.assertEqual(seen, [[], ["ha/state/light.x"],
                                ["ha/state/+", "ha/state/light.x"], ["ha/state/+"]])
        self.assertEqual(events.patterns(), ["ha/state/+", "other/x"])

    def test_publish_from_any_thread_and_async_code(self):
        got = []
        events.subscribe("t/+", lambda e: got.append(e.topic))
        thread = threading.Thread(target=events.publish, args=("t/thread",))
        thread.start()
        thread.join()
        asyncio.run(events.apublish("t/async"))
        events.flush()
        self.assertEqual(sorted(got), ["t/async", "t/thread"])


# Runs in a child process: on a broken SDK the dispatcher loop spins for good,
# which would wedge every later test in this process.
_DONE_TASK_SCRIPT = r"""
import asyncio, sys, threading, time
from bdh_sdk import events

async def quick(event):  # finishes in its first step, no suspension
    pass

events.subscribe("t/quick", quick)
loop = events._ensure_loop()
for attempt in range(3):
    gate = threading.Event()
    loop.call_soon_threadsafe(gate.wait)  # hold the loop so the order below is fixed
    events.publish("t/quick")
    # What flush() does. Ready queue: [_dispatch, drain start]. _dispatch queues
    # the handler task after drain start; the task finishes before _drain's first
    # step runs and its _tasks.discard callback is queued behind that step.
    future = asyncio.run_coroutine_threadsafe(events._drain(), loop)
    gate.set()
    start = time.monotonic()
    try:
        future.result(3)
    except Exception as exc:
        print("drain did not finish", attempt, type(exc).__name__, len(events._tasks))
        sys.exit(1)
    pong = threading.Event()
    loop.call_soon_threadsafe(pong.set)
    if not pong.wait(2):
        print("loop stuck", attempt)
        sys.exit(1)
    if not events.flush(2):
        print("flush timed out", attempt)
        sys.exit(1)
    print("ok", attempt, round(time.monotonic() - start, 3))
"""


class DrainTests(unittest.TestCase):
    def test_flush_returns_when_a_done_tasks_discard_is_still_queued(self):
        import os
        import subprocess
        import sys
        from pathlib import Path
        import bdh_sdk
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            [str(Path(bdh_sdk.__file__).parent.parent), os.environ.get("PYTHONPATH", "")]))
        try:
            proc = subprocess.run([sys.executable, "-c", _DONE_TASK_SCRIPT], env=env,
                                  capture_output=True, text=True, timeout=30)
        except subprocess.TimeoutExpired:
            self.fail("events loop hung")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.count("ok "), 3, proc.stdout)

    def test_flush_waits_for_handler_chains(self):
        # The drain still waits for tasks started by events that handlers publish.
        self.addCleanup(events.reset)
        got = []

        async def first(event):
            await asyncio.sleep(0.02)
            events.publish("chain/second")

        async def second(event):
            await asyncio.sleep(0.02)
            got.append(event.topic)

        events.subscribe("chain/first", first)
        events.subscribe("chain/second", second)
        events.publish("chain/first")
        self.assertTrue(events.flush())
        self.assertEqual(got, ["chain/second"])


def _spin_risks(source, filename="<src>"):
    """``while`` loops in async code that await gather()/wait() but never sleep().

    gather() over futures that are already done returns without yielding to
    the loop, so such a loop can spin forever waiting for done-callbacks that
    are queued behind it. Each pass must ``await asyncio.sleep(0)`` (or the
    loop must not depend on callbacks).
    """
    import ast

    def awaited(node, names):
        for sub in ast.walk(node):
            if isinstance(sub, ast.Await) and isinstance(sub.value, ast.Call):
                func = sub.value.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name in names:
                    return True
        return False

    found = []
    for fn in ast.walk(ast.parse(source, filename)):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        for loop in ast.walk(fn):
            if (isinstance(loop, ast.While) and awaited(loop, {"gather", "wait"})
                    and not awaited(loop, {"sleep"})):
                found.append(f"{filename}:{loop.lineno} in {fn.name}()")
    return found


class SpinGuardTests(unittest.TestCase):
    def test_guard_flags_the_old_drain(self):
        old = (
            "async def _drain():\n"
            "    while _tasks:\n"
            "        await asyncio.gather(*list(_tasks), return_exceptions=True)\n"
        )
        self.assertEqual(_spin_risks(old), ["<src>:2 in _drain()"])

    def test_no_async_wait_loop_without_a_yield(self):
        from pathlib import Path
        import bdh_sdk
        root = Path(bdh_sdk.__file__).parent
        found = []
        for path in sorted(root.rglob("*.py")):
            found += _spin_risks(path.read_text(encoding="utf-8"), str(path.relative_to(root)))
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
