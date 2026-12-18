#!/usr/bin/env python3
"""默认运行 stdio MCP 服务。使用 --cli 执行一次只读查询。"""

import argparse
import json
import re
import sys

from jenkins_client import CONFIG, Jenkins, QueryError, load_environment

FIELDS = {
    "environment": dict(type="string", description="本机配置的 Jenkins 站点名称"),
    "view": dict(type="string", description="顶层默认查询配置的 defaultView，传视图名可覆盖，如 dev01-api 或 all"),
    "folder": dict(type="string", description="文件夹路径或本站文件夹 URL，省略查顶层"),
    "job": dict(type="string", description="完整任务名如 Dev01/order 或本站任务、构建、控制台 URL"),
    "build": dict(type="string", description="构建号字符串，或 lastBuild、lastFailedBuild、lastSuccessfulBuild、lastCompletedBuild。未指定时取 URL 中的编号或 lastBuild"),
    "keyword": dict(type="string", description="忽略大小写的任务名或日志片段，按字面量匹配"),
    "start": dict(type="integer", minimum=0, maximum=1000000, default=0, description="列表起点，续查传 nextStart"),
    "limit": dict(type="integer", minimum=1, maximum=100, default=10, description="列表每页条数"),
    "mode": dict(type="string", enum=["errors", "tail", "lines"], default="errors",
                 description="errors 提取错误或关键词上下文，tail 看末尾，lines 按行号读取"),
    "line": dict(type="integer", minimum=1, maximum=100000000, description="日志起始行号，从 1 开始"),
    "lines": dict(type="integer", minimum=1, maximum=200, default=60, description="最多返回多少行日志"),
}

TOOLS = {
    "jobs": ("list_jenkins_jobs", "列出一层 Jenkins 任务和文件夹，可按关键词筛选", ("folder", "view", "keyword", "start", "limit")),
    "builds": ("list_jenkins_builds", "查询 Jenkins 任务近期构建、结果和耗时", ("job", "start", "limit")),
    "build": ("get_jenkins_build", "核对 Jenkins 构建编号、状态、Git 修订和测试计数", ("job", "build")),
    "log": ("get_jenkins_log", "只读查询构建控制台，返回脱敏后的错误上下文、尾部或指定行", ("job", "build", "mode", "keyword", "line", "lines")),
}


def schema(action):
    keys = ("environment",) + TOOLS[action][2]
    return dict(type="object", properties={k: FIELDS[k] for k in keys},
                required=["job"] if "job" in keys else [], additionalProperties=False)


def execute(action, arguments):
    spec = schema(action)
    fields = spec["properties"]
    if not isinstance(arguments, dict) or arguments.keys() - fields.keys():
        raise QueryError("请按工具参数表传参，连接地址和凭据仅从本机配置读取")
    if not set(spec["required"]).issubset(arguments):
        raise QueryError("请提供必填参数：" + "、".join(spec["required"]))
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
        if "enum" in field and value not in field["enum"]:
            raise QueryError(f"{key} 仅支持 " + "、".join(field["enum"]))
        args[key] = value
    name, config = load_environment(args.pop("environment", None), args.get("job", ""))
    try:
        return {"environment": name, **Jenkins(config).query(action, args)}
    except (TypeError, KeyError, AttributeError, IndexError):
        raise QueryError("无法解析 Jenkins 响应")


def dispatch(request):
    method = request["method"]
    if method == "initialize":
        return {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                "serverInfo": {"name": "jenkins-query", "version": "0.1.0"}}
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
    raise QueryError("未知 Jenkins 工具")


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
        reply["error"] = {"code": -32603, "message": "无法处理 Jenkins 请求"}
    return reply


def run_mcp_server():
    for line in sys.stdin.buffer:
        reply = handle_message(line)
        if reply is not None:
            sys.stdout.buffer.write(json.dumps(reply).encode() + b"\n")
            sys.stdout.buffer.flush()


def main():
    parser = argparse.ArgumentParser(description="Jenkins 只读查询。默认运行 MCP 服务。", epilog=f"配置文件 {CONFIG}")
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
