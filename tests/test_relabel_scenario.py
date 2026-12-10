"""Replay the relabel/opening workflow scenario and exercise the HTTP count route."""
from http.client import HTTPConnection
from pathlib import Path
import json
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from service.application import Application
from service.domain.workflow import ACTIONS, READ_ACTIONS, REPLAY_ACTIONS, configure
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY


class RelabelScenarioTests(unittest.TestCase):
    def test_relabel_demo_scenario_passes_in_process(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "relabel.sqlite3", configure, ACTIONS,
                          REPLAY_ACTIONS, read_actions=READ_ACTIONS)
        result = play(app, load_steps(FIXTURE_DIRECTORY / "relabel-demo.json"))
        self.assertEqual(result["passed"], 18)

    def test_relabel_demo_scenario_passes_through_cli(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db = Path(directory.name) / "cli-relabel.sqlite3"
        completed = subprocess.run(
            [sys.executable, "-m", "service", "--db", str(db), "demo",
             "--scenario", str(FIXTURE_DIRECTORY / "relabel-demo.json")],
            cwd=Path(__file__).resolve().parents[1], check=False, capture_output=True,
            text=True, timeout=120)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["passed"], 18)

    def test_http_inventory_count_route_and_validation(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "http-count.sqlite3", configure, ACTIONS,
                          REPLAY_ACTIONS, read_actions=READ_ACTIONS)
        play(app, load_steps(FIXTURE_DIRECTORY / "relabel-demo.json"))
        server = ApiServer(("127.0.0.1", 0), app)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        port = server.server_address[1]

        def get(path):
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            self.addCleanup(conn.close)
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, json.loads(response.read())

        status, body = get("/v1/inventory-count?limit=100")
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["unknown_box_count"], 1)
        self.assertEqual(body["result"]["trip_count"], 3)

        status, body = get("/v1/inventory-count?limit=0")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "invalid_inventory_query")

        status, body = get("/v1/inventory-count?bogus=1")
        self.assertEqual(status, 400)

        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", "/v1/actions/inventory-count", b"{}",
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.read())["result"]["catalog_box_count"], 3)


if __name__ == "__main__":
    unittest.main()
