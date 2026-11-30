# oil-agy-title

> **来源与致谢**：本项目是基于 [oil-oil/oil-codex-title](https://github.com/oil-oil/oil-codex-title) 与 [oil-oil/oil-agy-title](https://github.com/oil-oil/oil-agy-title)（原作者 [@oil-oil](https://github.com/oil-oil)，MIT License）改造适配的 **Google Antigravity** 跨平台（Windows / macOS / Linux）插件。核心命名规范、Prompt 策略、防抖保护、归档设计与双通道 `.pbtxt` 兜底均参考自上游原仓库，本仓库在此基础上提供 Windows 原生 `hooks.json`、`msvcrt` 文件锁、隔离无工具 `stream-json` 模型调用与可选闲置归档。

让 Antigravity 的话题标题跟上你正在做的事情。每轮对话结束后，自动在后台参考最近 3～5 轮内容更新标题，话题再多，也更容易找到。

## 一眼看出正在做什么

以下为命名效果示例：

| 原来的标题 | 更容易找回的标题 |
| --- | --- |
| 回应中文问候 | 🧩 邮箱验证码｜过期排查 |
| 确认注册功能 | 🧩 支付回调｜重复发货修复 |
| 讨论视频标题 | 🎬 图像模型评测｜视频策划 |
| 继续修改 | 🎨 登录表单｜布局优化 |
| 把 codex 插件移植到反重力 | 🧩 oil-codex-title｜移植到 Antigravity |

统一采用 **「类别 emoji + 对象｜目标」**，先找对象，再看正在做什么。

- **对象在前**：把“登录表单”“邮箱验证码”等辨识词放到前面，默认省略外层已有的项目名。
- **类别固定**：🎬 内容制作、🧩 工具开发、🔎 对比调研、🎨 页面设计、📝 方法整理、📅 日程安排、⚙️ 环境配置、💬 一般讨论。同一个视频进入修改阶段，也不会因此换成开发图标。
- **名称稳定**：准确的对象名称尽量不变；旧标题整理一次，之后只在工作目标实质变化时更新；“继续”“推送”不会取代主线。
- **不打断对话**：`Stop` Hook 入口立即派生独立后台进程后秒退 `{}`，由独立的 `gemini-4-hydrogen-low` 模型在隔离无工具工作区中通过 `agy --input-format stream-json` 后台命名，不卡住对话结束，也不往原对话里添加消息。
- **零额外 API Key**：直接复用当前已登录的 Antigravity 账号额度，无需额外申请或配置第三方密钥。
- **跟随你的语言**：根据最近几轮用户消息的主要语言命名，保留产品名与技术标识符；偶尔一句外语不会让标题来回切换。例如：`🧩 Email verification｜Fix expiry`。
- **减少重复消耗**：稳定标题后的纯确认轮次可免模型保留，支持通过 `usage` 查看命名与归档评估的实际 Token 用量。
- **由你控制**：可以预览新标题、固定喜欢的名称，也可以随时暂停、恢复或切换独立命名模型。
- **可选闲置归档**：定期收起长期未聊、已经完成的话题，自动保护置顶、星标、自定义分组与待办。默认关闭，先预览再开启。

## 让 Antigravity 帮你安装

复制下面这段话发给 Antigravity：

```text
帮我查找 GitHub 仓库 liangjie78/oil-agy-title，下载并安装到 Antigravity 全局插件目录（~/.gemini/config/plugins/oil-agy-title），运行 doctor 检查环境是否就绪，并帮我预览一次当前话题的新标题。
```

或者手动安装：

```bash
# 方式 1：使用 agy CLI 安装
git clone https://github.com/liangjie78/oil-agy-title.git
agy plugin install ./oil-agy-title

# 方式 2：直接复制到全局插件目录
# Windows (PowerShell)
Copy-Item -Recurse -Force ./oil-agy-title "$env:USERPROFILE\.gemini\config\plugins\oil-agy-title"

# macOS / Linux
cp -R ./oil-agy-title ~/.gemini/config/plugins/oil-agy-title
```

安装后，在新话题里正常聊天即可。默认使用 **Gemini 4 Hydrogen (Low)**（`gemini-4-hydrogen-low`），消耗当前 Antigravity 账号的模型额度。

## 日常怎么用

直接对 Antigravity 说：

- “预览这个话题的新标题。”
- “给当前话题应用新标题。”
- “固定这个话题的标题。” / “解锁这个话题的标题。”
- “暂停自动命名。” / “恢复自动命名。”
- “把命名模型切换成 `gemini-3.8-flash-low`。”
- “查看自动命名的用量统计。”
- “预览可以归档的闲置话题。”

## 与原版 `oil-codex-title` 的主要适配差异

| 模块 | 原版（Codex） | 本移植版（Antigravity 专属） |
| :--- | :--- | :--- |
| 插件结构 | `.codex-plugin/plugin.json` + `hooks/hooks.json` | 原生 `plugin.json` + 插件根目录 `hooks.json` + `skills/` |
| 异步触发 | Codex 原生 `async: true` Stop Hook | 入口脚本 detached 派生后台 `hook-worker` 并立即返回 `{}` |
| 读取对话 | `codex app-server` JSON-RPC `thread/read` | 直接解析 Antigravity `transcript.jsonl` |
| 改名与归档 | App Server `thread/name/set` + 宿主工具 | 双通道读写：对话内 Skill 调用优先走 `ConversationService`（`GetConversation` / `UpdateConversation`，立即热刷新）；`Stop` Hook 未注入本地服务环境变量时自动降级为只读 SQLite + 原子更新 `annotations/<id>.pbtxt`（重载或刷新会话状态后同步到侧边栏） |
| 独立模型 | `codex exec --ephemeral --output-schema`（GPT-6 Luna Fast） | `agy --input-format stream-json --output-format stream-json --json-schema`（默认 `gemini-4-hydrogen-low`），stdin 传入脱敏摘要、隔离工作区禁用工具、最小环境变量及 `OIL_AGY_TITLE_WORKER=1` 防递归 |

目前为**预览版**，Windows 环境已完成单元测试（7/7）、`doctor` 环境检查及真实话题 `--apply` 改名读回验收；macOS / Linux 已保留 POSIX 进程锁与后台派生适配，欢迎实测反馈。

[详细使用与数据说明](docs/使用与边界.md) · [归档规则](docs/归档工作流.md) · [上游原仓库 (oil-oil/oil-codex-title)](https://github.com/oil-oil/oil-codex-title) · [MIT 许可证](LICENSE)
