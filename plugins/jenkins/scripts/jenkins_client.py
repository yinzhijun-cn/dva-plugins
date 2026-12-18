"""Jenkins REST 客户端。只访问本机配置的站点。"""

import base64
import http.client
import io
import json
import os
import re
import socket
import ssl
from collections import deque
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlsplit

from jenkins_request import MAX_BYTES, READ, QueryError, endpoint, payload, result

DATA_DIR = Path(os.environ.get("PLUGIN_DATA", Path(__file__).resolve().parents[1]))
CONFIG = DATA_DIR / "configs" / "environments.json"

BUILD = re.compile(r"[1-9][0-9]{0,9}|last(?:Build|FailedBuild|SuccessfulBuild|CompletedBuild)")
SUMMARY = "number,building,result,timestamp,duration"


def load_environment(environment, job=""):
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise QueryError(f"请先配置 {CONFIG}，可参考插件的 configs/environments.example.json")
    except (OSError, ValueError):
        raise QueryError(f"无法读取 {CONFIG}，请检查文件权限和 JSON 格式")
    if not isinstance(config, dict) or not isinstance(config.get("environments"), dict):
        raise QueryError("配置中缺少 environments 对象")
    name = environment or os.getenv("JENKINS_DEFAULT_ENVIRONMENT") or config.get("defaultEnvironment")
    # 同一站点可按视图配置多个环境。只匹配本机已登记的地址，随后仍由 job_path 校验。
    if not environment and "://" in job:
        matches = {}
        for key, site in config["environments"].items():
            if not isinstance(site, dict) or not isinstance(site.get("baseUrl"), str):
                continue
            prefix = site["baseUrl"].rstrip("/") + "/"
            if job.startswith(prefix):
                matches[key] = unquote(job[len(prefix):]).casefold()
        if len(matches) == 1:
            name = next(iter(matches))
        elif matches:
            candidates = [key for key, path in matches.items()
                          if path.startswith(("view/" + key.casefold() + "/", "job/" + key.casefold() + "-"))]
            if len(candidates) != 1:
                raise QueryError("该站点配置了多个环境，请指定 environment：" + "、".join(matches))
            name = candidates[0]
    if not isinstance(name, str) or not isinstance(config["environments"].get(name), dict):
        raise QueryError("请选择已配置的 environment 或设置 defaultEnvironment")
    return name, config["environments"][name]


def credentials(config):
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
        token = secret("apiToken")
        pair = (user + ":" + token).encode("utf-8")
        return token, base64.b64encode(pair).decode("ascii")
    if mode == "anonymous":
        return "", ""
    raise QueryError("authType 支持 basic 或 anonymous")


def segment(name):
    if (re.search(r"[/\\?#;\x00-\x1f\x7f]|%(?!2[fF])", name)
            or any(part in ("", ".", "..") for part in re.split("(?i)%2f", name))):
        raise QueryError("无效任务或视图名称，请提供完整任务路径或 Jenkins URL")
    return quote(name, safe="")


class Jenkins:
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
        self.view = config.get("defaultView")
        if self.view is not None and (not isinstance(self.view, str) or not self.view.strip()):
            raise QueryError("defaultView 须为非空视图名")
        self.token, self.basic = credentials(config)

    def send(self, method, path, headers, data=None, limit=MAX_BYTES, output=None):
        if self.basic:
            headers["Authorization"] = "Basic " + self.basic
        cls = http.client.HTTPSConnection if self.site.scheme == "https" else http.client.HTTPConnection
        conn = cls(self.site.hostname, self.site.port, timeout=self.timeout)
        uncertain = "" if method in READ else "，操作结果未知，请核实后再决定是否重试"
        try:
            kwargs = {} if data is None else {"body": data}
            conn.request(method, self.site.path + path, headers=headers, **kwargs)
            response = conn.getresponse()
            if output is not None:
                if not 200 <= response.status < 300:
                    self.http_error(response.status)
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)
                if response.length:
                    raise QueryError("下载中断，请丢弃不完整的输出")
                return response.status, response.headers, b""
            raw = response.read(limit + 1)
            if len(raw) <= limit and response.length:
                raise QueryError("响应传输中断" + uncertain)
            return response.status, response.headers, raw
        except (socket.timeout, TimeoutError):
            raise QueryError(f"连接或读取超时（{self.timeout} 秒）" + uncertain)
        except ssl.SSLCertVerificationError:
            raise QueryError("TLS 证书验证失败，请检查主机名或配置受信任的 CA")
        except (OSError, http.client.HTTPException, UnicodeError) as exc:
            raise QueryError(f"无法读取 Jenkins 响应（{type(exc).__name__}）" + uncertain)
        finally:
            conn.close()

    def crumb(self):
        # API Token 免 crumb。匿名 POST 在同一会话内使用 Jenkins 签发的 crumb。
        status, headers, raw = self.send("GET", "/crumbIssuer/api/json", {"Accept": "application/json"}, limit=65536)
        if status == 404:
            return {}
        if status != 200 or headers.get_content_type() != "application/json":
            raise QueryError(f"无法获取 Jenkins crumb（HTTP {status}），请检查站点与认证")
        try:
            issuer = json.loads(raw)
            field, crumb = issuer["crumbRequestField"], issuer["crumb"]
            if (not re.fullmatch(r"[a-zA-Z0-9-]+", field) or not re.fullmatch(r"[!-~]+", crumb)
                    or field.lower() in {"host", "authorization", "cookie", "content-length", "transfer-encoding"}):
                raise ValueError
            cookies = SimpleCookie()
            for value in headers.get_all("Set-Cookie", []):
                cookies.load(value)
            auth = {field: crumb}
            if cookies:
                auth["Cookie"] = "; ".join(f"{k}={v.coded_value}" for k, v in cookies.items())
            return auth
        except (CookieError, TypeError, KeyError, ValueError):
            raise QueryError("无效的 Jenkins crumb 或会话 Cookie")

    def request(self, args, output=None):
        method = args["method"]
        path = endpoint(args["path"], args.get("query"))
        headers, data = payload(args)
        if method == "POST" and not self.basic:
            headers.update(self.crumb())
        limit = args.get("maxBytes", 65536)
        status, meta, raw = self.send(method, path, headers, data, limit, output)
        if status >= 400:
            self.http_error(status)
        return result(status, meta, raw, limit, args.get("encoding", "auto"))

    @staticmethod
    def http_error(status):
        hint = {
            400: "请检查参数或请求体",
            401: "认证失败，请检查用户名和 API Token",
            403: "请检查账号权限或 CSRF 配置",
            404: "资源不可见或不存在，请检查部署前缀、路径、构建号或插件",
            405: "接口不支持此 HTTP 方法",
            409: "资源状态冲突",
            415: "请检查 Content-Type 和请求体格式",
            429: "请求过于频繁，请稍后再试",
        }.get(status, "请检查服务状态，写操作应先核实结果")
        if 300 <= status < 400:
            hint = "未跟随重定向，请检查 baseUrl 或 SSO 登录状态"
        raise QueryError(f"Jenkins HTTP {status}，{hint}")

    def get(self, path, tree=None):
        mime = "application/json" if tree else "text/plain"
        path += "/api/json?" + urlencode({"tree": tree}) if tree else "/consoleText"
        status, headers, raw = self.send("GET", path, {"Accept": mime})
        if status != 200:
            self.http_error(status)
        if headers.get_content_type() != mime:
            raise QueryError(f"未收到 {mime}，请检查 baseUrl 或 SSO 登录状态")
        if len(raw) > MAX_BYTES and tree:
            raise QueryError("JSON 响应超过 32 MiB，请缩小查询范围")
        if not tree:
            return raw
        try:
            data = json.loads(raw)
        except ValueError:
            raise QueryError("Jenkins 返回了无效 JSON")
        if not isinstance(data, dict):
            raise QueryError("Jenkins 返回了与接口不匹配的 JSON 结构")
        return data

    def job_path(self, value):
        # 只从本站链接提取路径。按段重新编码，保留多分支任务名中的字面 %2F。
        build = None
        if "://" in value:
            try:
                url = urlsplit(value)
            except ValueError:
                raise QueryError("无效 Jenkins URL")
            prefix = self.site.path + "/"
            if (url.scheme != self.site.scheme or url.netloc.lower() != self.site.netloc.lower()
                    or not url.path.startswith(prefix)):
                raise QueryError("请提供当前 Jenkins 站点的链接")
            parts = url.path[len(prefix):].rstrip("/").split("/")
            if parts[0] == "view" and len(parts) >= 4:
                parts = parts[2:]
            names = []
            while len(parts) >= 2 and parts[0] == "job":
                names.append(unquote(parts[1]))
                parts = parts[2:]
            if parts and BUILD.fullmatch(parts[0]):
                build = parts.pop(0)
            if not names or (parts and not (build and parts in (["console"], ["consoleText"], ["consoleFull"]))):
                raise QueryError("请提供标准任务、构建或控制台 URL")
        else:
            names = value.split("/")
        return "".join("/job/" + segment(n) for n in names), build

    def query(self, action, args):
        if action == "queue":
            fields = "id,why,blocked,stuck,inQueueSince,cancelled,task[name,url],executable[number,url]"
            if "queueId" in args:
                return self.get(f"/queue/item/{args['queueId']}", fields)
            return self.get("/queue", f"items[{fields}]")
        if action == "cancel":
            return self.request(dict(method="POST", path="/queue/cancelItem", query={"id": args["queueId"]}))
        start, limit = args.get("start", 0), args.get("limit", 10)
        if action == "jobs":
            path, number = self.job_path(args["folder"]) if "folder" in args else ("", None)
            if number:
                raise QueryError("请提供文件夹而非构建链接")
            view = args.get("view", self.view if not path else None)
            if view:
                path += "/view/" + segment(view)
            data = self.get(path, "jobs[name,fullName,color],views[name]")
            jobs = data["jobs"]
            keyword = args.get("keyword", "").casefold()
            rows = [j for j in jobs if keyword in j["name"].casefold()]
            return dict(view=view, jobs=rows[start:start + limit], total=len(rows),
                        views=list(dict.fromkeys(v["name"] for v in data.get("views", []))),
                        nextStart=start + limit if len(rows) > start + limit else None)

        path, linked = self.job_path(args["job"])
        if action == "trigger":
            if linked:
                raise QueryError("触发新构建请使用任务名或任务 URL")
            request = dict(method="POST", path=path + "/build")
            if "parameters" in args:
                request.update(path=path + "/buildWithParameters", form=args["parameters"])
            if "delay" in args:
                request["query"] = {"delay": str(args["delay"]) + "sec"}
            return self.request(request)
        if action == "stop":
            number = args.get("build", linked)
            if not number or not re.fullmatch(r"[1-9][0-9]{0,9}", number) or (linked and number != linked):
                raise QueryError("停止构建须提供明确且一致的数字构建号")
            return self.request(dict(method="POST", path=path + "/" + number + "/stop"))
        if action == "builds":
            tree = f"builds[{SUMMARY}]{{{start},{start + limit + 1}}}"
            rows = self.get(path, tree)["builds"]
            return dict(jobUrl=self.base + path + "/", builds=rows[:limit],
                        nextStart=start + limit if len(rows) > limit else None)

        mode = args.get("mode", "errors")
        if ("keyword" in args and mode != "errors") or ("line" in args and mode != "lines"):
            raise QueryError("keyword 仅适用于 errors，line 仅适用于 lines")
        build = args.get("build", linked or "lastBuild")
        if not BUILD.fullmatch(build) or (linked and linked != build):
            raise QueryError("请检查构建号与 URL 是否一致，或使用支持的构建别名")
        # 即使用户直接用 lastBuild 查日志，也必须固定实际编号。
        if action == "build" or not build.isdigit():
            tree = SUMMARY + ",actions[lastBuiltRevision[SHA1],failCount,skipCount,totalCount]"
            data = self.get(path + "/" + build, tree)
            number = data["number"]
            if type(number) is not int or number < 1 or (build.isdigit() and int(build) != number):
                raise QueryError("Jenkins 返回的构建号不匹配")
            build = str(number)
        url = self.base + path + "/" + build
        if action == "build":
            summary = {key: data.get(key) for key in SUMMARY.split(",")}
            actions = [a for a in data.get("actions", []) if a]
            revisions = [a["lastBuiltRevision"]["SHA1"] for a in actions if a.get("lastBuiltRevision")]
            tests = [{k: a.get(k) for k in ("failCount", "skipCount", "totalCount")}
                     for a in actions if "failCount" in a]
            return dict(summary, url=url + "/", revisions=revisions, tests=tests)

        raw = self.get(path + "/" + build)
        return dict(number=int(build), url=url + "/console",
                    **console(raw, args, (self.basic, self.token)))


ERROR = re.compile(
    r"\[ERROR\]|\b(?:error|fatal|failure):|\bCaused by:|cannot find symbol|"
    r"\b\w*Exception:|connection (?:refused|timed out)|socket is not established|"
    r"could not (?:resolve|find|transfer)|no such (?:file|method)|permission denied|"
    r"no space left|outofmemoryerror|build failed|tests run:.*failures: [1-9]|"
    r"npm (?:ERR!|error)|script returned exit code|traceback \(most recent call last\)|"
    r"错误[:：]|编译失败", re.I)
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
SENSITIVE = re.compile(
    r"""(?i)(?:authorization|cookie|password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|"""
    r"""private[_-]?key|credentials?)["']?\s*[:=]|\b(?:bearer|basic)\s+\S+|"""
    r"""://[^/\s]+@|(?:^|\s)(?:-u|--user|--password|--token)\s+""")


def console(raw, args, secrets):
    mode = args.get("mode", "errors")
    limit = args.get("lines", 60)
    start = args.get("line", 1)
    keyword = args.get("keyword", "").casefold()
    truncated = len(raw) > MAX_BYTES
    if truncated and mode == "tail":
        raise QueryError("日志超过 32 MiB，无法确认末尾，请在 Jenkins 查看控制台")
    recent = deque(maxlen=limit)
    selected = []
    hits = 0
    through = 0
    number = 0
    private = False
    for number, chunk in enumerate(io.BytesIO(raw), 1):
        text = ANSI.sub("", chunk[:16384].decode("utf-8", "replace")).rstrip("\r\n")
        if "-----BEGIN " in text and "PRIVATE KEY-----" in text:
            private = True
        if private or SENSITIVE.search(text):
            if "-----END " in text and "PRIVATE KEY-----" in text:
                private = False
            text = "[已遮盖敏感行]"
        else:
            for secret in secrets:
                if secret:
                    text = text.replace(secret, "****")
        if len(chunk) > 16384:
            text += "…[行过长]"
        item = (number, text)
        if mode == "errors":
            if (keyword in text.casefold() if keyword else ERROR.search(text)):
                hits += 1
                through = number + 5
                before = min(3, limit - len(selected) - 1)
                if before > 0:
                    previous = selected[-1][0] if selected else 0
                    selected.extend(row for row in list(recent)[-before:] if row[0] > previous)
            if number <= through and len(selected) < limit:
                selected.append(item)
        elif mode == "lines" and start <= number < start + limit:
            selected.append(item)
        recent.append(item)
    if mode == "tail" or (mode == "errors" and not hits and not keyword):
        selected = list(recent)[-limit:]
        mode = "prefixEnd" if truncated else "tail"
    output = []
    budget = 24000
    tail = mode in ("tail", "prefixEnd")
    for n, text in reversed(selected) if tail else selected:
        if budget <= 0:
            break
        width = min(budget, 1500)
        output.append(f"{n}: " + text[:width] + ("…" if len(text) > width else ""))
        budget -= len(output[-1])
    if tail:
        output.reverse()
    result = dict(mode=mode, scannedLines=number, scanTruncated=truncated, lines=output)
    if args.get("mode", "errors") == "errors":
        result["matches"] = hits
    if not tail and output and selected[len(output) - 1][0] < number:
        result["nextLine"] = selected[len(output) - 1][0] + 1
    return result
