#!/usr/bin/env python3
"""默认运行 stdio MCP 服务。使用 --cli 执行一次只读查询。"""

import argparse
import json
import re
import sys

from confluence_client import CONFIG, Confluence, QueryError, load_environment

FIELDS = {
    "environment": dict(type="string", description="本机配置的环境名称"),
    "page": dict(type="string", description="页面 ID（字符串）或当前站点页面 URL"),
    "keyword": dict(type="string", description="页面全文关键词，可配合 spaceKey"),
    "spaceKey": dict(type="string", description="空间标识，例如 DEV"),
    "cql": dict(type="string", description="完整 CQL 表达式，不与 keyword 或 spaceKey 混用"),
    "start": dict(type="integer", minimum=0, maximum=2147483647, default=0, description="列表起点，续查传 nextStart"),
    "limit": dict(type="integer", minimum=1, maximum=100, default=10, description="列表每页条数"),
    "format": dict(type="string", enum=["markdown", "view", "storage"], default="markdown",
                   description="正文格式，默认 Markdown，也可取 view HTML 或 storage 源文"),
    "offset": dict(type="integer", minimum=0, maximum=2147483647, default=0, description="正文字符起点，续读传 nextOffset"),
    "maxChars": dict(type="integer", minimum=1, maximum=50000, default=16000, description="单次最多返回的正文字符数"),
}

TOOLS = {
    "search": ("search_confluence", "全文检索页面，传 keyword 或完整 cql 二选一", ("keyword", "spaceKey", "cql")),
    "page": ("get_confluence_page", "读取页面正文、版本和上级目录", ("page", "format", "offset", "maxChars")),
    "children": ("list_confluence_children", "列出页面的直接子页面", ("page",)),
    "spaces": ("list_confluence_spaces", "列出可见空间，可按 spaceKey 过滤", ("spaceKey",)),
    "attachments": ("list_confluence_attachments", "列出页面附件元数据和下载链接，不下载文件", ("page",)),
}


def schema(action):
    keys = ("environment",) + TOOLS[action][2]
    if action != "page":
        keys += ("start", "limit")
    return dict(type="object", properties={k: FIELDS[k] for k in keys},
                required=["page"] if "page" in keys else [], additionalProperties=False)


def execute(action, arguments):
    spec = schema(action)
    fields = spec["properties"]
    if not isinstance(arguments, dict) or arguments.keys() - fields.keys():
        raise QueryError("请按工具参数表传参，连接地址和凭据仅从本机配置读取")
    if not set(spec["required"]).issubset(arguments):
        raise QueryError("请指定 page")
    args = {}
    for key, value in arguments.items():
        field = fields[key]
        if field["type"] == "integer":
            if type(value) is not int or not field["minimum"] <= value <= field["maximum"]:
                raise QueryError(f"{key} 应为 {field['minimum']} 到 {field['maximum']} 之间的整数")
        elif not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise QueryError(f"{key} 不能为空")
        else:
            value = value.strip()
            if "enum" in field and value not in field["enum"]:
                raise QueryError(f"{key} 必须是 {', '.join(field['enum'])}")
        args[key] = value
    name, config = load_environment(args.pop("environment", None))
    try:
        return {"environment": name, **Confluence(config).query(action, args)}
    except (TypeError, KeyError, AttributeError, IndexError):
        raise QueryError("无法解析 Confluence 响应")


def dispatch(request):
    method = request["method"]
    if method == "initialize":
        return {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "confluence-query", "version": "0.1.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [
            dict(name=name, description=description, inputSchema=schema(action),
                 annotations={"readOnlyHint": True})
            for action, (name, description, _) in TOOLS.items()
        ]}
    if method != "tools/call":
        raise LookupError
    params = request.get("params")
    if not isinstance(params, dict):
        raise QueryError("请提供工具名称及参数")
    for action, (name, _, _) in TOOLS.items():
        if params.get("name") == name:
            result = execute(action, params.get("arguments", {}))
            return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
    raise QueryError("未知 Confluence 工具")


def handle_message(line):
    reply = {"jsonrpc": "2.0", "id": None}
    try:
        request = json.loads(line)
    except ValueError:
        return dict(reply, error={"code": -32700, "message": "无效 JSON"})
    if not isinstance(request, dict) or not isinstance(request.get("method"), str):
        return dict(reply, error={"code": -32600, "message": "无效 JSON-RPC 请求"})
    if "id" not in request:
        return None
    reply["id"] = request["id"]
    try:
        reply["result"] = dispatch(request)
    except LookupError:
        reply["error"] = {"code": -32601, "message": "不支持的方法"}
    except QueryError as exc:
        reply["result"] = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    except Exception:
        # 不回显认证信息、服务端错误页或异常堆栈，下一条请求仍可继续。
        reply["error"] = {"code": -32603, "message": "无法处理 Confluence 请求"}
    return reply


def run_mcp_server():
    for line in sys.stdin.buffer:
        reply = handle_message(line)
        if reply is not None:
            sys.stdout.buffer.write(json.dumps(reply).encode() + b"\n")
            sys.stdout.buffer.flush()


def main():
    parser = argparse.ArgumentParser(description="Confluence 只读查询。默认运行 MCP 服务。", epilog=f"配置文件 {CONFIG}")
    parser.add_argument("--cli", action="store_true", help="执行一次查询，以 JSON 输出")
    commands = parser.add_subparsers(dest="action")
    for action, (_, description, _) in TOOLS.items():
        cmd = commands.add_parser(action, help=description, argument_default=argparse.SUPPRESS)
        spec = schema(action)
        for key, field in spec["properties"].items():
            flag = "--" + re.sub(r"[A-Z]", lambda m: "-" + m[0].lower(), key)
            cmd.add_argument(flag, dest=key, type=int if field["type"] == "integer" else str,
                             required=key in spec["required"], choices=field.get("enum"), help=field["description"])
    args = vars(parser.parse_args())
    cli, action = args.pop("cli"), args.pop("action")
    if not cli and not action:
        return run_mcp_server()
    if not cli or not action:
        parser.error("请使用 --cli 和一个查询命令")
    try:
        print(json.dumps(execute(action, args), indent=2, ensure_ascii=False))
    except QueryError as exc:
        parser.exit(1, f"查询失败：{exc}\n")


if __name__ == "__main__":
    main()
