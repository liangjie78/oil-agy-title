# oil-agy-title

将 [oil-codex-title](https://github.com/oil-oil/oil-codex-title) 完整移植到 **Google Antigravity** 的原生插件。每轮对话结束后，通过 `Stop` Hook 派生后台独立轻量模型（默认 `gemini-4-hydrogen-low`，复用当前 Antigravity 额度、无需额外 API Key），按用户主要交流语言维护稳定的 **「类别 emoji + 对象｜目标」** 标题。

## 核心特性

- **零阻塞后台命名**：`Stop` Hook 入口读取 payload 后立刻 detached 派生后台 worker 并返回 `{}`，不卡住对话结束。
- **复用 Antigravity 账号额度**：独立调用 `agy --model gemini-4-hydrogen-low --output-format json --json-schema`，无需配置第三方 Key，且带防重入标记 `OIL_AGY_TITLE_WORKER=1` 杜绝递归。
- **原生 ConversationService 对接**：通过 `GetConversation` / `UpdateConversation` / `ListConversations` 读写标题与归档，直接解析 `transcript.jsonl` 提取近期 3～5 轮用户目标。
- **完整保留原版策略**：emoji 类别稳定、多语言不漂移、指纹去重、纯确认跳过、手动改名自动锁定、同项目重名消歧、用量账本与可选闲置归档。

## 安装方式

将整个 `oil-agy-title` 目录复制到 Antigravity 全局插件目录即可自动发现启用：

- **Windows**：`%USERPROFILE%\.gemini\config\plugins\oil-agy-title`
- **macOS / Linux**：`~/.gemini/config/plugins/oil-agy-title`

或通过 CLI 安装：

```bash
agy plugin install ./oil-agy-title
```

## 验证与常用命令

```bash
# 环境自检
python -X utf8 ./scripts/oil_agy_title.py doctor

# 预览当前话题新标题
python -X utf8 ./scripts/oil_agy_title.py rename

# 立即应用新标题
python -X utf8 ./scripts/oil_agy_title.py rename --apply

# 切换模型 / 暂停 / 恢复 / 用量
python -X utf8 ./scripts/oil_agy_title.py configure --model gemini-4-hydrogen-low
python -X utf8 ./scripts/oil_agy_title.py pause
python -X utf8 ./scripts/oil_agy_title.py resume
python -X utf8 ./scripts/oil_agy_title.py usage
```

安装后在对话中直接说“预览这个话题的新标题”“固定当前标题”“暂停自动命名”“预览可归档的闲置话题”即可由内置 Skill 自动调用。
