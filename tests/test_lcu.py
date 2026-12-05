import base64
import json
import unittest
from unittest.mock import Mock, patch

from lcu import (
    CHAMP_SELECT, GAMEFLOW, READY_CHECK, Credentials, LcuClient,
    LcuConnectionError, LcuHttpError, parse_command_line, parse_lockfile,
)


class CredentialTests(unittest.TestCase):
    def test_separates_riot_and_league_credentials(self):
        cmd = ('"LeagueClientUx.exe" "--riotclient-app-port=12345" '
               '"--riotclient-auth-token=riot-token" "--app-port=54321" '
               '"--remoting-auth-token=league-token"')
        self.assertEqual(parse_command_line(cmd), Credentials(54321, "league-token"))

    def test_unquoted_and_quoted_values(self):
        for cmd in (
            'LeagueClientUx.exe --app-port=54321 --remoting-auth-token=abc',
            'LeagueClientUx.exe --app-port="54321" --remoting-auth-token="abc"',
        ):
            self.assertEqual(parse_command_line(cmd), Credentials(54321, "abc"))

    def test_does_not_accept_riot_launcher_pair(self):
        self.assertIsNone(parse_command_line(
            "--riotclient-app-port=54321 --riotclient-auth-token=abc"
        ))
        self.assertIsNone(parse_command_line("--app-port=70000 --remoting-auth-token=abc"))
        self.assertIsNone(parse_command_line("--app-port=54321"))

    def test_lockfile_validation(self):
        self.assertEqual(parse_lockfile("LeagueClient:1234:54321:abc:https"),
                         Credentials(54321, "abc"))
        self.assertIsNone(parse_lockfile("RiotClientServices:1234:54321:abc:https"))
        self.assertIsNone(parse_lockfile("LeagueClient:1234:54321:abc:http"))
        self.assertIsNone(parse_lockfile("LeagueClient:1234:0:abc:https"))
        self.assertIsNone(parse_lockfile("invalid"))


class TransportTests(unittest.TestCase):
    @patch.dict("os.environ", {"LCU_CA_FILE": ""})
    @patch("lcu.http.client.HTTPSConnection")
    def test_lcu_requests_use_local_basic_auth_and_json(self, https):
        connection = https.return_value
        reply = Mock(status=200)
        reply.read.return_value = b'"ReadyCheck"'
        connection.getresponse.return_value = reply
        api = LcuClient(Credentials(54321, "local-token"))
        self.assertEqual(api.get(GAMEFLOW), "ReadyCheck")
        self.assertEqual(https.call_args.args, ("127.0.0.1", 54321))
        args, kwargs = connection.request.call_args
        self.assertEqual(args, ("GET", GAMEFLOW))
        self.assertEqual(kwargs["headers"]["Authorization"],
                         "Basic " + base64.b64encode(b"riot:local-token").decode())
        reply.status = 204
        reply.read.return_value = b""
        path = CHAMP_SELECT + "/actions/1"
        self.assertIsNone(api.request("PATCH", path, {"championId": 79, "completed": True}))
        args, kwargs = connection.request.call_args
        self.assertEqual(args, ("PATCH", path))
        self.assertEqual(json.loads(kwargs["body"]), {"championId": 79, "completed": True})
        connection.close.assert_called()

    @patch.dict("os.environ", {"LCU_CA_FILE": ""})
    @patch("lcu.http.client.HTTPSConnection")
    def test_http_errors_and_disconnect_are_not_successes(self, https):
        connection = https.return_value
        reply = Mock(status=409)
        reply.read.return_value = b'{"message":"conflict"}'
        connection.getresponse.return_value = reply
        api = LcuClient(Credentials(54321, "local-token"))
        with self.assertRaises(LcuHttpError) as error:
            api.request("POST", READY_CHECK + "/accept")
        self.assertEqual(error.exception.status, 409)
        connection.request.side_effect = ConnectionRefusedError()
        with self.assertRaises(LcuConnectionError):
            api.get(GAMEFLOW)


if __name__ == "__main__":
    unittest.main()
