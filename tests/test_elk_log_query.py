import io
import sys
import unittest
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/elk-log-query/scripts"))
import query_elk_logs as elk


class ElkServerTest(unittest.TestCase):
    def test_failed_requests_do_not_stop_the_server(self):
        config = dict(name="prod", base_url="http://localhost", index_pattern="test-*",
                      timeout_seconds=60, access_mode="kibana_proxy")
        responses = [
            TimeoutError(),
            URLError(TimeoutError()),
            ConnectionResetError(),
            IncompleteRead(b"partial"),
            HTTPError("http://localhost", 401, "Unauthorized", {}, io.BytesIO(b"")),
            io.BytesIO(b"<html>not JSON</html>"),
            io.BytesIO(b'{"hits":{"total":0,"hits":[]}}'),
        ]
        params = {"name": elk.TOOL_NAME, "arguments": {"environment": "prod", "keyword": "test"}}
        requests = [{"id": i, "method": "tools/call", "params": params}
                    for i in range(len(responses))]
        replies = []
        with patch.object(elk, "resolve_environment_config", return_value=config), \
             patch.object(elk, "urlopen", side_effect=responses) as send, \
             patch.object(elk, "read_mcp_message", side_effect=requests + [None]), \
             patch.object(elk, "write_mcp_message", side_effect=replies.append):
            self.assertEqual(elk.run_mcp_server(), 0)

        self.assertEqual([r["id"] for r in replies], list(range(len(requests))))
        self.assertTrue(all(c.kwargs["timeout"] == 60 for c in send.call_args_list))
        for i, reason in enumerate(["60 秒", "60 秒", "ConnectionResetError",
                                    "IncompleteRead", "HTTP 401", "JSON"]):
            self.assertTrue(replies[i]["result"]["isError"])
            self.assertIn(reason, replies[i]["result"]["content"][0]["text"])
        self.assertIn("命中日志总数：0", replies[-1]["result"]["content"][0]["text"])
