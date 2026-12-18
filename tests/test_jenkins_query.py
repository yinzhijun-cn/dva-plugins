import base64
import io
import json
import os
import subprocess
import sys
import unittest
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/jenkins-query"
sys.path.insert(0, str(PLUGIN / "scripts"))
import jenkins_client as client
import query_jenkins as entry

BASE = "https://ci.example.org/jenkins"
CONFIG = {"baseUrl": BASE, "username": "reader", "apiToken": "example-token"}
BASIC = base64.b64encode(b"reader:example-token").decode()


def response(data, status=200, mime=None):
    plain = isinstance(data, bytes)
    stream = io.BytesIO(data if plain else json.dumps(data).encode())
    stream.status = status
    stream.length = 0
    stream.headers = Message()
    stream.headers["Content-Type"] = mime or ("text/plain" if plain else "application/json")
    return stream


def rpc(tool, **args):
    req = {"id": 7, "jsonrpc": "2.0", "method": "tools/call",
           "params": {"name": tool, "arguments": args}}
    return entry.handle_message(json.dumps(req))["result"]


class JenkinsFixture(unittest.TestCase):
    def setUp(self):
        https = patch("http.client.HTTPSConnection")
        self.conn = https.start().return_value
        self.addCleanup(https.stop)
        self.config = CONFIG.copy()
        loaded = patch.object(entry, "load_environment", return_value=("local", self.config))
        loaded.start()
        self.addCleanup(loaded.stop)


class JenkinsTest(JenkinsFixture):
    def tearDown(self):
        for call in self.conn.request.call_args_list:
            method, url = call.args
            self.assertEqual(method, "GET")
            self.assertTrue(url.startswith("/jenkins/"))
            self.assertNotIn("body", call.kwargs)
            self.assertNotIn(CONFIG["apiToken"], url)

    def test_default_view_filter_and_folder(self):
        self.config.update(defaultView="dev", authType="anonymous")
        self.conn.getresponse.return_value = response({"jobs": [{"name": "App"}, {"name": "server"}, {"name": "app2"}]})
        page = entry.execute("jobs", {"keyword": "app", "limit": 1})
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["nextStart"], 1)
        self.assertEqual(page["jobs"], [{"name": "App"}])
        self.assertTrue(self.conn.request.call_args.args[1].startswith("/jenkins/view/dev/api/json?"))
        self.assertNotIn("Authorization", self.conn.request.call_args.kwargs["headers"])
        self.conn.getresponse.return_value = response({"jobs": []})
        entry.execute("jobs", {"folder": "team/空 格"})
        self.assertTrue(self.conn.request.call_args.args[1].startswith("/jenkins/job/team/job/%E7%A9%BA%20%E6%A0%BC/api/json?"))

    def test_recent_build_range(self):
        self.conn.getresponse.return_value = response({"builds": [{"number": 8}, {"number": 7}]})
        page = entry.execute("builds", {"job": "project", "start": 2, "limit": 1})
        self.assertEqual(page["builds"], [{"number": 8}])
        self.assertEqual(page["nextStart"], 3)
        self.assertTrue(parse_qs(urlsplit(self.conn.request.call_args.args[1]).query)["tree"][0].endswith("{2,4}"))

    def test_pinned_alias_and_multibranch(self):
        self.conn.getresponse.side_effect = [response({"number": 15}), response(b"start\nfatal: repo error\n")]
        data = entry.execute("log", {"job": BASE + "/view/dev/job/project/job/fix%252Fabc/lastFailedBuild/console?x=y"})
        calls = self.conn.request.call_args_list
        self.assertIn("/job/project/job/fix%252Fabc/lastFailedBuild/api/json?", calls[0].args[1])
        self.assertEqual(calls[1].args[1], "/jenkins/job/project/job/fix%252Fabc/15/consoleText")
        self.assertEqual(calls[1].kwargs["headers"]["Authorization"], "Basic " + BASIC)
        self.assertEqual(data["number"], 15)
        self.assertEqual(data["matches"], 1)

    def test_build_summary_excludes_parameters(self):
        self.conn.getresponse.return_value = response({"number": 5, "building": True, "result": None,
            "actions": [None, {"lastBuiltRevision": {"SHA1": "abc"}}, {"failCount": 1, "totalCount": 9},
                        {"parameters": [{"name": "password", "value": "hidden"}]}]})
        result = entry.execute("build", {"job": "folder/demo", "build": "5"})
        self.assertTrue(result["building"])
        self.assertIsNone(result["result"])
        self.assertEqual(result["revisions"], ["abc"])
        self.assertEqual(result["tests"][0]["failCount"], 1)
        self.assertNotIn("hidden", str(result))
        self.assertNotIn("parameters", self.conn.request.call_args.args[1])

    def test_bad_input_no_network(self):
        for job in ("a/../b", "a//b", "a/..%2Fb", "a%252Fb", BASE + "/job/%2e%2e",
                    BASE + "/job/a%2fb", BASE + "/job/a/9/stop", BASE + "2/job/a",
                    "https://other.example.org/job/a", "a\n", BASE + "/job/a/3/console"):
            with self.subTest(job=job):
                self.assertTrue(rpc("get_jenkins_log", job=job, build="4")["isError"])
        for args in ({"build": "1/stop"}, {"lines": True}, {"lines": 201}, {"mode": "all"},
                     {"line": 0}, {"mode": "tail", "keyword": "error"}, {"baseUrl": BASE}):
            self.assertTrue(rpc("get_jenkins_log", job="demo", **dict({"build": "1"}, **args))["isError"])
        self.conn.request.assert_not_called()

    def test_errors_never_echo_response_or_redirect(self):
        for status in [302, 401, 403, 404, 429, 500, 200]:
            self.conn.getresponse.return_value = response(b"secret-page", status, "text/html")
            result = rpc("get_jenkins_log", job="demo", build="1")
            self.assertTrue(result["isError"])
            self.assertNotIn("secret-page", str(result))
            self.assertNotIn(CONFIG["apiToken"], str(result))
        self.assertEqual(self.conn.request.call_count, 7)

    def test_log_redaction_and_context(self):
        raw = ("start\n\x1b[31m[ERROR]\x1b[0m a.java:[3,4] cannot find symbol\n"
               "  symbol: class MissingDto\nJSchException: timeout: socket is not established\n"
               "password='sensitive value'\nAuthorization: Basic sensitive\n"
               "https://user:sensitive@host/a\nexample-token\n" + BASIC +
               "\n-----BEGIN RSA PRIVATE KEY-----\nsensitive\n-----END RSA PRIVATE KEY-----\n")
        self.conn.getresponse.return_value = response(raw.encode())
        result = entry.execute("log", {"job": "demo", "build": "2", "mode": "tail"})
        for value in ["sensitive", "example-token", BASIC, "\x1b"]:
            self.assertNotIn(value, str(result))
        errors = client.console(raw.encode(), {}, (BASIC, CONFIG["apiToken"]))
        self.assertEqual(errors["matches"], 2)
        self.assertIn("3:   symbol: class MissingDto", errors["lines"])
        self.assertEqual(len(set(errors["lines"])), len(errors["lines"]))

    def test_keyword_and_line_windows(self):
        raw = b"first\n[ERROR] bad\nA.B\nsecond\nlast\n"
        self.assertEqual(client.console(raw, {"keyword": "a.b", "lines": 1}, ())["lines"], ["3: A.B"])
        self.assertEqual(client.console(raw, {"keyword": ".*"}, ())["lines"], [])
        self.assertEqual(client.console(raw, {"mode": "tail", "lines": 1}, ())["lines"], ["5: last"])
        page = client.console(raw, {"mode": "lines", "line": 2, "lines": 2}, ())
        self.assertEqual(page["lines"], ["2: [ERROR] bad", "3: A.B"])
        self.assertEqual(page["nextLine"], 4)
        with patch.object(client, "MAX_BYTES", 10):
            self.assertTrue(client.console(raw[:11], {}, ())["scanTruncated"])
            with self.assertRaises(client.QueryError):
                client.console(raw[:11], {"mode": "tail"}, ())

    def test_url_selects_only_configured_site(self):
        config = {"defaultEnvironment": "prod", "environments": {
            "prod": {"baseUrl": "https://other.example.org"}, "dev": CONFIG, "test": CONFIG}}
        with patch.object(Path, "read_text", return_value=json.dumps(config)):
            self.assertEqual(client.load_environment(None, BASE + "/job/Test-app/7/")[0], "test")
            self.assertEqual(client.load_environment(None, BASE + "/view/dev/job/demo/")[0], "dev")
            with self.assertRaises(client.QueryError):
                client.load_environment(None, BASE + "/job/demo/7/")
            name, cfg = client.load_environment("prod", BASE + "/job/Test-app/7/")
            self.assertEqual(name, "prod")
            with self.assertRaises(client.QueryError):
                client.Jenkins(dict(cfg, authType="anonymous")).job_path(BASE + "/job/Test-app/7/")

    def test_stdio_and_cli_without_config(self):
        messages = [{"id": 1, "method": "initialize"}, {"method": "notifications/initialized"},
                    {"id": 2, "method": "tools/list"},
                    {"id": 3, "method": "tools/call", "params": {"name": "list_jenkins_jobs"}},
                    {"id": 4, "method": "ping"}]
        cmd = [sys.executable, str(PLUGIN / "scripts/query_jenkins.py")]
        with TemporaryDirectory() as tmp:
            env = dict(os.environ, PLUGIN_DATA=tmp)
            out = subprocess.run(cmd, env=env, input="".join(json.dumps(m) + "\n" for m in messages),
                                 capture_output=True, text=True, check=True)
            replies = [json.loads(s)["result"] for s in out.stdout.splitlines()]
            self.assertEqual(replies[0]["serverInfo"]["name"], "jenkins-query")
            tools = replies[1]["tools"]
            self.assertEqual(len(tools), 9)
            self.assertEqual({t["name"] for t in tools if not t["annotations"]["readOnlyHint"]},
                             {"jenkins_request", "trigger_jenkins_build", "stop_jenkins_build", "cancel_jenkins_queue"})
            self.assertEqual(replies[0]["serverInfo"]["version"], json.loads((PLUGIN / "plugin.json").read_text())["version"])
            self.assertTrue(replies[2]["isError"])
            self.assertEqual(replies[3], {})
            result = subprocess.run(cmd + ["--cli", "jobs"], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn("environments.json", result.stderr)


class JenkinsApiTest(JenkinsFixture):
    def test_trigger_and_track(self):
        created = response(b"", 201)
        created.headers["Location"] = BASE + "/queue/item/73/"
        created.headers["Set-Cookie"] = "SESSION=hidden"
        self.conn.getresponse.side_effect = [created, response({"id": 73, "executable": {"number": 18}})]
        r = entry.execute("trigger", {"job": "folder/app", "parameters": {"BRANCH": "fix/a+b", "RELEASE": False},
                                      "delay": 0})
        self.assertNotIn("hidden", str(r))
        self.assertEqual(r["queueId"], 73)
        self.assertEqual(self.conn.request.call_count, 1)
        call = self.conn.request.call_args
        self.assertEqual(call.args, ("POST", "/jenkins/job/folder/job/app/buildWithParameters?delay=0sec"))
        self.assertEqual(parse_qs(call.kwargs["body"].decode()), {"BRANCH": ["fix/a+b"], "RELEASE": ["false"]})
        self.assertEqual(call.kwargs["headers"]["Authorization"], "Basic " + BASIC)
        item = entry.execute("queue", {"queueId": r["queueId"]})
        self.assertEqual(item["executable"]["number"], 18)
        self.assertTrue(self.conn.request.call_args.args[1].startswith("/jenkins/queue/item/73/api/json?"))

    def test_crumb_cookie_and_no_redirect(self):
        self.config["authType"] = "anonymous"
        crumb = response({"crumbRequestField": "Jenkins-Crumb", "crumb": "abc"})
        crumb.headers["Set-Cookie"] = "JSESSIONID.test=example; Path=/jenkins; HttpOnly"
        redirect = response(b"", 302)
        redirect.headers["Location"] = "https://elsewhere.example.com/"
        self.conn.getresponse.side_effect = [crumb, redirect]
        data = entry.execute("stop", {"job": BASE + "/job/app/3/console"})
        self.assertEqual(data["status"], 302)
        first, second = self.conn.request.call_args_list
        self.assertEqual(first.args, ("GET", "/jenkins/crumbIssuer/api/json"))
        self.assertEqual(second.args, ("POST", "/jenkins/job/app/3/stop"))
        self.assertEqual(second.kwargs["headers"], {"Jenkins-Crumb": "abc", "Cookie": "JSESSIONID.test=example"})

    def test_cancel_queue_and_trigger(self):
        self.conn.getresponse.side_effect = [response(b"", 204), response(b"", 201)]
        self.assertEqual(entry.execute("cancel", {"queueId": 42})["status"], 204)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/jenkins/queue/cancelItem?id=42"))
        entry.execute("trigger", {"job": "app"})
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/jenkins/job/app/build"))

    def test_validate_before_network(self):
        for args in ({"path": "https://elsewhere.example.com/"}, {"path": "//other"},
                     {"path": "/%252e%252e/api/json"}, {"path": "/foo%2f..%2fapi"},
                     {"path": "/api/json?x=y"}, {"path": "/x%0d%0a"}, {"path": "/bad%5cname"},
                     {"headers": {"Host": "other"}}, {"headers": {"Authorization": "hidden"}},
                     {"headers": {"X-Test": "a\r\nb"}}, {"headers": {"Transfer-Encoding": "chunked"}},
                     {"method": "CONNECT"}, {"bodyBase64": "$"}, {"form": {}, "jsonBody": {}},
                     {"files": {"b": {"filename": "bad\rname", "base64": "YQ=="}}},
                     {"files": {"b": {"filename": "name"}}}, {"body": "x", "form": {}},
                     {"query": {"a": {"nested": "value"}}}, {"maxBytes": 0}, {"output": "/tmp/file"}):
            with self.subTest(args=args):
                self.assertTrue(rpc("jenkins_request", **dict({"method": "POST", "path": "/test"}, **args))["isError"])
        for name, args in [("cancel_jenkins_queue", {}), ("cancel_jenkins_queue", {"queueId": 0}),
                           ("trigger_jenkins_build", {"job": BASE + "/job/app/1/"}),
                           ("stop_jenkins_build", {"job": "app", "build": "lastBuild"}),
                           ("stop_jenkins_build", {"job": "app"}),
                           ("stop_jenkins_build", {"job": BASE + "/job/app/1/", "build": "2"})]:
            self.assertTrue(rpc(name, **args)["isError"])
        self.conn.request.assert_not_called()

    def test_query_and_headers(self):
        reply = response(b"abcdef", 206, "application/octet-stream")
        reply.headers["Content-Range"] = "bytes 0-5/9"
        self.conn.getresponse.return_value = reply
        r = entry.execute("request", {"method": "GET", "path": "/job/空 格/job/fix%252Fdemo/1/artifact/a",
                                      "headers": {"Range": "bytes=0-5"}, "query": {"a": ["1", "2"]}, "maxBytes": 3})
        self.assertEqual(self.conn.request.call_args.args, ("GET", "/jenkins/job/%E7%A9%BA%20%E6%A0%BC/job/fix%252Fdemo/1/artifact/a?a=1&a=2"))
        self.assertEqual(r["bodyBase64"], "YWJj")
        self.assertTrue(r["truncated"])
        self.assertEqual(r["headers"]["content-range"], "bytes 0-5/9")

    def test_payloads_and_methods(self):
        xml = "<project>\n  测试\n</project>\n"
        for method, args, body in [
            ("POST", {"headers": {"Content-Type": "application/xml"}, "body": xml}, xml.encode()),
            ("PATCH", {"jsonBody": {"x": 1}}, b'{"x": 1}'),
            ("PUT", {"bodyBase64": "AAE="}, b"\x00\x01"),
            ("DELETE", {}, None), ("HEAD", {}, None), ("OPTIONS", {}, None)]:
            self.conn.getresponse.return_value = response({"ok": True})
            result = entry.execute("request", dict(method=method, path="/some-plugin/action", **args))
            self.assertEqual(result["body"], {"ok": True})
            self.assertEqual(self.conn.request.call_args.args[0], method)
            self.assertEqual(self.conn.request.call_args.kwargs.get("body"), body)

    def test_file_parameters(self):
        self.conn.getresponse.return_value = response(b"", 201)
        entry.execute("request", {"method": "POST", "path": "/job/x/buildWithParameters",
                                  "files": {"payload": {"filename": "demo.dat", "base64": "AAE="}},
                                  "form": {"branch": "main"}})
        args = self.conn.request.call_args.kwargs
        boundary = args["headers"]["content-type"].split("boundary=")[1].encode()
        self.assertIn(b'name="branch"\r\n\r\nmain\r\n', args["body"])
        self.assertIn(b'name="payload"; filename="demo.dat"', args["body"])
        self.assertTrue(args["body"].endswith(b"\x00\x01\r\n--" + boundary + b"--\r\n"))

    def test_timeout_no_retry(self):
        self.conn.getresponse.side_effect = TimeoutError("hidden")
        err = rpc("trigger_jenkins_build", job="app")
        self.assertTrue(err["isError"])
        self.assertIn("结果未知", err["content"][0]["text"])
        self.assertNotIn("hidden", str(err))
        self.assertEqual(self.conn.request.call_count, 1)

    def test_incomplete_response(self):
        reply = response(b"partial")
        reply.length = 12
        self.conn.getresponse.return_value = reply
        with self.assertRaisesRegex(client.QueryError, "传输中断"):
            entry.execute("request", {"method": "GET", "path": "/job/app/1/artifact/a"})

    def test_stream_download(self):
        reply = response(b"binary\x00")
        self.conn.getresponse.side_effect = [reply, response(b"login", 302)]
        stream = io.BytesIO()
        args = {"method": "GET", "path": "/job/app/1/artifact/a"}
        entry.execute("request", args, stream)
        self.assertEqual(stream.getvalue(), b"binary\x00")
        with self.assertRaises(client.QueryError):
            entry.execute("request", args, stream)
        self.assertEqual(stream.getvalue(), b"binary\x00")


if __name__ == "__main__":
    unittest.main()
