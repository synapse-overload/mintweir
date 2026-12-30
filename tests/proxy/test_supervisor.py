"""The supervisor, with real processes that stand in for the server."""

import subprocess
import threading
import time
from typing import override
import unittest

from mintweir.proxy import process as proxy_process
from mintweir.proxy.supervisor import Supervisor

LASTING = "import sys; sys.stdin.read()"
CRASHING = "raise SystemExit(3)"


class SupervisorTests(unittest.TestCase):
    @override
    def setUp(self):
        self.spawned = []
        self.program = LASTING

    def spawn(self):
        """Start a stand-in, which ends the way the real server is asked to."""
        process = subprocess.Popen(
            proxy_process.python_command(self.program), stdin=subprocess.PIPE
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        assert process.stdin is not None
        self.addCleanup(process.stdin.close)
        self.spawned.append(process)
        return process

    def supervise(self, spawn=None, *, delay=0.05):
        supervisor = Supervisor(4000, spawn or self.spawn, delay=delay)
        thread = threading.Thread(target=supervisor.run)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(supervisor.stop)
        return supervisor, thread

    def wait_for(self, condition):
        deadline = time.monotonic() + 15
        while not condition():
            self.assertLess(time.monotonic(), deadline, "waited too long")
            time.sleep(0.01)

    def test_a_crashed_server_is_started_again(self):
        self.program = CRASHING
        supervisor, _ = self.supervise()

        self.wait_for(lambda: supervisor.state().restarts >= 3)

        self.wait_for(lambda: "status 3" in (supervisor.state().problem or ""))

    def test_a_running_server_is_reported(self):
        before = time.time()
        supervisor, _ = self.supervise()

        self.wait_for(lambda: supervisor.state().running)

        state = supervisor.state()
        self.assertEqual((state.port, state.restarts), (4000, 0))
        self.assertIsNone(state.problem)
        self.assertGreaterEqual(state.since, before)

    def test_stop_ends_the_server_and_run(self):
        supervisor, thread = self.supervise()
        self.wait_for(lambda: supervisor.state().running)

        supervisor.stop()
        thread.join(6)

        self.assertFalse(thread.is_alive())
        self.assertIsNotNone(self.spawned[0].poll())
        self.assertFalse(supervisor.state().running)
        time.sleep(0.2)
        self.assertEqual(len(self.spawned), 1)

    def test_stop_does_not_wait_for_the_delay(self):
        self.program = CRASHING
        supervisor, thread = self.supervise(delay=60)
        self.wait_for(lambda: supervisor.state().problem)

        supervisor.stop()
        thread.join(1)

        self.assertFalse(thread.is_alive())

    def test_restart_uses_a_new_process_and_does_not_count(self):
        supervisor, _ = self.supervise(delay=60)
        self.wait_for(lambda: supervisor.state().running)

        supervisor.restart()
        self.wait_for(lambda: len(self.spawned) == 2 and supervisor.state().running)

        self.assertIsNotNone(self.spawned[0].poll())
        self.assertEqual(supervisor.state().restarts, 0)

    def test_restart_does_not_wait_for_the_delay(self):
        self.program = CRASHING
        supervisor, _ = self.supervise(delay=60)
        self.wait_for(lambda: supervisor.state().problem)

        self.program = LASTING
        supervisor.restart()

        self.wait_for(lambda: supervisor.state().running)

    def test_a_failed_spawn_is_retried_and_reported(self):
        failures = [ValueError("Invalid settings"), OSError("Invalid settings")]
        repaired = threading.Event()

        def spawn():
            if failures:
                raise failures.pop()
            if not repaired.is_set():
                raise ValueError("Invalid settings")
            return self.spawn()

        supervisor, _ = self.supervise(spawn)
        self.wait_for(lambda: not failures and supervisor.state().problem)
        self.assertEqual(supervisor.state().problem, "Invalid settings")
        self.assertFalse(supervisor.state().running)

        repaired.set()
        self.wait_for(lambda: supervisor.state().running)
        self.assertIsNone(supervisor.state().problem)

    def test_a_stop_before_the_start_is_not_lost(self):
        supervisor = Supervisor(4000, self.spawn)

        supervisor.stop()
        supervisor.run()

        self.assertEqual(self.spawned, [])
