# github-trending-cn

把 GitHub Trending 榜单转成中文说明：今天 / 本周 / 本月有哪些热门仓库，每个是干什么的、
有什么用。默认直接在对话里回答，也可以输出 Markdown 报告。

## 安装

把仓库地址丢给 AI，让它帮你装：

```
帮我安装 https://github.com/wentao3225/github-trending-cn 这个 skill
```

## 用法

| 方式 | 例子 |
| --- | --- |
| 直接说 | `本周 GitHub 有什么热门项目` |
| 斜杠命令 | `/github-trending-cn week` |
| 显式指定 | `@skill:github-trending-cn today` |

| 参数 | 取值 | 默认 |
| --- | --- | --- |
| 时间范围 | 今天 / today · 本周 / week · 本月 / month | 今天 |
| 语言 | 指定语言（如 Python、Rust、TypeScript），或说「按语言分组」 | 全语言 |
| 输出形式 | 对话回复 · 报告 / Markdown 文件 | 对话回复 |

斜杠命令后面跟的文字就是参数；不写参数就走默认值。

- 指定语言：「Python 本周热榜」→ 取 GitHub 的 Python 专属榜单（`--language python`）
- 按语言分组：「本周 GitHub 热榜按语言展示」→ 仍取全语言榜，输出时按语言分组

## 脚本

`scripts/fetch_trending.py` 可以单独跑，输出 JSON。纯 Python 标准库，无第三方依赖：

```bash
python scripts/fetch_trending.py week                  # 该周期全部条目
python scripts/fetch_trending.py week --limit 5        # 只要前 5 条
python scripts/fetch_trending.py month --out trend.json
python scripts/fetch_trending.py week --language python  # 只看 Python 热榜
```

不加 `--limit` 就是该周期全部条目，数量随周期浮动（今日约 15、本周约 18、本月约 23）。

## 配置

国内网络需要本机有可用代理，脚本会自动探测常见端口，一般不用手动配。
确实需要指定时，写进 `<SKILL_DIR>/.env`（模板见 `.env.example`）：

| 变量 | 作用 |
| --- | --- |
| `PYTHON_BIN` | 指定 Python 解释器，`python` 不在 PATH 时用 |
| `GITHUB_PROXY` | 指定抓取用的 HTTP 代理，如 `http://127.0.0.1:7890` |

## License

MIT
