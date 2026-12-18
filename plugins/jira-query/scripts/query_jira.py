#!/usr/bin/env python3
"""默认运行 stdio MCP 服务。使用 --cli 执行一次只读查询。"""

import argparse
import json
import re
import sys

from jira_client import CONFIG, Jira, QueryError, load_environment

FIELDS = {
    "environment": dict(type="string", description="本机配置的 Jira 环境名称"),
    "issue": dict(type="string", description="工单编号如 DEMO-123、数字 ID 字符串或本站工单 URL"),
    "keyword": dict(type="string", description="工单全文关键词，或项目、字段的名称和标识片段"),
    "project": dict(type="string", description="按项目 Key 或数字 ID 查询，可配合 keyword"),
    "jql": dict(type="string", description="完整 JQL 表达式，不与 keyword 或 project 混用"),
    "customFields": dict(type="string", description="额外读取的自定义字段 ID，逗号分隔，例如 customfield_10001"),
    "start": dict(type="integer", minimum=0, maximum=2147483647, default=0, description="列表起点，续查传 nextStart"),
    "limit": dict(type="integer", minimum=1, maximum=100, default=10, description="列表每页条数"),
    "offset": dict(type="integer", minimum=0, maximum=2147483647, default=0, description="描述字符起点，续读传 nextOffset"),
    "maxChars": dict(type="integer", minimum=1, maximum=50000, default=16000, description="单次最多返回的描述字符数"),
}

TOOLS = {
    "search": ("search_jira", "按关键词、项目或 JQL 搜索 Jira 工单", ("keyword", "project", "jql", "customFields")),
    "issue": ("get_jira_issue", "读取工单详情、父子任务、关联工单和附件信息", ("issue", "customFields", "offset", "maxChars")),
    "projects": ("list_jira_projects", "列出当前用户可见的项目，可按项目名或 Key 筛选", ("keyword",)),
    "comments": ("list_jira_comments", "分页查询工单评论、作者与时间", ("issue",)),
    "changelog": ("get_jira_changelog", "查询状态和字段变更，partial 表示服务端历史不完整", ("issue",)),
    "fields": ("list_jira_fields", "查询字段名称、ID 和 JQL 别名", ("keyword",)),
    "remote-links": ("list_jira_remote_links", "查询工单关联的外部链接，包括 Confluence，不打开链接", ("issue",)),
    "myself": ("get_jira_myself", "核对当前 Jira 登录用户", ()),
}


def schema(action):
    keys = ("environment",) + TOOLS[action][2]
    if action not in ("myself", "issue"):
        keys += ("start", "limit")
    return dict(type="object", properties={k: FIELDS[k] for k in keys},
                required=["issue"] if "issue" in keys else [], additionalProperties=False)


def execute(action, arguments):
    spec = schema(action)
    fields = spec["properties"]
    if not isinstance(arguments, dict) or arguments.keys() - fields.keys():
        raise QueryError("请按工具参数表传参，连接地址和凭据仅从本机配置读取")
    if not set(spec["required"]).issubset(arguments):
        raise QueryError("请指定 issue")
    args = {}
    for key, value in arguments.items():
        field = fields[key]
        if field["type"] == "integer":
            if type(value) is not int or not field["minimum"] <= value <= field["maximum"]:
                raise QueryError(f"{key} 应为 {field['minimum']} 到 {field['maximum']} 之间的整数")
        elif not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
            raise QueryError(f"{key} 须为非空字符串且不能含控制字符")
        else:
            value = value.strip()
        args[key] = value
    name, config = load_environment(args.pop("environment", None))
    try:
        return {"environment": name, **Jira(config).query(action, args)}
    except (TypeError, KeyError, AttributeError, IndexError):
        raise QueryError("无法解析 Jira 响应")


def dispatch(request):
    method = request["method"]
    if method == "initialize":
        return {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "jira-query", "version": "0.1.0"}}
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
    raise QueryError("未知 Jira 工具")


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
        reply["error"] = {"code": -32603, "message": "无法处理 Jira 请求"}
    return reply


def run_mcp_server():
    for line in sys.stdin.buffer:
        reply = handle_message(line)
        if reply is not None:
            sys.stdout.buffer.write(json.dumps(reply).encode() + b"\n")
            sys.stdout.buffer.flush()


def main():
    parser = argparse.ArgumentParser(description="Jira 只读查询。默认运行 MCP 服务。", epilog=f"配置文件 {CONFIG}")
    parser.add_argument("--cli", action="store_true", help="执行一次查询，以 JSON 输出")
    commands = parser.add_subparsers(dest="action")
    for action, (_, description, _) in TOOLS.items():
        cmd = commands.add_parser(action, help=description, argument_default=argparse.SUPPRESS)
        spec = schema(action)
        for key, field in spec["properties"].items():
            flag = "--" + re.sub(r"[A-Z]", lambda m: "-" + m[0].lower(), key)
            cmd.add_argument(flag, dest=key, type=int if field["type"] == "integer" else str,
                             required=key in spec["required"], help=field["description"])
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
