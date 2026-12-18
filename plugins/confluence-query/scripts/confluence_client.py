"""Confluence Server 的只读 REST 客户端。只访问本机配置的站点。"""

import base64
import http.client
import json
import os
import re
import socket
import ssl
from pathlib import Path
from urllib.parse import parse_qs, unquote, unquote_plus, urlencode, urlsplit

from page_markdown import to_markdown

DATA_DIR = Path(os.environ.get("PLUGIN_DATA", Path(__file__).resolve().parents[1]))
CONFIG = DATA_DIR / "configs" / "environments.json"
MAX_BYTES = 16 * 1024 * 1024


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
    name = environment or os.getenv("CONFLUENCE_DEFAULT_ENVIRONMENT") or config.get("defaultEnvironment")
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


class Confluence:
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

    def get(self, endpoint, **params):
        # 页面 URL 只用于提取标识。连接目标固定，禁止将认证头转发到登录页或其他站点。
        cls = http.client.HTTPSConnection if self.site.scheme == "https" else http.client.HTTPConnection
        conn = cls(self.site.hostname, self.site.port, timeout=self.timeout)
        path = self.site.path + "/rest/api/" + endpoint + "?" + urlencode(params)
        try:
            conn.request("GET", path, headers=self.headers)
            response = conn.getresponse()
            status = response.status
            if status != 200:
                hint = {
                    400: "请检查查询参数和 CQL",
                    401: "认证失败，请检查账号、会话或登录限制",
                    403: "没有访问权限，请检查空间权限和页面限制",
                    404: "资源不存在、不可见或 baseUrl 缺少部署前缀",
                    429: "请求过于频繁，请稍后再试",
                }.get(status, "请检查服务状态")
                if 300 <= status < 400:
                    hint = "未跟随重定向，请检查 baseUrl 或 SSO 登录状态"
                raise QueryError(f"Confluence HTTP {status}，{hint}")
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
            raise QueryError(f"无法读取 Confluence 响应（{type(exc).__name__}）")
        finally:
            conn.close()
        try:
            data = json.loads(raw)
        except ValueError:
            raise QueryError("Confluence 返回了无效 JSON")
        if not isinstance(data, dict):
            raise QueryError("Confluence 响应应为 JSON 对象")
        return data

    def page_id(self, page):
        if re.fullmatch(r"[1-9][0-9]*", page):
            return page
        try:
            u = urlsplit(page)
        except ValueError:
            raise QueryError("页面 URL 无效")
        prefix = self.site.path + "/"
        if (u.scheme != self.site.scheme or u.netloc.lower() != self.site.netloc.lower()
                or not u.path.startswith(prefix)):
            raise QueryError("请提供数字页面 ID 或当前环境 baseUrl 下的页面链接")
        path = u.path[len(prefix):].rstrip("/")
        if path == "pages/viewpage.action":
            ids = parse_qs(u.query).get("pageId", [])
            if len(ids) == 1 and re.fullmatch(r"[1-9][0-9]*", ids[0]):
                return ids[0]
        match = re.fullmatch(r"(?:spaces/[^/]+/pages|rest/api/content)/([1-9][0-9]*)(?:/.*)?", path)
        if match:
            return match[1]
        match = re.fullmatch(r"display/([^/]+)/(.+)", path)
        if match:
            result = self.get("content", type="page", spaceKey=unquote(match[1]),
                              title=unquote_plus(match[2]), limit=2)
            rows = result.get("results", [])
            if len(rows) == 1 and re.fullmatch(r"[1-9][0-9]*", str(rows[0].get("id"))):
                return str(rows[0]["id"])
            raise QueryError("未定位到唯一可见页面，请检查空间和标题或直接传页面 ID")
        match = re.fullmatch(r"x/([A-Za-z0-9_-]{1,11})", path)
        if match:
            # Confluence 短链使用小端 ID，且 + / 分别替换为 _ -，与 URL-safe Base64 相反。
            raw = base64.b64decode(match[1].ljust(12, "A"), altchars=b"_-")
            number = int.from_bytes(raw, "little")
            if 0 < number < 2**63:
                return str(number)
        raise QueryError("无法解析页面链接，请直接传页面 ID")

    def summary(self, row):
        result = {k: row[k] for k in ("id", "type", "title", "key", "name", "status") if k in row}
        if row.get("space"):
            result["spaceKey"] = row["space"].get("key")
        if row.get("version"):
            result.update(version=row["version"].get("number"), updatedAt=row["version"].get("when"))
        links = row.get("_links", {})
        link = links.get("download") if row.get("type") == "attachment" else links.get("webui")
        if link:
            result["url"] = self.base + "/" + link.lstrip("/")
        elif row.get("type") == "page":
            result["url"] = self.base + "/pages/viewpage.action?" + urlencode({"pageId": row["id"]})
        if row.get("type") == "attachment":
            ext = row.get("extensions", {})
            result.update(mediaType=ext.get("mediaType"), fileSize=ext.get("fileSize"))
        return result

    def read_page(self, page, format="markdown", offset=0, maxChars=16000):
        page_id = self.page_id(page)
        kind = "storage" if format == "storage" else "view"
        row = self.get("content/" + page_id, expand="space,version,ancestors,body." + kind)
        if row.get("type") != "page" or str(row.get("id")) != page_id:
            raise QueryError("接口未返回所请求的页面")
        body = row.get("body", {}).get(kind, {}).get("value")
        if not isinstance(body, str):
            raise QueryError("页面响应缺少正文，请检查访问权限")
        if format == "markdown":
            body = to_markdown(body, self.base)
        end = offset + maxChars
        return dict(self.summary(row), ancestors=[self.summary(a) for a in row.get("ancestors", [])],
                    format=format, body=body[offset:end], offset=offset, totalChars=len(body),
                    nextOffset=end if end < len(body) else None)

    def query(self, action, args):
        if action == "page":
            return self.read_page(**args)
        start, limit = args.get("start", 0), args.get("limit", 10)
        params = dict(start=start, limit=limit)
        if action == "search":
            keyword, cql = args.get("keyword"), args.get("cql")
            if bool(keyword) == bool(cql) or (cql and "spaceKey" in args):
                raise QueryError("请传 keyword（可搭配 spaceKey）或单独传 cql")
            if keyword:
                cql = "type = page AND text ~ " + cql_string(keyword)
                if "spaceKey" in args:
                    cql += " AND space = " + cql_string(args["spaceKey"])
            data = self.get("content/search", cql=cql, expand="space,version", **params)
        elif action == "spaces":
            if "spaceKey" in args:
                params["spaceKey"] = args["spaceKey"]
            data = self.get("space", **params)
        else:
            pid = self.page_id(args["page"])
            child = "page" if action == "children" else "attachment"
            expand = "space,version" if child == "page" else "version"
            data = self.get(f"content/{pid}/child/{child}", expand=expand, **params)
        rows = data.get("results")
        if not isinstance(rows, list):
            raise QueryError("列表响应缺少 results")
        size = len(rows)
        more = data.get("_links", {}).get("next")
        return dict(start=start, size=size, limit=data.get("limit", limit),
                    nextStart=start + size if more and size else None,
                    results=[self.summary(row) for row in rows])


def cql_string(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
