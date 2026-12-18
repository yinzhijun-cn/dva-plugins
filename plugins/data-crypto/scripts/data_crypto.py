#!/usr/bin/env python3
"""数据加解密脚本

默认以 MCP Server 模式运行
传入 --cli 时，以命令行模式执行一次性加解密
"""

from __future__ import annotations

import argparse
import binascii
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional


SERVER_NAME = "data-crypto"
SERVER_VERSION = "0.2.0"
TOOL_ENCRYPT_NAME = "encrypt_data"
TOOL_DECRYPT_NAME = "decrypt_data"
TOOL_LIST_ENVIRONMENTS_NAME = "list_crypto_environments"
DATA_DIR = Path(os.environ.get("PLUGIN_DATA", Path(__file__).resolve().parent.parent))
ENVIRONMENTS_FILE_PATH = DATA_DIR / "configs" / "environments.json"
DEFAULT_ALGORITHM = "aes-128-cbc"
HEX_PATTERN = re.compile(r"^(?:0x)?[0-9a-fA-F]+$")
ENVIRONMENT_VARIABLE_NAME_PATTERN = re.compile(r"^[A-Z_][A-Z0-9_]*$")


def parse_args() -> argparse.Namespace:
    """解析命令行参数"""
    parser = argparse.ArgumentParser(description="按环境执行数据加解密")
    parser.add_argument("--cli", action="store_true", help="以命令行模式运行")
    parser.add_argument("--list-environments", action="store_true", help="列出已配置环境")
    parser.add_argument("--environment", help="环境名称，默认读取 DATA_CRYPTO_DEFAULT_ENVIRONMENT")
    parser.add_argument("--encrypt", help="待加密明文")
    parser.add_argument("--decrypt", help="待解密十六进制密文")
    parser.add_argument("--raw", action="store_true", help="输出 JSON 原始结果")
    return parser.parse_args()


def main() -> int:
    """程序入口"""
    args = parse_args()
    if args.cli:
        return run_cli(args)
    return run_mcp_server()


def run_cli(args: argparse.Namespace) -> int:
    """执行命令行加解密"""
    try:
        if args.list_environments:
            print(render_environments(list_environment_summaries()))
            return 0

        if bool(args.encrypt) == bool(args.decrypt):
            print("错误：必须且只能指定 --encrypt 或 --decrypt", file=sys.stderr)
            return 2

        if args.encrypt is not None:
            result = encrypt_data(args.environment, args.encrypt)
        else:
            result = decrypt_data(args.environment, args.decrypt)

        if args.raw:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(result["result"])
        return 0
    except RuntimeError as error:
        print(f"错误：{error}", file=sys.stderr)
        return 1


def run_mcp_server() -> int:
    """以 MCP 协议循环处理请求"""
    while True:
        message = read_mcp_message()
        if message is None:
            return 0

        method = message.get("method")
        request_id = message.get("id")

        if method == "initialize":
            write_mcp_message(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                }
            )
            continue

        if method == "notifications/initialized":
            continue

        if method == "tools/list":
            write_mcp_message(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "tools": [
                            build_encrypt_tool_definition(),
                            build_decrypt_tool_definition(),
                            build_list_environments_tool_definition(),
                        ]
                    },
                }
            )
            continue

        if method == "tools/call":
            write_mcp_message(handle_tool_call(message))
            continue

        if request_id is not None:
            write_mcp_message(build_error_response(request_id, -32601, f"不支持的方法: {method}"))


def build_encrypt_tool_definition() -> Dict[str, object]:
    """构建加密工具定义"""
    return {
        "name": TOOL_ENCRYPT_NAME,
        "description": "按环境将明文加密为大写十六进制密文",
        "inputSchema": {
            "type": "object",
            "properties": {
                "environment": {
                    "type": "string",
                    "description": "环境名称，默认读取 DATA_CRYPTO_DEFAULT_ENVIRONMENT",
                },
                "plaintext": {
                    "type": "string",
                    "description": "待加密明文",
                },
            },
            "required": ["plaintext"],
        },
    }


def build_decrypt_tool_definition() -> Dict[str, object]:
    """构建解密工具定义"""
    return {
        "name": TOOL_DECRYPT_NAME,
        "description": "按环境将十六进制密文解密为明文",
        "inputSchema": {
            "type": "object",
            "properties": {
                "environment": {
                    "type": "string",
                    "description": "环境名称，默认读取 DATA_CRYPTO_DEFAULT_ENVIRONMENT",
                },
                "ciphertextHex": {
                    "type": "string",
                    "description": "待解密十六进制密文，支持 0x 前缀",
                },
            },
            "required": ["ciphertextHex"],
        },
    }


def build_list_environments_tool_definition() -> Dict[str, object]:
    """构建环境列表工具定义"""
    return {
        "name": TOOL_LIST_ENVIRONMENTS_NAME,
        "description": "列出已配置的数据加解密环境",
        "inputSchema": {"type": "object", "properties": {}},
    }


def handle_tool_call(message: Dict[str, object]) -> Dict[str, object]:
    """处理 MCP 工具调用"""
    request_id = message.get("id")
    params = message.get("params", {})
    if not isinstance(params, dict):
        return build_tool_error_response(request_id, "工具参数必须是对象")

    tool_name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(arguments, dict):
        arguments = {}

    try:
        if tool_name == TOOL_LIST_ENVIRONMENTS_NAME:
            text = render_environments(list_environment_summaries())
            return build_tool_text_response(request_id, text)

        if tool_name == TOOL_ENCRYPT_NAME:
            plaintext = trim_to_none(arguments.get("plaintext"))
            if plaintext is None:
                return build_tool_error_response(request_id, "缺少 plaintext 参数")
            result = encrypt_data(trim_to_none(arguments.get("environment")), plaintext)
            return build_tool_text_response(request_id, result["result"])

        if tool_name == TOOL_DECRYPT_NAME:
            ciphertext_hex = trim_to_none(arguments.get("ciphertextHex"))
            if not ciphertext_hex:
                return build_tool_error_response(request_id, "缺少 ciphertextHex 参数")
            result = decrypt_data(trim_to_none(arguments.get("environment")), ciphertext_hex)
            return build_tool_text_response(request_id, result["result"])

        return build_tool_error_response(request_id, f"未知工具：{tool_name}")
    except RuntimeError as error:
        return build_tool_error_response(request_id, str(error))


def encrypt_data(environment: Optional[str], plaintext: str) -> Dict[str, str]:
    """加密明文"""
    env_name, env_config = resolve_environment(environment)
    key_bytes, iv_bytes, encoding = resolve_crypto_material(env_name, env_config)
    cipher_bytes = run_openssl(input_bytes=plaintext.encode(encoding), key_bytes=key_bytes, iv_bytes=iv_bytes, decrypt=False)
    return {"environment": env_name, "operation": "encrypt", "result": cipher_bytes.hex().upper()}


def decrypt_data(environment: Optional[str], ciphertext_hex: str) -> Dict[str, str]:
    """解密十六进制密文"""
    env_name, env_config = resolve_environment(environment)
    key_bytes, iv_bytes, encoding = resolve_crypto_material(env_name, env_config)
    cipher_bytes = parse_ciphertext_hex(ciphertext_hex)
    plaintext_bytes = run_openssl(input_bytes=cipher_bytes, key_bytes=key_bytes, iv_bytes=iv_bytes, decrypt=True)
    return {"environment": env_name, "operation": "decrypt", "result": plaintext_bytes.decode(encoding)}


def run_openssl(input_bytes: bytes, key_bytes: bytes, iv_bytes: bytes, decrypt: bool) -> bytes:
    """调用 openssl 执行 AES-128-CBC，保持与 MySQL 示例一致的 PKCS#7 padding"""
    command = [
        "openssl",
        "enc",
        "-aes-128-cbc",
        "-K",
        key_bytes.hex(),
        "-iv",
        iv_bytes.hex(),
        "-nosalt",
    ]
    if decrypt:
        command.append("-d")

    completed = subprocess.run(command, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"openssl 执行失败：{stderr or completed.returncode}")
    return completed.stdout


def parse_ciphertext_hex(ciphertext_hex: str) -> bytes:
    """解析十六进制密文"""
    normalized_hex = ciphertext_hex.strip()
    if normalized_hex.lower().startswith("0x"):
        normalized_hex = normalized_hex[2:]

    if not normalized_hex or len(normalized_hex) % 2 != 0 or not HEX_PATTERN.match(normalized_hex):
        raise RuntimeError("密文必须是偶数长度的十六进制字符串")

    try:
        return binascii.unhexlify(normalized_hex)
    except binascii.Error as error:
        raise RuntimeError(f"密文十六进制解析失败：{error}") from error


def resolve_environment(environment: Optional[str]) -> tuple[str, Dict[str, str]]:
    """解析目标环境"""
    config = read_environments_config()
    environments = config.get("environments")
    if not isinstance(environments, dict) or not environments:
        raise RuntimeError(f"配置文件缺少 environments：{ENVIRONMENTS_FILE_PATH}")

    env_name = trim_to_none(environment) or trim_to_none(os.getenv("DATA_CRYPTO_DEFAULT_ENVIRONMENT")) or trim_to_none(config.get("defaultEnvironment"))
    if not env_name:
        raise RuntimeError("缺少环境名称，请传 environment 或配置 DATA_CRYPTO_DEFAULT_ENVIRONMENT")

    env_config = environments.get(env_name)
    if not isinstance(env_config, dict):
        raise RuntimeError(f"未找到数据加解密环境：{env_name}")

    algorithm = trim_to_none(env_config.get("algorithm")) or DEFAULT_ALGORITHM
    if algorithm != DEFAULT_ALGORITHM:
        raise RuntimeError(f"当前仅支持 {DEFAULT_ALGORITHM}，不支持：{algorithm}")

    return env_name, env_config


def resolve_crypto_material(env_name: str, env_config: Dict[str, str]) -> tuple[bytes, bytes, str]:
    """读取环境对应的 key/IV"""
    encoding = trim_to_none(env_config.get("encoding")) or "utf-8"
    key = read_secret_value(env_name, env_config, "key")
    iv = read_secret_value(env_name, env_config, "iv")

    try:
        key_bytes = key.encode(encoding)
        iv_bytes = iv.encode(encoding)
    except LookupError as error:
        raise RuntimeError(f"不支持的字符集：{encoding}") from error

    if len(key_bytes) != 16:
        raise RuntimeError(f"环境 {env_name} 的 key 按 {encoding} 编码后必须是 16 字节，当前为 {len(key_bytes)} 字节")
    if len(iv_bytes) != 16:
        raise RuntimeError(f"环境 {env_name} 的 iv 按 {encoding} 编码后必须是 16 字节，当前为 {len(iv_bytes)} 字节")

    return key_bytes, iv_bytes, encoding


def read_secret_value(env_name: str, env_config: Dict[str, str], name: str) -> str:
    """读取敏感值，优先支持直接值，其次支持环境变量名"""
    direct_value = trim_to_none(env_config.get(name))
    if direct_value:
        return direct_value

    env_key_name = f"{name}Env"
    env_var = trim_to_none(env_config.get(env_key_name))
    if not env_var:
        raise RuntimeError(f"环境 {env_name} 缺少 {name} 或 {env_key_name} 配置")

    value = trim_to_none(os.getenv(env_var))
    if value:
        return value

    # 兼容早期配置：如果 keyEnv/ivEnv 里放的是直接值，而不是环境变量名，则按直接值处理
    if not ENVIRONMENT_VARIABLE_NAME_PATTERN.match(env_var):
        return env_var

    if not value:
        raise RuntimeError(f"环境变量 {env_var} 未配置")
    return value


def list_environment_summaries() -> list[Dict[str, str]]:
    """列出环境摘要，不输出敏感值"""
    config = read_environments_config()
    environments = config.get("environments", {})
    if not isinstance(environments, dict):
        return []

    summaries = []
    default_environment = trim_to_none(config.get("defaultEnvironment"))
    for env_name, env_config in environments.items():
        if not isinstance(env_config, dict):
            continue
        summaries.append(
            {
                "environment": env_name,
                "default": "是" if env_name == default_environment else "否",
                "algorithm": trim_to_none(env_config.get("algorithm")) or DEFAULT_ALGORITHM,
                "keySource": describe_secret_source(env_config, "key"),
                "ivSource": describe_secret_source(env_config, "iv"),
            }
        )
    return summaries


def render_environments(rows: list[Dict[str, str]]) -> str:
    """渲染环境列表"""
    if not rows:
        return "未配置数据加解密环境"

    lines = ["| 环境 | 默认 | 算法 | Key 配置 | IV 配置 |", "| --- | --- | --- | --- | --- |"]
    for row in rows:
        lines.append(
            f"| {row['environment']} | {row['default']} | {row['algorithm']} | {row['keySource']} | {row['ivSource']} |"
        )
    return "\n".join(lines)


def describe_secret_source(env_config: Dict[str, str], name: str) -> str:
    """描述敏感值来源，不输出具体值"""
    if trim_to_none(env_config.get(name)):
        return "直接值"

    env_var = trim_to_none(env_config.get(f"{name}Env"))
    if not env_var:
        return "未配置"

    if ENVIRONMENT_VARIABLE_NAME_PATTERN.match(env_var):
        return "环境变量"

    return "直接值"


def read_environments_config() -> Dict[str, object]:
    """读取环境配置"""
    if not ENVIRONMENTS_FILE_PATH.exists():
        raise RuntimeError(f"配置文件不存在：{ENVIRONMENTS_FILE_PATH}")
    with ENVIRONMENTS_FILE_PATH.open("r", encoding="utf-8") as file:
        try:
            return json.load(file)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"配置文件不是合法 JSON：{error}") from error


def read_mcp_message() -> Optional[Dict[str, object]]:
    """MCP stdio 的每行都是一条完整的 JSON-RPC 消息。"""
    line = sys.stdin.buffer.readline()
    if not line:
        return None
    return json.loads(line)


def write_mcp_message(message: Dict[str, object]) -> None:
    payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(payload + b"\n")
    sys.stdout.buffer.flush()


def build_tool_text_response(request_id: object, text: str) -> Dict[str, object]:
    """构建 MCP 文本响应"""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "content": [{"type": "text", "text": text}],
            "isError": False,
        },
    }


def build_tool_error_response(request_id: object, message: str) -> Dict[str, object]:
    """构建 MCP 工具错误响应"""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "content": [{"type": "text", "text": message}],
            "isError": True,
        },
    }


def build_error_response(request_id: object, code: int, message: str) -> Dict[str, object]:
    """构建 MCP 协议错误响应"""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def trim_to_none(value: object) -> Optional[str]:
    """清理字符串参数"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


if __name__ == "__main__":
    sys.exit(main())
