"""Jira Server 的只读 REST 客户端。只访问本机配置的站点。"""

import base64
import http.client
import json
import os
import re
import socket
import ssl
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

DATA_DIR = Path(os.environ.get("PLUGIN_DATA", Path(__file__).resolve().parents[1]))
CONFIG = DATA_DIR / "configs" / "environments.json"
MAX_BYTES = 16 * 1024 * 1024
SUMMARY_FIELDS = "summary,issuetype,project,status,priority,resolution,assignee,reporter,created,updated"
DETAIL_FIELDS = (SUMMARY_FIELDS + ",description,environment,duedate,resolutiondate,labels,components,"
                 "versions,fixVersions,parent,subtasks,issuelinks,attachment")
ISSUE_ID = re.compile(r"(?:[A-Za-z0-9][A-Za-z0-9_]*-)?[1-9][0-9]*")


class QueryError(ValueError):
    """可安全返回给 CLI 和 MCP 调用方的诊断。"""


def load_environment(environment):
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise QueryError(f"请先配置 {CONFIG}，可参考插件的 configs/environments.example.json")
    except (OSError, ValueError):
        raise QueryError(f"无法读取 {CONFIG}，请检查文件权限和 JSON 格式")
    if not isinstance(config, dict) or not isinstance(config.get("environments"), dict):
        raise QueryError("配置中缺少 environments 对象")
    name = environment or os.getenv("JIRA_DEFAULT_ENVIRONMENT") or config.get("defaultEnvironment")
    if not isinstance(name, str) or not isinstance(config["environments"].get(name), dict):
        raise QueryError("请选择已配置的 environment 或设置 defaultEnvironment")
    return name, config["environments"][name]


def auth_headers(config):
    def secret(key):
        value = config.get(key)
        var = config.get(key + "Env")
        if not value and isinstance(var, str) and var:
            value = os.getenv(var)
        if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
            raise QueryError(f"请检查本机配置 {key} 或 {key}Env")
        return value

    mode = config.get("authType", "basic")
    if mode == "basic":
        user = secret("username")
        if ":" in user:
            raise QueryError("Basic 用户名不能包含冒号")
        pair = (user + ":" + secret("password")).encode("utf-8")
        return {"Authorization": "Basic " + base64.b64encode(pair).decode("ascii")}
    if mode == "cookie":
        return {"Cookie": secret("cookie")}
    if mode == "pat":
        return {"Authorization": "Bearer " + secret("token")}
    if mode == "anonymous":
        return {}
    raise QueryError("authType 支持 basic、cookie、pat 或 anonymous")


class Jira:
    def __init__(self, config):
        base = config.get("baseUrl")
        if not isinstance(base, str) or re.search(r"[\s\\]", base):
            raise QueryError("请检查 baseUrl")
        self.base = base.rstrip("/")
        try:
            self.site = urlsplit(self.base)
            port = self.site.port
        except ValueError:
            raise QueryError("请检查 baseUrl 的主机和端口")
        if (self.site.scheme not in ("http", "https") or not self.site.hostname
                or self.site.username is not None or self.site.query or self.site.fragment
                or port == 0):
            raise QueryError("baseUrl 应为含部署前缀的 HTTP(S) 站点地址，不含账号、查询串或片段")
        self.timeout = config.get("timeoutSeconds", 20)
        if type(self.timeout) is not int or not 1 <= self.timeout <= 300:
            raise QueryError("timeoutSeconds 须为 1 到 300 的整数")
        self.headers = {"Accept": "application/json", **auth_headers(config)}

    def _get(self, endpoint, **params):
        # 工单 URL 只用于提取编号。连接目标固定，禁止将认证头转发到登录页或其他站点。
        cls = http.client.HTTPSConnection if self.site.scheme == "https" else http.client.HTTPConnection
        conn = cls(self.site.hostname, self.site.port, timeout=self.timeout)
        path = self.site.path + "/rest/api/2/" + endpoint
        if params:
            path += "?" + urlencode(params)
        try:
            conn.request("GET", path, headers=self.headers)
            response = conn.getresponse()
            status = response.status
            if status != 200:
                hint = {
                    400: "请检查查询参数、字段和 JQL",
                    401: "认证失败，请检查账号、会话或登录限制",
                    403: "没有访问权限，请检查项目权限和工单安全级别",
                    404: "资源不存在、不可见或 baseUrl 缺少部署前缀",
                    414: "查询地址过长，请缩短 JQL 或减少返回字段",
                    429: "请求过于频繁，请稍后再试",
                }.get(status, "请检查服务状态")
                if 300 <= status < 400:
                    hint = "未跟随重定向，请检查 baseUrl 或 SSO 登录状态"
                raise QueryError(f"Jira HTTP {status}，{hint}")
            if response.headers.get_content_type() != "application/json":
                raise QueryError("未收到 JSON，请检查 baseUrl 或 SSO 登录状态")
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise QueryError("单次响应超过 16 MiB，请缩小查询范围")
        except (socket.timeout, TimeoutError):
            raise QueryError(f"连接或读取超时（{self.timeout} 秒）")
        except ssl.SSLCertVerificationError:
            raise QueryError("TLS 证书验证失败，请检查主机名或配置受信任的 CA")
        except (OSError, http.client.HTTPException, UnicodeError) as exc:
            raise QueryError(f"无法读取 Jira 响应（{type(exc).__name__}）")
        finally:
            conn.close()
        try:
            data = json.loads(raw)
        except ValueError:
            raise QueryError("Jira 返回了无效 JSON")
        expects_list = endpoint in ("field", "project") or endpoint.endswith("/remotelink")
        if not isinstance(data, list if expects_list else dict):
            raise QueryError("Jira 返回了与接口不匹配的 JSON 结构")
        return data

    def issue_id(self, value):
        if ISSUE_ID.fullmatch(value):
            return value.upper()
        try:
            url = urlsplit(value)
        except ValueError:
            raise QueryError("工单 URL 无效")
        prefix = self.site.path + "/"
        if (url.scheme != self.site.scheme or url.netloc.lower() != self.site.netloc.lower()
                or not url.path.startswith(prefix)):
            raise QueryError("请提供工单编号、数字 ID 或当前 Jira 站点的工单 URL")
        path = url.path[len(prefix):].rstrip("/")
        match = re.fullmatch(r"(?:browse|rest/api/2/issue|projects/[^/]+/issues)/([^/]+)", path)
        if match and ISSUE_ID.fullmatch(match[1]):
            return match[1].upper()
        if path.startswith(("secure/", "projects/", "issues", "boards/")):
            selected = parse_qs(url.query).get("selectedIssue", [])
            if len(selected) == 1 and ISSUE_ID.fullmatch(selected[0]):
                return selected[0].upper()
        raise QueryError("无法识别工单链接，请直接提供工单编号")

    def _summary(self, issue):
        key = issue["key"]
        fields = issue.get("fields") or {}
        result = dict(pick(issue, "id", "key"), url=self.base + "/browse/" + key)
        result.update(pick(fields, "summary", "created", "updated"))
        for k in ("issuetype", "status", "priority", "resolution", "assignee", "reporter", "project"):
            if k in fields:
                result[k] = brief(fields[k])
        return result

    def _detail(self, issue, args):
        result = self._summary(issue)
        fields = issue["fields"]
        result.update(pick(fields, "duedate", "resolutiondate", "labels"))
        if "environment" in fields:
            result["issueEnvironment"] = fields["environment"]
        description = fields.get("description")
        if isinstance(description, str):
            offset = args.get("offset", 0)
            end = offset + args.get("maxChars", 16000)
            result.update(description=description[offset:end], offset=offset, totalChars=len(description),
                          nextOffset=end if end < len(description) else None)
        else:
            result["description"] = description
        for k in ("components", "versions", "fixVersions"):
            result[k] = [v["name"] for v in fields.get(k) or []]
        if fields.get("parent"):
            result["parent"] = self._summary(fields["parent"])
        result["subtasks"] = [self._summary(v) for v in fields.get("subtasks") or []]
        result["links"] = []
        for link in fields.get("issuelinks") or []:
            for direction in ("inward", "outward"):
                other = link.get(direction + "Issue")
                if other:
                    result["links"].append(dict(self._summary(other), direction=direction,
                                                relationship=link["type"].get(direction)))
        result["attachments"] = [
            pick(file, "id", "filename", "size", "mimeType", "created", "content")
            for file in fields.get("attachment") or []
        ]
        return result

    def query(self, action, args):
        start, limit = args.get("start", 0), args.get("limit", 10)
        if action == "myself":
            user = self._get("myself")
            if not (user.get("name") or user.get("key") or user.get("displayName")):
                raise QueryError("未获取到 Jira 当前用户，请检查登录状态")
            return pick(user, "key", "name", "displayName", "active", "timeZone")

        if action in ("projects", "fields"):
            keyword = args.get("keyword", "").casefold()
            keys = ("id", "key", "name", "projectTypeKey") if action == "projects" else (
                "id", "name", "custom", "searchable", "clauseNames")
            data = self._get("project" if action == "projects" else "field")
            rows = [pick(row, *keys) for row in data if not keyword or any(
                keyword in str(row.get(k, "")).casefold() for k in ("key", "id", "name", "clauseNames"))]
            return page(rows[start:start + limit], start, len(rows))

        if action in ("search", "issue"):
            custom = custom_ids(args.get("customFields"))
            fields = SUMMARY_FIELDS if action == "search" else DETAIL_FIELDS
            params = {"fields": ",".join([fields] + custom)}
            if custom:
                params["expand"] = "names"
            if action == "issue":
                issue = self._get("issue/" + self.issue_id(args["issue"]), **params)
                detail = self._detail(issue, args)
                if custom:
                    detail["customFields"] = custom_values(issue, issue.get("names", {}), custom)
                return detail

            data = self._get("search", jql=make_jql(args), startAt=start, maxResults=limit, **params)
            rows = []
            for issue in data["issues"]:
                row = self._summary(issue)
                if custom:
                    row["customFields"] = custom_values(issue, data.get("names", {}), custom)
                rows.append(row)
            return page(rows, data["startAt"], data["total"])

        path = "issue/" + self.issue_id(args["issue"])
        if action == "comments":
            data = self._get(path + "/comment", startAt=start, maxResults=limit)
            rows = [dict(pick(c, "id", "created", "updated", "body"), author=brief(c.get("author")))
                    for c in data["comments"]]
            return page(rows, data["startAt"], data["total"])

        if action == "changelog":
            # Server 8.0 将历史嵌在工单中，不能把本地分页当成服务端完整历史。
            data = self._get(path, fields="summary", expand="changelog").get("changelog")
            if not data or "histories" not in data:
                raise QueryError("Jira 未返回 changelog，无法确认变更历史")
            history = data["histories"]
            rows = [dict(pick(h, "id", "created", "items"), author=brief(h.get("author")))
                    for h in history[start:start + limit]]
            result = page(rows, start, len(history))
            result["serverTotal"] = data.get("total")
            result["partial"] = bool(data.get("startAt", 0) or data.get("total", 0) > len(history))
            return result

        if action == "remote-links":
            links = self._get(path + "/remotelink")
            rows = [dict(pick(link["object"], "url", "title", "summary"), id=link.get("id"),
                         relationship=link.get("relationship"), application=(link.get("application") or {}).get("name"))
                    for link in links[start:start + limit]]
            return page(rows, start, len(links))
        raise QueryError("未知 Jira 查询")


def pick(row, *keys):
    return {key: row[key] for key in keys if key in row}


def brief(value):
    return pick(value, "id", "key", "name", "displayName") if value else None


def page(rows, start, total):
    end = start + len(rows)
    return dict(start=start, size=len(rows), total=total, results=rows,
                nextStart=end if rows and end < total else None)


def make_jql(args):
    keyword, jql, project = args.get("keyword"), args.get("jql"), args.get("project")
    if jql:
        if keyword or project:
            raise QueryError("jql 不与 keyword 或 project 混用")
        return jql
    clauses = []
    if project:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_]*", project):
            raise QueryError("project 应为项目 Key 或数字 ID，复杂条件请使用 jql")
        clauses.append('project = "' + project + '"')
    if keyword:
        text = keyword.replace("\\", "\\\\").replace('"', '\\"')
        clauses.append('text ~ "' + text + '"')
    if not clauses:
        raise QueryError("请指定 keyword、project 或 jql，避免无条件搜索")
    return " AND ".join(clauses) + " ORDER BY updated DESC"


def custom_ids(value):
    if not value:
        return []
    ids = list(dict.fromkeys(s.strip() for s in value.split(",")))
    if not all(re.fullmatch(r"customfield_[0-9]+", field) for field in ids):
        raise QueryError("customFields 仅接受逗号分隔的 customfield_数字，请用 list_jira_fields 查找 ID")
    return ids


def custom_values(issue, names, ids):
    def clean(value):
        if isinstance(value, list):
            return [clean(item) for item in value]
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if k not in ("self", "avatarUrls", "emailAddress")}
        return value

    fields = issue["fields"]
    return {k: {"name": names.get(k), "value": clean(fields[k])} for k in ids if k in fields}
