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

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/confluence-query"
sys.path.insert(0, str(PLUGIN / "scripts"))
import confluence_client as client
import query_confluence as entry
from page_markdown import to_markdown

BASE = "https://wiki.example.com/confluence"
SITE = {"baseUrl": BASE, "username": "demo", "password": "sample"}
PAGE = {"id": "1234", "type": "page", "title": "研发计划", "space": {"key": "DEV"},
        "version": {"number": 3, "when": "2020-01-01"}, "ancestors": [],
        "_links": {"webui": "/pages/viewpage.action?pageId=1234"},
        "body": {"view": {"value": "<h2>说明</h2><p>正文</p>"}, "storage": {"value": "<ac:macro/>"}}}


def response(payload, status=200, mime="application/json"):
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    result = io.BytesIO(raw)
    result.status = status
    result.headers = Message()
    result.headers["Content-Type"] = mime + ";charset=utf-8"
    return result


class ConfluenceTest(unittest.TestCase):
    def setUp(self):
        self.api = client.Confluence(SITE)
        conn = patch("http.client.HTTPSConnection")
        self.conn = conn.start().return_value
        self.addCleanup(conn.stop)

    def test_auth(self):
        self.assertEqual(self.api.headers["Authorization"], "Basic ZGVtbzpzYW1wbGU=")
        with patch.dict(os.environ, {"SESSION_TEST": "JSESSIONID=abc"}):
            self.assertEqual(client.auth_headers(dict(authType="cookie", cookieEnv="SESSION_TEST")),
                             {"Cookie": "JSESSIONID=abc"})
        self.assertEqual(client.auth_headers(dict(authType="pat", token="abc")), {"Authorization": "Bearer abc"})
        self.assertEqual(client.auth_headers(dict(authType="anonymous")), {})
        for config in [{}, dict(authType="unknown"), dict(authType="cookie", cookie="a\r\nX: b")]:
            with self.assertRaises(client.QueryError):
                client.auth_headers(config)

    def test_keyword_and_pagination(self):
        self.conn.getresponse.return_value = response(dict(results=[PAGE], limit=1, _links={"next": "/next"}))
        result = self.api.query("search", dict(keyword='文档"\\', spaceKey="DEV", start=5, limit=1))
        method, url = self.conn.request.call_args.args
        self.assertEqual(method, "GET")
        self.assertEqual(urlsplit(url).path, "/confluence/rest/api/content/search")
        self.assertEqual(parse_qs(urlsplit(url).query), {
            "cql": [r'type = page AND text ~ "文档\"\\" AND space = "DEV"'],
            "start": ["5"], "limit": ["1"], "expand": ["space,version"]})
        self.assertEqual(result["nextStart"], 6)
        self.assertNotIn("body", result["results"][0])
        self.assertEqual(result["results"][0]["url"], BASE + "/pages/viewpage.action?pageId=1234")

    def test_cql_and_spaces(self):
        self.conn.getresponse.side_effect = [response({"results": []}), response({"results": [{"key": "DEV"}]})]
        cql = 'type = page AND label = "test" order by lastmodified desc'
        self.assertIsNone(self.api.query("search", {"cql": cql})["nextStart"])
        self.assertEqual(parse_qs(urlsplit(self.conn.request.call_args.args[1]).query)["cql"], [cql])
        self.assertEqual(self.api.query("spaces", {"spaceKey": "DEV"})["results"], [{"key": "DEV"}])
        self.assertIn("/rest/api/space?", self.conn.request.call_args.args[1])
        for args in [{}, dict(cql=cql, keyword="demo"), dict(cql=cql, spaceKey="DEV")]:
            with self.assertRaises(client.QueryError):
                self.api.query("search", args)

    def test_page_links(self):
        for link in ("/pages/viewpage.action?pageId=1234#heading", "/spaces/DEV/pages/1234/test",
                     "/rest/api/content/1234", "/x/0gQ"):
            self.assertEqual(self.api.page_id(BASE + link), "1234")
        self.conn.getresponse.return_value = response({"results": [PAGE]})
        self.assertEqual(self.api.page_id(BASE + "/display/DEV/研发+%2B+计划"), "1234")
        path = urlsplit(self.conn.request.call_args.args[1])
        self.assertEqual(path.path, "/confluence/rest/api/content")
        self.assertEqual(parse_qs(path.query)["title"], ["研发 + 计划"])

    def test_untrusted_urls_never_receive_credentials(self):
        for page in ("https://other.example.com/confluence/pages/viewpage.action?pageId=1",
                     BASE.replace("https:", "http:") + "/x/0gQ", BASE + "2/x/0gQ",
                     "https://wiki.example.com@other.example/confluence/x/0gQ",
                     BASE + "/pages/viewpage.action?pageId=../admin", "../admin"):
            with self.assertRaises(client.QueryError):
                self.api.read_page(page)
        self.conn.request.assert_not_called()

    def test_page_body_formats_and_offsets(self):
        self.conn.getresponse.side_effect = [response(PAGE) for _ in range(4)]
        a = self.api.read_page("1234", maxChars=4)
        b = self.api.read_page("1234", offset=a["nextOffset"])
        self.assertEqual(a["body"] + b["body"], "## 说明\n正文")
        self.assertEqual(b["version"], 3)
        self.assertIsNone(b["nextOffset"])
        for kind in ("storage", "view"):
            self.assertEqual(self.api.read_page("1234", format=kind)["body"], PAGE["body"][kind]["value"])
            self.assertIn("body." + kind, self.conn.request.call_args.args[1])

    def test_children_and_attachments(self):
        attachment = dict(type="attachment", title="test.pdf", extensions={"fileSize": 12},
                          _links={"download": "/download/attachments/1/test.pdf"})
        self.conn.getresponse.side_effect = [response({"results": [PAGE]}), response({"results": [attachment]})]
        self.api.query("children", {"page": "1"})
        self.assertIn("/rest/api/content/1/child/page?", self.conn.request.call_args.args[1])
        result = self.api.query("attachments", {"page": "1"})["results"][0]
        self.assertIn("/rest/api/content/1/child/attachment?", self.conn.request.call_args.args[1])
        self.assertEqual(result["fileSize"], 12)
        self.assertEqual(result["url"], BASE + "/download/attachments/1/test.pdf")
        self.assertEqual(self.conn.request.call_count, 2)

    def test_markup(self):
        html = ('<script>ignore</script><style>hidden</style><h1>示例</h1>'
                '<ul><li>第一项</li><li>第二项</li></ul>'
                '<table><tr><th>名称</th><th>说明</th></tr><tr><td>甲</td><td>a|b</td></tr></table>'
                '<pre><code>a &lt; b\n  x</code></pre><a href="/confluence/x/0gQ">参考</a>')
        self.assertEqual(to_markdown(html, BASE), '# 示例\n- 第一项\n- 第二项\n| 名称 | 说明 |\n'
                         '| --- | --- |\n| 甲 | a\\|b |\n~~~\na < b\n  x\n~~~\n[参考](' + BASE + '/x/0gQ)')

    def test_markdown_preserves_replaced_requirements(self):
        html = ('<p><del>取消</del><strong>保留</strong></p>'
                '<span style="text-decoration: line-through"><span>旧条件</span></span>')
        self.assertEqual(to_markdown(html, BASE), "~~取消~~**保留**\n~~旧条件~~")

    def test_mcp_errors_do_not_leak_or_stop_subsequent_calls(self):
        self.conn.getresponse.side_effect = [
            response(b"secret", 302), response(b"secret", 401), response(b"secret", 403),
            response(b"<html>secret</html>", mime="text/html"), response(b"secret"), TimeoutError(),
            response({"results": []})]
        def call(args):
            return entry.handle_message(json.dumps({"id": 7, "method": "tools/call", "params": {
                "name": "list_confluence_spaces", "arguments": args}}))["result"]
        with patch.object(entry, "load_environment", return_value=("demo", SITE)):
            for args in [{"limit": True}, {"limit": 101}, {"start": -1}, {"baseUrl": BASE}]:
                self.assertTrue(call(args)["isError"])
            self.conn.request.assert_not_called()
            for reason in ("302", "401", "403", "SSO", "JSON", "超时"):
                err = call({})
                self.assertTrue(err["isError"])
                self.assertIn(reason, err["content"][0]["text"])
                self.assertNotIn("secret", str(err))
            self.assertEqual(json.loads(call({})["content"][0]["text"])["size"], 0)
            self.assertEqual(self.conn.request.call_count, 7)

    def test_plugin_data_and_stdio(self):
        with TemporaryDirectory() as d:
            env = dict(os.environ, PLUGIN_DATA=d)
            cmd = [sys.executable, "-B", str(PLUGIN / "scripts/query_confluence.py")]
            messages = [
                {"id": 1, "method": "initialize"}, {"method": "notifications/initialized"},
                {"id": 2, "method": "tools/list"},
                {"id": 3, "method": "tools/call", "params": {"name": "list_confluence_spaces"}},
                {"id": 4, "method": "ping"}]
            output = subprocess.check_output(cmd, env=env, text=True, timeout=10,
                input="".join(json.dumps(m) + "\n" for m in messages))
            init, tools, missing, pong = [json.loads(line) for line in output.splitlines()]
            self.assertEqual(init["result"]["serverInfo"]["name"], "confluence-query")
            self.assertEqual(len(tools["result"]["tools"]), 5)
            self.assertIn(d, missing["result"]["content"][0]["text"])
            self.assertEqual(pong["result"], {})
            path = Path(d) / "configs/environments.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"defaultEnvironment": "demo", "environments": {"demo": SITE}}))
            with patch.object(client, "CONFIG", path), patch.dict(os.environ, {"CONFLUENCE_DEFAULT_ENVIRONMENT": ""}):
                self.assertEqual(client.load_environment(None), ("demo", SITE))
                with self.assertRaises(client.QueryError):
                    client.load_environment("missing")
