---
name: data-crypto
description: 数据加解密。适用于按环境执行与 MySQL AES_ENCRYPT/AES_DECRYPT 示例等效的 AES-128-CBC 加密、解密和环境配置检查
metadata:
  short-description: 数据加解密
---

# 数据加解密

## 适用场景

- 将明文加密为 MySQL `HEX(AES_ENCRYPT(...))` 风格的大写十六进制密文
- 将十六进制密文解密为明文
- 按 `dev`、`prod` 等环境使用不同 key 和 IV
- 检查当前插件支持哪些加解密环境

## 调用方式

用 `encrypt_data` 加密，用 `decrypt_data` 解密，用 `list_crypto_environments` 查看可用环境。

命令行示例从插件根目录执行。与 MCP 共用配置时，先将 `PLUGIN_DATA` 设为该插件的数据目录。单独运行脚本且未设置该变量时，脚本使用插件根目录。

## 前置条件

- 已在 `$PLUGIN_DATA/configs/environments.json` 中配置环境名称、算法和环境变量名
- 推荐通过环境变量提供 key/IV；也兼容本地私有配置文件中的直接值
- 环境列表只展示配置来源，不输出具体 key/IV
- 当前实现使用 `openssl enc -aes-128-cbc`，key 和 IV 按配置的字符集编码为字节
- `aes-128-cbc` 要求 key 和 IV 都是 16 字节

## 命令示例

列出环境：

```bash
python3 ./scripts/data_crypto.py --cli --list-environments
```

加密：

```bash
python3 ./scripts/data_crypto.py \
  --cli \
  --environment dev \
  --encrypt "PLAINTEXT"
```

解密：

```bash
python3 ./scripts/data_crypto.py \
  --cli \
  --environment dev \
  --decrypt "CIPHERTEXT_HEX"
```

## 输出要求

- 加密结果输出大写十六进制字符串
- 解密结果输出明文字符串
- 如果 key/IV 环境变量缺失，直接说明缺少哪个环境变量
