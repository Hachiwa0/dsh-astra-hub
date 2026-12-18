# DSH Astra Hub

在 DeepSeek Harness 的同一个 Web 会话里选择 Codex CLI 或 Claude Code，沿用聊天、工具卡片和轨迹。CLI 负责调用模型与工具；插件负责会话转换、权限衔接和显示，不会把外部调用再交给 DSH 执行一次。

**Community plugin · Linux / WSL2 · MIT.** Not affiliated with DeepSeek, OpenAI or Anthropic. This repository contains the bridge only, not the proprietary CLIs, model access, user profiles or credentials.

## 快速开始

1. 使用 Linux 或 WSL2。准备 Node.js 24、`/usr/bin/python3` 3.11+、DSH Web，以及要使用的官方 CLI。确保启动 DSH 的进程可从 PATH 找到 `codex` 和/或 `claude`。本地适配目标为 DSH 0.2.2-rc.5、Codex CLI 0.177.4 和 Claude Code 2.1.352。其他版本的插件接口或协议可能不同。
2. 在 DSH Web 的「插件 → 添加插件」中选择本目录作为本地插件；若已经存在同名插件，请先确认是否要替换。该插件名为 `@local/astra-hub`，不要把私有版本与本版本同时加载。安装后刷新 Web 页面。
3. 在本机通过 `localhost` 或 `127.0.0.1` 的已登录页面打开「内核 → API 管理」。编辑示例渠道，或在 Codex / Claude 分组下新增自己的 HTTPS 渠道。**不导入已有 DSH 或 CLI 的登录凭据。** 必须提供合法的 API 密钥和对应服务支持的模型 ID。Codex 需要 Responses 兼容协议，Claude Code 需要 Anthropic Messages 兼容协议和支持的身份验证方式。示例名称不是服务可用性承诺。
4. 依服务商说明填入上下文总窗口、输出预留和支持的思考档位。新增渠道的标识仅使用小写字母、数字和连字符。测试已保存渠道会向同一配置地址请求模型列表，不会发送聊天内容。部分代理不提供该接口；列表成功也不代表推理已获授权。
5. 在原模型选择器切换内核。若列表未刷新，重新打开页面。先使用只读会话测试，例如“读取当前目录的 README，概括安装步骤”。在轨迹里查看调用与结果；再试工作区写入和拒绝批准。不要先在重要项目上测试。

## 行为与边界

- 使用 CLI 自己的线程续接。同一会话的模型、权限、目录、路由或历史变化时可能重建线程；上下文页也能安排下次重建。重建只传可见对话，**不会重放之前的外部工具**。跨供应商切换会把可见历史发送给新供应商，请先确认允许共享。
- 模型窗口、CLI 报告的窗口、最近一次请求占用和整轮计费用量是不同数据。CLI 可以缩减窗口。输出预留用于 DSH 预算，并不强制所有第三方服务使用相同的生成上限。DSH 原生统计仍可能将多次内部调用合计视作单次压力样本，内核页请看 CLI 的最近一次报告。用量不是账单。
- 图像仅处理 DSH 交付的未卸载用户图片（最多 8 张，编码前合计 12 MB）。CLI 和服务商都必须支持视觉输入。不会把本地任意路径自动上传。
- 聊天与轨迹使用独立的客户端投影。命令分类是展示用的推断，不是权限决策。长输出截断，未提供结构化内容的变更以文本展示。并非所有第三方统计插件都能识别这些事件；历史版本缺少轮次信息的事件不能可靠重建。
- 技能管理支持共享目录链接、自建技能和独立 CLI 目录。原生技能关闭时会移动到同一 CLI 根下的 `disabled-skills`；不删除共享原件。启用状态表示文件系统已配置，不保证模型已加载；应新建线程确认。

## 权限与数据

本地数据在 `~/.config/dsh-astra-hub/`，Codex 和 Claude 分别使用其下的 `codex/` 与 `claude/`。渠道密钥写入权限 `0600` 的 `web-routes.json`，**未加密**，不要提交或分享。CLI 也可能保留会话。命令、结果和差异的摘录会写入 DSH 会话日志；自动遮盖不能识别全部隐私信息。避免让模型直接输出密钥，分享记录前再检查。

| 选择 | 实际行为 |
| --- | --- |
| 只读 | Codex 只读沙箱；Claude 限制为 Read、Glob、Grep。 |
| 工作区写入 | Codex 使用工作区沙箱，Shell 网络默认关闭；Claude 对任意 Bash 和联网请求单独授权，不提供等价的 OS 沙箱。批准 Bash 可能影响工作区外文件。 |
| Auto | 原生审查器依赖 DSH 已记录的执行事件，外部调用无法等价复用；保守降为工作区策略，未获授权的操作会拒绝。 |
| 完全访问 | 可能在不弹窗的情况下写文件和联网。仅用于受信项目。 |

MCP 默认禁用。只有明确选择完全访问、审批策略为 `never`，且用户在本机配置目录内手工创建仅本人可读写的 `trusted-mcp.json` 时才开放受信列表。例如 `{"codex":["docs"],"claude":[]}`。Codex 的服务要先在专用 CLI 目录中配置；Claude 的 `claude-mcp.json` 必须与允许列表完全一致。只启用你有权使用和信任的服务。MCP 子进程拥有本机能力，启动前请检查本机服务的环境变量隔离。切勿把服务器配置或登录数据放入仓库。

## 开发与测试

指定安装的 DSH npm 包根目录（包含 `node_modules/@deepseek-ai` 的目录），使用与目标版本匹配的 Node.js：

```sh
export DSH_INSTALL_DIR=/absolute/path/to/installed/dsh
npm test
```

测试使用本机 DSH 的会话及投影逻辑、模拟 CLI 协议和临时配置，不需要真实 API 密钥。它们不能替代登录页面、真实服务商、真实审批以及跨版本兼容性验收。纯 Python 测试可独立使用 `python3 -B -m unittest discover -p 'test_*.py'`。

- `host.js`、`permissions.js`：会话、审批、同源本机管理 API。
- `native.js`、`native.py`：进程生命周期、会话续接、计量与协议适配。
- `codex_engine.py`、`claude_engine.py`：CLI 协议客户端。
- `session-ui.js`、`cards.py`：管理界面、事件投影、工具详情。
- `hub.py`、`worker.py`、`cli_settings.py`：可移植启动模板和本机设置。

## English quick start

Install this folder as a local plugin in DSH Web running on Linux/WSL2. Install the official CLI executables separately and make them visible on DSH's PATH. Open **Engines → API settings** on an authenticated loopback page, configure an HTTPS provider and its API key, then select the engine in the ordinary model picker. Start read-only. Auto mode is limited, Claude Bash is not OS-sandboxed, and full access can run unattended. Local keys are stored as plaintext in an owner-only file; do not share session logs or configuration. See [SECURITY.md](SECURITY.md) for reporting guidance.
