# oil-agy-title

> **来源与致谢**：本项目是基于 [oil-oil/oil-codex-title](https://github.com/oil-oil/oil-codex-title) 与 [oil-oil/oil-agy-title](https://github.com/oil-oil/oil-agy-title)（原作者 [@oil-oil](https://github.com/oil-oil)，MIT License）改造适配的 **Google Antigravity** 跨平台（Windows / macOS / Linux）插件，保留上游的命名规范、防抖和归档策略。

让 Antigravity 的话题标题跟上你正在做的事情。当宿主向 Stop Hook 提供会话服务凭据时，插件在对话完全结束后参考近期用户消息更新标题。缺少服务凭据的环境仍支持手动预览。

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
- **后台命名**：`Stop` Hook 让独立的 `gemini-4-hydrogen-low` 模型生成标题。专用会话使用严格权限，仅允许结构化输出所需的 `finish`。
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
| 改名与归档 | App Server `thread/name/set` + 宿主工具 | `ConversationService` 负责所有写入。缺少服务凭据时，SQLite 和 `.pbtxt` 仅用于预览标题 |
| 独立模型 | `codex exec --ephemeral --output-schema`（GPT-6 Luna Fast） | 专用 `agy` 会话通过 `PreInvocation` 注入脱敏摘录，以 `PreToolUse` 限制工具并验证 `finish`。保留 `OIL_AGY_TITLE_WORKER=1` 防递归 |

目前为**预览版**。用 `python -X utf8 -m unittest discover -s tests -v` 运行回归测试。

[详细使用与数据说明](docs/使用与边界.md) · [归档规则](docs/归档工作流.md) · [上游原仓库 (oil-oil/oil-codex-title)](https://github.com/oil-oil/oil-codex-title) · [MIT 许可证](LICENSE)
