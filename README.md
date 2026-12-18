# dva-plugins

这个仓库提供六个 [Agent Plugins 1.0](https://agent-plugins.org/specification) 插件。每个插件都包含一个 Skill 和一个通过标准输入输出通信的 Python MCP 服务，也支持单独从命令行运行。

| 插件 | 用途 | MCP 工具 |
| --- | --- | --- |
| [ELK 日志](plugins/elk/skills/elk/SKILL.md) | 按服务、关键字、traceId 和时间范围查询 Elasticsearch，支持 Kibana 代理 | `query_elk_logs` |
| [MySQL 数据库](plugins/mysql/skills/mysql/SKILL.md) | 查看环境、查询数据和表结构，示例配置默认只读 | `list_mysql_environments`、`query_mysql` |
| [数据加解密](plugins/data-crypto/skills/data-crypto/SKILL.md) | 按环境执行 AES-128-CBC 加解密 | `encrypt_data`、`decrypt_data`、`list_crypto_environments` |
| [Confluence 文档](plugins/confluence/skills/confluence/SKILL.md) | 搜索私有 Confluence、读取文档、列出空间、子页面和附件 | `search_confluence`、`get_confluence_page`、`list_confluence_children`、`list_confluence_spaces`、`list_confluence_attachments` |
| [Jira 工单](plugins/jira/skills/jira/SKILL.md) | 搜索私有 Jira，读取工单、评论、变更历史、项目、字段和关联链接 | `search_jira`、`get_jira_issue`、`list_jira_projects`、`list_jira_comments`、`get_jira_changelog`、`list_jira_fields`、`list_jira_remote_links`、`get_jira_myself` |
| [Jenkins](plugins/jenkins/skills/jenkins/SKILL.md) | 调用核心和插件 HTTP API，管理任务、构建、队列、配置与制品，分析日志 | `list_jenkins_jobs`、`list_jenkins_builds`、`get_jenkins_build`、`get_jenkins_log`、`trigger_jenkins_build`、`get_jenkins_queue`、`cancel_jenkins_queue`、`stop_jenkins_build`、`jenkins_request` |

## 安装

需要支持 Agent Plugins 1.0 的 Codex 和 Python 3。MySQL 查询还需要在运行插件的 Python 环境中安装 PyMySQL。数据加解密需要 OpenSSL。

```bash
python3 -m pip install PyMySQL
codex plugin marketplace add yinzhijun-cn/dva-plugins
codex plugin add elk@dva-plugins
codex plugin add mysql@dva-plugins
codex plugin add data-crypto@dva-plugins
codex plugin add confluence@dva-plugins
codex plugin add jira@dva-plugins
codex plugin add jenkins@dva-plugins
```

可按需安装插件及对应依赖。已注册 GitHub 市场的用户可先执行 `codex plugin marketplace upgrade dva-plugins`，再安装新插件。市场名为 `dva-plugins`。本地开发时，可在仓库根目录使用 `codex plugin marketplace add "$PWD"` 注册本地源码。

## 配置

Codex 为每个插件分配独立的 `PLUGIN_DATA` 目录。用以下命令查看各自的数据目录。

```bash
codex mcp list --json | python3 -c '
import json, sys
for server in json.load(sys.stdin):
    if server["name"] in {"elk", "mysql", "data-crypto", "confluence", "jira", "jenkins"}:
        env = server["transport"].get("env") or {}
        print(server["name"], env.get("PLUGIN_DATA") or "请检查同名 MCP 注册")
'
```

在各自的数据目录中创建 `configs/`，把对应的示例另存为 `configs/environments.json` 并填写本机连接信息。

- [ELK 示例](plugins/elk/configs/environments.example.json) 包含服务地址、访问模式、索引模式和超时时间。
- [MySQL 示例](plugins/mysql/configs/environments.example.json) 包含主机、端口、账号和默认数据库。建议使用只读数据库账号，并保持 `allowWrite` 为 `false`。
- [加解密示例](plugins/data-crypto/configs/environments.example.json) 默认使用 `dev`。请为 MCP 进程设置示例中指定的密钥和 IV 环境变量，二者按 UTF-8 编码后各为 16 字节。仅用于兼容已有固定 IV 的数据，避免用于新数据保护。
- [Confluence 示例](plugins/confluence/configs/environments.example.json) 使用 Python 标准库，通过 [Confluence Server 7.0.1 REST API](https://docs.atlassian.com/ConfluenceServer/rest/7.0.1/) 只读查询。将 `baseUrl` 设为站点地址（含部署前缀），配置用户名和密码环境变量，优先使用 HTTPS。7.0.1 支持 Basic 或会话 Cookie，[PAT 从 7.9 起可用](https://confluence.atlassian.com/enterprise/using-personal-access-tokens-1026032365.html)。参见[认证、翻页和 CLI 示例](plugins/confluence/skills/confluence/SKILL.md)。
- [Jira 示例](plugins/jira/configs/environments.example.json) 使用 Python 标准库，以 GET 方式调用 [Jira Server REST API v2](https://docs.atlassian.com/software/jira/docs/api/REST/8.0.0/)，已在 Jira Server 8.0.0 验证。填写 Jira 自己的站点地址（含部署前缀）与认证信息。可通过 `get_jira_myself` 核对身份。参见[认证、JQL 和 CLI 示例](plugins/jira/skills/jira/SKILL.md)。
- [Jenkins 示例](plugins/jenkins/configs/environments.example.json) 使用 Python 标准库调用 [Remote Access API](https://www.jenkins.io/doc/book/using/remote-access-api/)，已在 Jenkins 2.554 验证。推荐 HTTPS、用户名和 API Token。匿名站点可配置 `"authType": "anonymous"`。多个环境共用站点时可分别设置 `defaultView`。从 0.2.0 开始，工具可使用当前身份实际执行写操作。只需查询时请使用只读账号。参见[接口用法、管理操作与 CLI 示例](plugins/jenkins/skills/jenkins/SKILL.md)。

ELK 和 MySQL 默认使用 `dev01`。生产查询需显式指定环境。真实配置文件可能含明文密码，请限制文件读取权限，避免提交连接信息、令牌或查询结果。

## 从旧插件名迁移

五个插件的 ID 和 MCP 服务名已改为 `elk`、`mysql`、`confluence`、`jira`、`jenkins`。工具名和环境变量不变。`data-crypto` 无需迁移。

1. 升级前运行 `codex mcp list --json`，在本机记下各旧服务的 `PLUGIN_DATA` 目录，备份各自的 `configs/environments.json`。早期版本的配置可能位于插件目录中。请勿分享包含凭据的输出。
2. 更新市场并按上面的安装命令添加所需插件。用配置章节的命令找到新目录，将旧配置按服务分别复制到对应的新目录，避免覆盖已有配置。
3. 更新自定义 Skill 和 MCP 引用，确认新服务能读取配置后，使用 `codex plugin remove 旧插件ID@dva-plugins` 卸载旧插件，重新加载 Codex。若曾手动注册同名 MCP 服务，请先处理重复注册。

## 本地开发

市场清单位于 `.agents/plugins/marketplace.json`。每个插件根目录下的 `plugin.json` 定义插件元数据，`mcp.json` 指向 `scripts/` 中的服务入口，`skills/` 保存使用说明。

CLI 读取 `PLUGIN_DATA` 指定的配置目录。未设置时，它从对应插件根目录下的 `configs/` 读取配置。以下命令可在仓库根目录检查入口，无需连接数据库或日志服务。

```bash
python3 plugins/mysql/scripts/query_mysql.py --cli --help
python3 plugins/elk/scripts/query_elk_logs.py --cli --help
python3 plugins/data-crypto/scripts/data_crypto.py --cli --help
python3 plugins/confluence/scripts/query_confluence.py --cli --help
python3 plugins/jira/scripts/query_jira.py --cli --help
python3 plugins/jenkins/scripts/query_jenkins.py --cli --help
```
