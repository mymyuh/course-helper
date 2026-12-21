# 课业助手（v2.0）

基于 [LocalJudgeAgent](https://github.com/u-wyh/LocalJudgeAgent) 改造的 Windows 桌面版课业自动完成工具（v2.0 起更名为「课业助手」，旧名「洛谷团队作业助手」）。包含两个模块：

- **洛谷团队作业助手**（保留 v1 最终版全部功能）：粘贴题单链接后自动抓题面 → AI 生成 C++17 代码 → 编译 → 跑样例 → 提交 → 等待评测 → 失败自动修复，并带进度面板、开始/停止热键和服务商/模型配置。
- **池馆听力助手**（v2.0 新增）：粘贴池馆课程/小节链接后自动读取题目与标准答案，需要时调用文本/音频模型作答，打开真实页面填写并提交。

> 仅供学习交流，请遵守洛谷社区规则，自行承担使用风险。

## v2.0：课业助手（多模块 + 多接口）

v2.0 在保留 v1 最终版洛谷全部逻辑的基础上，更名为「课业助手」，新增：

- **多接口（多 API Key）管理**：可同时保存多条接口（名称 + 服务商 + 接口地址 + API Key），同一服务商支持多条（主号 / 备用）；洛谷文本、洛谷视觉、池馆文本、池馆音频四个模型槽位分别绑定接口与模型。旧版单 Key 配置首次运行自动迁移为「默认接口」，并同步旧字段，`luogu_main.py` / `batch.py` / `agent.py` 无需改动即可继续工作。
- **池馆听力助手（pointhouse.cn）**：
  - 登录态独立保存在 `chiguan_browser/`，点「登录池馆」弹独立浏览器窗口登录，不影响洛谷账号。
  - 支持小节链接（`…/courses/255/contents/20571`，进度按小题显示）与课程根链接（`…/courses/255`，整本书按目录小节计进度，并显示当前 Unit / Part / 小节名称与本题小题进度）。
  - 五级作答：标准答案（`answer.value` / 题干内嵌答案）→ `analysis` 中的 Suggested answer → 文本模型（纯文字题、有 `transcript` 的听力题）→ 音频转写模型（无 `transcript` 的听力题，`FunAudioLLM/SenseVoiceSmall` 或 `qwen3-asr-flash` 等）→ 仍需人工的题单独统计、不阻塞。
  - 打开真实任务页面填 DOM → 按「保守 / 标准 / 快速 / 不等待」停留 → 点击页面提交按钮；支持「只填不提交」核对模式。各档位等待时间：保守 90 秒 + 每题 15 秒（上限 300 秒）、标准 60 秒 + 每题 10 秒（上限 180 秒）、快速 20 秒 + 每题 5 秒（上限 60 秒）、不等待 0 秒（填完立刻提交）。自由文本题（textarea 无 `name`）按页面顺序依次对应多个文本框；未填满或存在需人工题时不点提交并直接记失败说明原因。多任务小节的 Task 标签只在目标未激活时点一次，已是当前标签不点击；切换前仅拦截“还能编辑的未提交草稿”，已提交页面（按钮「已提交」/控件禁用）正常切换，不会再被上一题已提交的答案卡住；纯图片说明类无空位填空题与无题目任务自动跳过。
  - 独立数据文件：`taskbook_chiguan.txt`、`chiguan_progress.json`、`runs_chiguan/`；任务按 `taskId` 断点续做。
- **接口管理界面**：「接口与全局设置」维护接口列表；洛谷、池馆模块各自选择模型与接口。四个模型输入框（洛谷文本 / 洛谷视觉 / 池馆文本 / 池馆音频）右侧带「▾」记忆下拉：自动记住保存过的模型名（最近优先、最多 12 个，存于 `config.json` 的 `model_history`）并列出该接口常用模型，点选填入后保存即可切换，无需再复制模型名。池馆文本模型与音频模型各有独立的「保存文本模型 / 保存音频模型」按钮与状态提示。


## 功能

- **桌面窗口**：洛谷账号登录 + API 配置（服务商 / API Key / 模型 / 接口地址）+ 题单链接输入 + 每题进度条 + 开始/停止按钮
- **洛谷登录**：软件内一键「登录洛谷」，弹出浏览器登录后自动保存登录态并显示当前昵称；未登录 / 登录失效时会明确提示并拦截开始运行
- **服务商**：阿里云百炼（DashScope）、DeepSeek 官方、硅基流动、自定义 OpenAI 兼容接口
- **题单 / 比赛展开**：支持题单链接 `https://www.luogu.com.cn/training/xxxxxxx`、比赛链接 `https://www.luogu.com.cn/contest/xxxxxx` 或 7 位题单编号；比赛按实际读取到的题目列表顺序运行，题量以实际题目数为准
- **任务本模式**：把链接粘贴到 `taskbook.txt`，面板自动生成进度条；删除链接即移除对应进度条
- **热键**：F8 开始运行，F9 停止（会终止当前题目及子进程）
- **断点续跑**：已完成题目会记录到 `batch_record.json`，再次开始只跑未完成 / 失败 / 已停止的题目
- **验证码**：遇到验证码时浏览器保持打开，可在界面选择等待 15/30/45/60/90 秒或一直等待；输完自动继续，超时跳过并记录原因
- **断点续做**：记录每个题单/比赛已 AC 的题目（`problem_progress.json`，并自动从历史 `batch_runs` 结果补全）；每次运行前还会读取当前登录洛谷账号的通过状态——题单以账号「已通过」为准（**你自己在洛谷网页上手动做过的题也会被识别并跳过**，例如 15 题里手动通过 7 题，会直接从第一道未完成题目继续）；**比赛只以本场比赛内的 AC 提交记录为准**，仅在别的题单 AC 过的题仍会在比赛中正常提交一次；全部 AC 直接标记完成
- **自动验证码（实验性）**：可选开启「自动验证码（实验性）」，开启时若未配置视觉 API 会展开设置并提示接入；默认使用视觉模型 `qwen3.8-omni-flash`（自动关闭思考模式加速）自动识别并点击验证码（支持易盾空间推理类“正向/侧向/倒向”、颜色、大小写、参照字符等提示，提示措辞与字符不固定），识别前等待验证码加载完成，2 倍高清截图、最多自动尝试 5 次（进度条下方实时显示「正在进行自动识别（第 n/5 次）」，5 次未过则醒目标出「需要手动输入验证码」，未开自动时同样提示手动输入）；遇到洛谷「提交失败 300(unpass error) - Failed to verify captcha.」弹窗会自动点「确定」并重新提交（最多 5 轮，进度条提示校验未通过正在重提）；遇到「提交失败 提交过于频繁，请过3分钟再尝试」弹窗会自动点「确定」，按提示等待 3 分钟（进度条下方显示倒计时「提交过于频繁，等待中：剩余 mm:ss 后自动重新提交…」），等待结束后自动重新提交，连续多次仍频繁时最多等待重试 3 次；默认关闭，可单独填写视觉 API Key / 接口 / 模型
- **内置 g++**：完整版自带便携 MinGW-w64 g++，用户无需安装 Dev-C++ / CLion / MSYS2；编译与运行样例不再弹出黑色终端窗口
- **失败原因**：进度条和日志显示每题中文原因（样例未通过、编译失败、验证码超时、提交失败、OJ WA 等）
- **打包**：`build_desktop.py` 使用 PyInstaller 打包为单文件夹 exe

## 快速开始（源码运行）

环境：Windows 10/11、Python 3.10+、g++（完整版内置 `mingw64/`，轻量版自动探测本机常见路径）、Playwright Chromium（没有时自动用 Edge/Chrome）。

```bash
pip install -r requirements.txt
python -m playwright install chromium
python desktop_app.py
```

首次使用先在窗口里点击「登录洛谷」，在弹出的浏览器中完成洛谷账号登录（登录态保存在本机
`%LOCALAPPDATA%\LocalJudgeAgent\luogu-profile`，不会上传）；再填写 API Key 并选择服务商，点击「保存 API」。
也可以在命令行执行 `python luogu_main.py --login` 完成登录。若本机未安装 Playwright Chromium，软件会自动改用系统自带的 Microsoft Edge / Google Chrome 打开浏览器，无需额外下载。

## 目录结构

| 文件 | 说明 |
| --- | --- |
| `desktop_app.py` | 桌面窗口入口（pywebview + 内置本地服务） |
| `desktop_ui.html` | 桌面窗口界面 |
| `taskboard.py` | 本地进度面板 / 任务调度 / API 配置接口 |
| `agent.py` | 单题流水线：AI 生成代码、编译、跑样例、修复 |
| `batch.py` | 批量运行与断点续跑 |
| `luogu.py` / `luogu_main.py` | 洛谷题面抓取、提交与评测结果轮询 |
| `fetch_training.py` | 题单链接 → benchmark JSON |
| `run_trainings.py` / `watch_taskbook.py` | 命令行批量 / 任务本监听 |
| `build_desktop.py` | PyInstaller 打包脚本 |

## 配置说明

API 配置保存在程序目录的 `config.json`（已加入 `.gitignore`，不会进入仓库）：

```json
{
  "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
  "api_key": "你的 Key",
  "model": "deepseek-v4.1-flash",
  "captcha_wait": 60,
  "captcha_auto": false,
  "vision_api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
  "vision_model": "qwen3.8-omni-flash",
  "vision_api_key": "可选，留空则复用上方 api_key"
}
```

## 下载可执行版（v2.0）

在仓库的 **Releases** 页面下载（tag `v2.0`）：
- `course-helper-v2.0-full.zip`：完整版，内置 g++，推荐大多数人使用（压缩包较大）。
- `course-helper-v2.0-lite.zip`：轻量版，不含内置 g++，适合只使用池馆听力助手，或本机已有可用的 MinGW g++。

解压后进入 `课业助手` 文件夹，双击 `课业助手.exe`（保持整个文件夹完整，不要只移动 exe）。

旧版 v1 仍可在 Releases 的 tag `v1` 下载（`luogu-team-helper-v1-full.zip` / `luogu-team-helper-v1-lite.zip`，exe 名为 `洛谷团队作业助手.exe`）。

## 致谢

- [u-wyh/LocalJudgeAgent](https://github.com/u-wyh/LocalJudgeAgent)
