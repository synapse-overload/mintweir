"""How the commands reach the app, over a real local connection."""

from multiprocessing.connection import Client
from pathlib import Path
import tempfile
from typing import override
import unittest
from unittest.mock import Mock

from mintweir.proxy import control
from mintweir.proxy.supervisor import State, Supervisor

STATE = State(4100, True, 1_800_000_000.0, 2, None)
TOKEN = b"t" * 32


class ControlTests(unittest.TestCase):
    @override
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.address = control.address_for(directory)
        self.supervisor = Mock(spec=Supervisor)
        self.supervisor.state.return_value = STATE

    def serve(self):
        server = control.Control(self.address)
        self.addCleanup(server.close)
        server.serve(self.supervisor, TOKEN)
        return server

    def test_the_state_is_reported(self):
        self.serve()

        self.assertEqual(control.ask(self.address, TOKEN, "status"), STATE)

    def test_commands_reach_the_supervisor(self):
        self.serve()

        self.assertEqual(control.ask(self.address, TOKEN, "restart"), STATE)
        self.supervisor.restart.assert_called_once_with()
        self.assertEqual(control.ask(self.address, TOKEN, "stop"), STATE)
        self.supervisor.stop.assert_called_once_with()

    def test_commands_need_the_token(self):
        self.serve()

        with self.assertRaisesRegex(OSError, "refused"):
            control.ask(self.address, b"x" * 32, "stop")

        self.supervisor.stop.assert_not_called()
        self.assertEqual(control.ask(self.address, TOKEN, "status"), STATE)

    def test_a_silent_client_does_not_block_the_others(self):
        self.serve()

        with Client(self.address):
            self.assertEqual(control.ask(self.address, TOKEN, "status"), STATE)

    def test_nobody_answers_without_the_app(self):
        self.assertIsNone(control.ask(self.address, TOKEN, "status"))

        self.serve().close()

        self.assertIsNone(control.ask(self.address, TOKEN, "status"))

    def test_only_one_app_can_have_the_address(self):
        self.serve()

        with self.assertRaises(OSError):
            control.Control(self.address)

    def test_each_state_directory_has_its_own_address(self):
        other = control.address_for(Path("elsewhere").absolute())
        self.assertNotEqual(other, self.address)
