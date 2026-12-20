# 洛谷团队作业助手

基于 [LocalJudgeAgent](https://github.com/u-wyh/LocalJudgeAgent) 改造的 Windows 桌面版洛谷团队作业自动完成工具：粘贴题单链接后自动抓题面 → AI 生成 C++17 代码 → 编译 → 跑样例 → 提交 → 等待评测 → 失败自动修复，并带进度面板、开始/停止热键和服务商/模型配置。

> 仅供学习交流，请遵守洛谷社区规则，自行承担使用风险。

## 功能

- **桌面窗口**：洛谷账号登录 + API 配置（服务商 / API Key / 模型 / 接口地址）+ 题单链接输入 + 每题进度条 + 开始/停止按钮
- **洛谷登录**：软件内一键「登录洛谷」，弹出浏览器登录后自动保存登录态并显示当前昵称；未登录 / 登录失效时会明确提示并拦截开始运行
- **服务商**：阿里云百炼（DashScope）、DeepSeek 官方、硅基流动、自定义 OpenAI 兼容接口
- **题单展开**：支持 `https://www.luogu.com.cn/training/xxxxxxx` 或 7 位题单编号
- **任务本模式**：把链接粘贴到 `taskbook.txt`，面板自动生成进度条；删除链接即移除对应进度条
- **热键**：F8 开始运行，F9 停止（会终止当前题目及子进程）
- **断点续跑**：已完成题目会记录到 `batch_record.json`，再次开始只跑未完成 / 失败 / 已停止的题目
- **验证码**：遇到验证码会暂停，在弹出的浏览器里手动完成即可继续
- **打包**：`build_desktop.py` 使用 PyInstaller 打包为单文件夹 exe

## 快速开始（源码运行）

环境：Windows 10/11、Python 3.10+、g++（MinGW，自动探测常见路径）、Playwright Chromium。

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
  "model": "deepseek-v4.1-flash"
}
```

## 下载可执行版

在仓库的 **Releases** 页面下载打包好的 `洛谷团队作业助手.zip`，解压后双击 `洛谷团队作业助手.exe`（保持整个文件夹完整，不要只移动 exe）。

## 致谢

- [u-wyh/LocalJudgeAgent](https://github.com/u-wyh/LocalJudgeAgent)
