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

PLUGIN = Path(__file__).resolve().parents[1] / "plugins/jira-query"
sys.path.insert(0, str(PLUGIN / "scripts"))
import jira_client as client
import query_jira as entry

BASE = "https://jira.example.com/jira"
CONFIG = {"baseUrl": BASE, "authType": "basic", "username": "demo", "password": "example"}
USER = {"name": "demo", "displayName": "测试用户", "emailAddress": "hidden@example.com", "active": True}
ITEM = {"key": "OPS-42", "id": "12000", "fields": {"summary": "支付需求", "status": {"name": "开发中"},
        "issuetype": {"name": "需求"}, "assignee": USER, "resolution": None, "project": {"key": "OPS"},
        "customfield_10001": 0, "customfield_10002": [USER]}}
HISTORY = {"id": "11", "author": USER, "created": "2020-02-03",
           "items": [{"field": "status", "fromString": "待处理", "toString": "开发中"}]}


def response(payload, status=200, mime="application/json"):
    stream = io.BytesIO(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
    stream.status = status
    stream.headers = Message()
    stream.headers["Content-Type"] = mime + ";charset=UTF-8"
    return stream


def rpc(tool, **args):
    request = {"id": 7, "jsonrpc": "2.0", "method": "tools/call",
               "params": {"name": tool, "arguments": args}}
    return entry.handle_message(json.dumps(request))["result"]


class JiraTest(unittest.TestCase):
    def setUp(self):
        https = patch("http.client.HTTPSConnection")
        self.conn = https.start().return_value
        self.addCleanup(https.stop)
        config = patch.object(entry, "load_environment", return_value=("company", CONFIG))
        config.start()
        self.addCleanup(config.stop)

    def tearDown(self):
        for call in self.conn.request.call_args_list:
            method, url = call.args
            self.assertEqual(method, "GET")
            self.assertTrue(url.startswith("/jira/rest/api/2/"))
            self.assertNotIn("body", call.kwargs)

    def query(self, name, payload, **args):
        self.conn.getresponse.return_value = response(payload)
        result = rpc(name, **args)
        self.assertFalse(result.get("isError"), result)
        text = result["content"][0]["text"]
        self.assertNotIn("hidden@example.com", text)
        data = json.loads(text)
        self.assertEqual(data["environment"], "company")
        return data

    def endpoint(self, expected):
        path = urlsplit(self.conn.request.call_args.args[1])
        self.assertEqual(path.path, "/jira/rest/api/2/" + expected)
        return parse_qs(path.query)

    def test_search_with_project_pagination_and_selected_fields(self):
        payload = dict(issues=[ITEM], startAt=5, maxResults=1, total=12,
                       names={"customfield_10001": "序号", "customfield_10002": "评审人"})
        rows = self.query("search_jira", payload, keyword='需求"\\', project="OPS", start=5, limit=1,
                          customFields="customfield_10001, customfield_10002")
        params = self.endpoint("search")
        self.assertEqual(params["jql"], [r'project = "OPS" AND text ~ "需求\"\\" ORDER BY updated DESC'])
        self.assertEqual(params["startAt"], ["5"])
        self.assertEqual(params["maxResults"], ["1"])
        self.assertEqual(params["expand"], ["names"])
        self.assertNotIn("description", params["fields"][0])
        self.assertEqual(rows["nextStart"], 6)
        item = rows["results"][0]
        self.assertEqual(item["url"], BASE + "/browse/OPS-42")
        self.assertEqual(item["customFields"]["customfield_10001"], {"name": "序号", "value": 0})
        self.assertEqual(item["customFields"]["customfield_10002"]["value"][0]["name"], "demo")
        self.assertIsNone(item["resolution"])

    def test_jql_is_passed_intact_and_no_unrequested_custom_fields(self):
        jql = 'assignee = currentUser() AND summary ~ "A&B" ORDER BY updated DESC'
        result = self.query("search_jira", dict(issues=[ITEM], startAt=0, total=1), jql=jql)
        self.assertEqual(self.endpoint("search")["jql"], [jql])
        self.assertIsNone(result["nextStart"])
        self.assertNotIn("customFields", result["results"][0])
        self.assertEqual(client.make_jql({"project": "ABC_2"}), 'project = "ABC_2" ORDER BY updated DESC')

    def test_detail_and_links(self):
        fields = dict(ITEM["fields"], description="中文描述", environment="test", labels=["A"],
                      parent={"key": "OPS-1"}, subtasks=[{"key": "OPS-43"}],
                      issuelinks=[{"type": {"inward": "依赖"}, "inwardIssue": {"key": "OPS-2"}},
                                  {"type": {"outward": "阻塞"}, "outwardIssue": {"key": "OPS-3"}}],
                      attachment=[{"filename": "图.png", "size": 12, "author": USER}])
        payload = dict(ITEM, fields=fields, names={"customfield_10001": "序号"})
        a = self.query("get_jira_issue", payload, issue=BASE + "/browse/OPS-42?focusedCommentId=3#link",
                       maxChars=2, customFields="customfield_10001")
        self.assertEqual(self.endpoint("issue/OPS-42")["expand"], ["names"])
        self.assertEqual(a["customFields"]["customfield_10001"]["name"], "序号")
        self.assertEqual(a["issueEnvironment"], "test")
        self.assertEqual(a["parent"]["key"], "OPS-1")
        self.assertEqual(a["subtasks"][0]["key"], "OPS-43")
        self.assertEqual([link["relationship"] for link in a["links"]], ["依赖", "阻塞"])
        self.assertEqual(a["attachments"][0]["filename"], "图.png")
        b = self.query("get_jira_issue", payload, issue="12000", offset=a["nextOffset"])
        self.endpoint("issue/12000")
        self.assertEqual(a["description"] + b["description"], "中文描述")
        self.assertIsNone(b["nextOffset"])

    def test_comments_and_history_pagination(self):
        row = dict(id="100", author=USER, body="待确认")
        comments = self.query("list_jira_comments", dict(comments=[row], total=20, startAt=2),
                              issue="ops-42", start=2, limit=1)
        self.assertEqual(self.endpoint("issue/OPS-42/comment"), {"startAt": ["2"], "maxResults": ["1"]})
        self.assertEqual(comments["nextStart"], 3)
        self.assertEqual(comments["results"][0]["body"], "待确认")
        changelog = dict(startAt=0, total=7, histories=[HISTORY, HISTORY])
        history = self.query("get_jira_changelog", {"changelog": changelog}, issue="OPS-42", start=1, limit=1)
        self.assertEqual(self.endpoint("issue/OPS-42")["expand"], ["changelog"])
        self.assertEqual(history["results"][0]["items"][0]["fromString"], "待处理")
        self.assertTrue(history["partial"])
        self.assertEqual(history["serverTotal"], 7)
        self.assertEqual(history["total"], 2)
        self.assertIsNone(history["nextStart"])

    def test_projects_fields_and_myself(self):
        data = [{"key": "APP", "name": "应用"}, {"key": "OPS", "name": "服务"}]
        result = self.query("list_jira_projects", data, keyword="ops")
        self.endpoint("project")
        self.assertEqual(result["results"], [data[1]])
        fields = [{"id": "customfield_10001", "name": "序号", "custom": True, "clauseNames": ["cf[10001]"]}]
        for keyword in ("序号", "cf[10001]", "customfield_"):
            result = self.query("list_jira_fields", fields, keyword=keyword)
            self.assertEqual(result["results"], fields)
            self.endpoint("field")
        self.assertEqual(self.query("get_jira_myself", USER)["name"], "demo")
        self.endpoint("myself")

    def test_remote_link_metadata_is_not_fetched(self):
        url = "https://wiki.example.com/pages/viewpage.action?pageId=123"
        links = [{"id": 1, "application": {"name": "Confluence"}, "object": {"title": "需求", "url": url}}]
        result = self.query("list_jira_remote_links", links, issue="OPS-42")
        self.endpoint("issue/OPS-42/remotelink")
        self.assertEqual(result["results"][0]["url"], url)
        self.conn.request.assert_called_once()

    def test_supported_urls_and_no_cross_site_access(self):
        api = client.Jira(CONFIG)
        for path in ("/browse/OPS-42", "/projects/OPS/issues/OPS-42", "/rest/api/2/issue/OPS-42",
                     "/secure/RapidBoard.jspa?rapidView=2&selectedIssue=OPS-42"):
            self.assertEqual(api.issue_id(BASE + path), "OPS-42")
        for issue in ("https://else.example.com/jira/browse/OPS-42", "http://jira.example.com/jira/browse/OPS-42",
                      BASE + "2/browse/OPS-42", BASE + "/browse/OPS-42/watchers", "../admin",
                      BASE + "/secure/RapidBoard.jspa?selectedIssue=../admin", "OPS-42?foo=x", "OPS-42%2f../admin"):
            self.assertTrue(rpc("get_jira_issue", issue=issue)["isError"])
        self.conn.request.assert_not_called()

    def test_invalid_calls_do_not_send_requests(self):
        bad = [{}, {"keyword": " "}, {"jql": "a", "project": "OPS"}, {"project": 'X" or 1'},
               {"keyword": "a", "customFields": "*all"}, {"start": -1}, {"limit": True},
               {"limit": 101}, {"baseUrl": BASE}, {"method": "PUT"}, {"password": "secret"}]
        for args in bad:
            self.assertTrue(rpc("search_jira", **args)["isError"])
        self.assertTrue(rpc("get_jira_issue")["isError"])
        self.assertTrue(rpc("update_jira_issue", issue="OPS-42")["isError"])
        self.conn.request.assert_not_called()

    def test_mcp_recovers_without_disclosing_headers_or_login_pages(self):
        self.conn.getresponse.side_effect = [
            response(b"secret", status=302), response(b"secret", status=401), response(b"secret", status=403),
            response(b"secret", mime="text/html"), response(b"secret"), response({"error": "secret"}),
            TimeoutError(), ConnectionResetError(), response([])]
        for reason in ("302", "401", "403", "SSO", "JSON", "JSON", "超时", "ConnectionResetError"):
            reply = rpc("list_jira_projects")
            self.assertTrue(reply["isError"])
            self.assertIn(reason, reply["content"][0]["text"])
            self.assertNotIn("secret", str(reply))
        self.assertNotIn("isError", rpc("list_jira_projects"))
        self.assertEqual(self.conn.request.call_count, 9)

    def test_authentication(self):
        basic = client.auth_headers(CONFIG)["Authorization"]
        self.assertEqual(base64.b64decode(basic.split()[1]), b"demo:example")
        with patch.dict(os.environ, {"TEST_JIRA_PAT": "abc"}):
            self.assertEqual(client.auth_headers(dict(authType="pat", tokenEnv="TEST_JIRA_PAT")),
                             {"Authorization": "Bearer abc"})
        self.assertEqual(client.auth_headers(dict(authType="cookie", cookie="JSESSIONID=abc")),
                         {"Cookie": "JSESSIONID=abc"})
        for config in ({}, dict(authType="cookie", cookie="bad\nheader"), dict(authType="unsupported")):
            with self.assertRaises(client.QueryError):
                client.auth_headers(config)

    def test_stdio_is_read_only_and_setup_errors_are_actionable(self):
        with TemporaryDirectory() as d:
            cmd = [sys.executable, "-B", str(PLUGIN / "scripts/query_jira.py")]
            messages = [{"id": 1, "method": "initialize"}, {"method": "notifications/initialized"},
                        {"id": 2, "method": "tools/list"},
                        {"id": 3, "method": "tools/call", "params": {"name": "get_jira_myself"}},
                        {"id": 4, "method": "ping"}]
            replies = subprocess.check_output(cmd, text=True, env=dict(os.environ, PLUGIN_DATA=d),
                input="".join(json.dumps(m) + "\n" for m in messages), timeout=10)
            init, tools, missing, pong = [json.loads(line)["result"] for line in replies.splitlines()]
            self.assertEqual(init["serverInfo"]["name"], "jira-query")
            self.assertEqual(len(tools["tools"]), 8)
            self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools["tools"]))
            self.assertIn(str(Path(d) / "configs/environments.json"), missing["content"][0]["text"])
            self.assertEqual(pong, {})
