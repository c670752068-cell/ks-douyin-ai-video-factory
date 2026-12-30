# 同步规矩

每次动手前：
- 先运行 `git status` 和 `git fetch`。本地没有未提交的修改，就运行 `git pull --ff-only` 拉最新代码。
- 本地有没提交的修改，先提交保存，再合并最新代码，不能丢掉。
- 看最近 5 条提交，用一两句话告诉我另一台电脑改了什么。

每次改完后：
- 先测试，确认软件能打开、改的功能能用。没通过就不要传到 `main`，并告诉我哪里不行。
- `build_info.py` 里 `APP_VERSION` 版本号加 0.1，提交说明用中文写清楚：版本号、改了什么、在哪台电脑改的。
- 检查没有带上 `config.json`、`workspace/` 账号 Cookie、密钥、日志和大文件。
- 再拉一次最新代码，然后马上 `git push`，不用等我提醒。
- 推送后核对本地和 GitHub 的提交编号一致，再告诉我“已上传”、版本号和提交编号。

出现冲突时：
- 不要自己猜着覆盖。把本地修改传到新分支 `windows-日期`，告诉我哪些文件冲突。
- 禁止使用 `git push --force`、`git reset --hard`、`git clean`。

双端（Windows / Gemini 与 Mac / Claude）协同铁律：
- 无论在哪台电脑、用 Gemini 还是 Claude 改代码，改完并验证通过后，必须更新 `build_info.py` 版本号并立即推送到 GitHub `main` 分支（`c670752068-cell/ks-douyin-ai-video-factory`），核对提交编号，避免另一端 AI 不知道最新改动。
- 另一端推送到 `main` 后，Windows 端只需在「带货发财树 AI」顶栏点「检查更新」→「立即升级」→「立即重启生效」，即可一键热更新代码（自动备份旧版到 `update_backups/`，绝不改动 `config.json`、`workspace/` 账号 Cookie 与视频素材）。
- 用户在软件「运行日志」窗口点击「☁ 回传日志给Claude」上传的脱敏诊断日志保存在本仓库的 GitHub Issues 中，排查问题时直接运行 `gh issue list --repo c670752068-cell/ks-douyin-ai-video-factory` / `gh issue view <编号>` 即可查看运行状态与日志。
