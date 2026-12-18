"""Jenkins HTTP 请求格式。只接受配置站点下的路径，不读取本机文件。"""

import base64
import json
import re
import secrets
from urllib.parse import quote, unquote, urlencode

METHODS = ["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"]
READ = {"GET", "HEAD", "OPTIONS"}
MAX_BYTES = 32 * 1024 * 1024


class QueryError(ValueError):
    """可安全返回给 CLI 和 MCP 调用方的诊断。"""


def endpoint(path, query):
    if not path.startswith("/") or path.startswith("//") or re.search(r"[?#]|%(?![\da-fA-F]{2})", path):
        raise QueryError("path 应为站内路径，如 /api/json。查询参数请用 query")
    # 拒绝多重编码的目录穿越，保留 Jenkins 多分支任务中的 %252F。
    value = path
    for _ in range(6):
        if (value.startswith("//") or re.search(r"[\\;\x00-\x1f\x7f]", value)
                or any(part in (".", "..") for part in value.split("/"))):
            raise QueryError("无效 Jenkins 路径")
        decoded = unquote(value)
        if value == decoded:
            break
        value = decoded
    else:
        raise QueryError("路径编码层数过多")
    path = quote(path, safe="/%:@!$&'()*+,=-._~")
    return path + ("?" + urlencode(pairs(query)) if query else "")


def pairs(values):
    fields = []
    for key, value in values.items():
        for item in value if isinstance(value, list) else [value]:
            if not isinstance(item, (str, int, float)):
                raise QueryError("查询、表单参数应为字符串、数字、布尔值或对应数组")
            fields.append((key, str(item).lower() if isinstance(item, bool) else str(item)))
    return fields


def decode(value):
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, TypeError):
        raise QueryError("请提供有效的 Base64 内容")


def multipart(form, files):
    boundary = secrets.token_hex(24)
    parts = []
    for field, value in pairs(form):
        if re.search(r'["\\\x00-\x1f]', field):
            raise QueryError("无效表单字段名")
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n'.encode())
    for field, file in files.items():
        if (not field or not isinstance(file, dict) or set(file) != {"filename", "base64"}
                or not isinstance(file["filename"], str)
                or not file["filename"] or re.search(r'["/\\\x00-\x1f]', field + file["filename"])):
            raise QueryError("请提供有效的文件参数名和 filename")
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
                      f'filename="{file["filename"]}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode())
        parts.extend([decode(file.get("base64")), b"\r\n"])
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), "multipart/form-data; boundary=" + boundary


def payload(args):
    headers = {}
    for key, value in args.get("headers", {}).items():
        name = key.lower()
        if (not re.fullmatch(r"[a-z0-9-]+", name) or not isinstance(value, str)
                or not re.fullmatch(r"[ -~]*", value)
                or name.startswith(("proxy-", "x-forwarded-", "x-original-", "x-rewrite-"))
                or name in {"authorization", "cookie", "host", "content-length", "transfer-encoding",
                            "connection", "upgrade", "te", "trailer", "expect", "forwarded", "jenkins-crumb",
                            "x-http-method-override", "x-method-override", "x-http-method"}):
            raise QueryError("无效或保留的请求头，认证和连接信息由客户端管理")
        headers[name] = value

    bodies = sum(key in args for key in ("body", "bodyBase64", "jsonBody"))
    if bodies + int("form" in args or "files" in args) > 1:
        raise QueryError("请选择一种请求体格式，files 可与 form 联用")
    if "files" in args:
        data, mime = multipart(args.get("form", {}), args["files"])
        headers["content-type"] = mime
    elif "form" in args:
        data, mime = urlencode(pairs(args["form"])).encode(), "application/x-www-form-urlencoded"
    elif "jsonBody" in args:
        data, mime = json.dumps(args["jsonBody"], ensure_ascii=False).encode(), "application/json"
    elif "bodyBase64" in args:
        data, mime = decode(args["bodyBase64"]), "application/octet-stream"
    elif "body" in args:
        data, mime = args["body"].encode(), "text/plain; charset=utf-8"
    else:
        return headers, None
    if len(data) > MAX_BYTES:
        raise QueryError("请求体超过 32 MiB")
    headers.setdefault("content-type", mime)
    return headers, data


def result(status, headers, raw, limit, encoding):
    mime = headers.get_content_type()
    meta = {k.lower(): v for k, v in headers.items() if k.lower() in {
        "location", "content-type", "content-length", "content-range", "content-disposition",
        "x-jenkins", "x-text-size", "x-more-data", "retry-after", "etag", "last-modified", "allow"}}
    response = dict(status=status, headers=meta, truncated=len(raw) > limit)
    location = meta.get("location", "")
    match = re.search(r"/queue/item/([0-9]+)/?$", location)
    if match:
        response["queueId"] = int(match[1])
    parse_json = encoding == "auto" and mime.endswith("json")
    if encoding == "auto":
        text = mime.startswith("text/") or mime.endswith(("json", "xml", "javascript", "yaml"))
        encoding = "text" if text else "base64"
    raw = raw[:limit]
    if encoding == "base64":
        response["bodyBase64"] = base64.b64encode(raw).decode()
    else:
        try:
            response["body"] = raw.decode(headers.get_content_charset() or "utf-8", "replace")
        except (LookupError, UnicodeError):
            response["body"] = raw.decode("utf-8", "replace")
        if parse_json and not response["truncated"] and raw:
            try:
                response["body"] = json.loads(response["body"])
            except ValueError:
                pass
    return response
