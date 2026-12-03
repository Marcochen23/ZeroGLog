# 失重日志 · ZeroGLog

失重日志是一个用于 Windows 的 Antigravity 对话导出工具。它会读取本机已保存的会话，按项目列出并预览对话，再导出为 UTF-8 Markdown。导出的内容可用于项目归档，也可以粘贴或上传到 Gemini 等助手，接着之前的工作继续聊。

## 快速开始

1. 安装 **Python 3.9 或更新版本**，保留安装选项中的 Tcl/Tk（`tkinter`）。工具使用 Python 标准库，无需运行 `pip install`。
2. 在 GitHub 点击 **Code → Download ZIP**，解压后双击 **`启动失重日志.cmd`**。启动脚本与 `zero_g_log.py` 应放在同一目录。也可以在 PowerShell 运行 `python .\zero_g_log.py`。
3. 通过项目下拉菜单筛选，或搜索标题、工作区、首句和会话 ID。双击会话可以预览，按住 `Ctrl` 可以多选。
4. 点 **复制到剪贴板**，再到 Gemini 粘贴。也可以点 **导出 Markdown 并复制…** 保存文件，或点 **批量导出到目录…** 为每条所选会话生成一个文件。

## 导出选项

| 选项 | 导出内容 |
| --- | --- |
| 简洁模式（默认） | 用户消息与该轮可识别的助手回复，适合把项目上下文交给另一个助手。 |
| 详尽模式 | 额外保留日志里已有的模型思考、工具调用、执行记录和错误，适合复盘和排障。 |
| 附带时间戳 | 在消息旁保留可用的时间戳。 |
| 添加交接提示语 | 在导出内容顶部加入交接提示。 |

多选后使用普通导出或复制，会将对话合并为一份 Markdown。使用批量导出可按会话分别保存。

## 命令行

在项目目录打开 PowerShell。以下命令中的 `a1b2c3d4` 和 `项目名称` 是示例，请替换成列表中的实际值。

```powershell
# 列出会话，查看 ID 前缀
python .\zero_g_log.py --list

# 导出一条会话，附上交接提示语
python .\zero_g_log.py --id a1b2c3d4 --handoff --export .\conversation.md

# 把匹配项目的会话合并到一个 Markdown 文件
python .\zero_g_log.py --project "项目名称" --export .\project-history.md

# 批量导出，每条会话单独保存
python .\zero_g_log.py --project "项目名称" --split --export .\exports
```

可以附加 `--query` 搜索关键词、`--detailed` 启用详尽模式，或用 `--no-timestamps` 省略时间戳。运行 `python .\zero_g_log.py --help` 查看完整参数。

## 会话目录与数据范围

工具默认在 `%USERPROFILE%\.gemini` 下查找 `antigravity*` 数据目录。正文取自 `brain\<会话ID>\.system_generated\logs\` 下的 `transcript_full.jsonl` 或 `transcript.jsonl`，标题和工作区等信息来自可读的 `conversation_summaries.db`。数据放在其他位置时，可以通过窗口中的 **选择数据目录…** 或命令行参数 `--data-dir` 指定。

导出范围取决于 Antigravity 实际保存的日志。只有索引、缺少正文日志的会话无法导出。缺少工作区信息的会话会归入 **未关联工作区**，仍可通过搜索找到。

会话读取和导出在本地运行，原始日志保持不变。复制或上传到 Gemini 由你完成。对外分享前可先预览导出内容，尤其是详尽模式中的本机路径、项目代码和工具参数。
