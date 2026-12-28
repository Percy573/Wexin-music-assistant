# 微信音乐助手 (Wexin-music-assistant)

用 **DeepSeek + LangChain Agent + FastAPI + 微信 iLink Bot** 搭的私聊音乐/电影助手：
在微信里发一句话（歌名、歌手、片名），它就帮你下歌、转码、把音频文件发回聊天窗口，或者回一个影片在线播放地址。

> 本项目仅供学习与技术交流使用，请勿用于商业分发或传播受版权保护的内容。

## ✨ 功能

- 🎵 **点歌下载**：`来一首周杰伦的晴天` → 返回 FLAC 音频文件
- 🎧 **格式可选**：默认 FLAC，说 `mp3` 就走 320kbps 转码
- 🎬 **查影片**：`想看流浪地球` → 返回在线播放地址
- 💬 **对话式**：LangChain Agent 自主决定调哪个工具，带上下文记忆
- 🔌 **OpenAI 兼容接口**：`/v1/chat/completions`，可直接挂到 WeClaw 的 http agent
- 📤 **长任务异步推送**：超过等待时间的请求先回「处理中」，完成后主动推结果和音频

## 🧱 架构

```mermaid
flowchart LR
    U[微信用户] -->|消息| W[wx_bot.py<br/>微信 iLink Bot]
    W -->|POST /chat| F[fast_api.py<br/>FastAPI :8000]
    F --> A[agent.py<br/>LangChain Agent]
    A -->|music_download_flac / music_download_mp3| M[music_download.py<br/>取链 + 分片下载]
    A -->|movie_play| V[movie_tool.py<br/>CMS 接口搜片]
    M -->|FLAC| D1[(music/)]
    A -->|flac_to_mp3| C[flac2mp3.py<br/>soundfile + lameenc]
    C --> D2[(music_mp3/)]
    F -.->|静态文件 /media/*| D1
    F -.->|静态文件 /media/*| D2
    F -->|/api/send 推送| WC[WeClaw :18011]
```

数据流：

1. `wx_bot.py` 长轮询收消息，把文本 POST 给本地 FastAPI 的 `/chat`
2. `/chat` 交给 LangChain Agent，Agent 调工具完成下载 / 转码 / 搜索
3. 回复里的音频文件路径会被提取出来，用 `reply_file` 发回微信
4. 若配置了 `WECLAW_TARGET`，`/v1/chat/completions` 支持「先回占位、后台跑完再推」

## 📁 目录结构

```
.
├── agent.py              # LangChain Agent：工具注册、DeepSeek 模型、系统提示词
├── fast_api.py           # FastAPI 服务：/chat、/v1/chat/completions、/media/*
├── wx_bot.py             # 微信 iLink Bot 入口：收消息、发文本、发文件
├── music_download.py     # 音乐下载：oiapi / 酷我 双音源取链，分片并发下载
├── flac2mp3.py           # FLAC → MP3 转码（带 ID3 标签，缺失依赖自动拉取）
├── movie_tool.py         # 影片搜索：查询第三方 CMS 接口取 m3u8 播放地址
├── api_key.txt           # 配置模板（仓库里是空值，填自己的 Key）
├── requirements.txt
└── .gitignore
```

运行时才会生成、**已被 .gitignore 排除**的目录/文件：`music/`、`music_flac/`、`music_mp3/`、`inbox/`、`_libs/`、`.venv/`、`weixin_creds.json`、`weixin_creds.json.sync`、`__pycache__/`。

## 📋 环境要求

- Python **3.10+**（代码使用了 `X | None` 类型标注）
- Windows（`flac2mp3.py` 的自动依赖下载按 `win_amd64` 选包；Linux/macOS 请手动 `pip install soundfile lameenc`）
- 可访问 DeepSeek API 的网络

## 🚀 快速开始

### 1. 获取项目并安装依赖

先选一个放项目的目录（下面以 `D:\projects` 为例），克隆会在该目录下生成 `Wexin-music-assistant\` 文件夹，代码和 `.venv\` 都在里面：

```powershell
cd D:\projects
git clone https://github.com/Percy573/Wexin-music-assistant.git
cd Wexin-music-assistant
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

依赖装在 `.venv\Lib\site-packages`，不会污染全局 Python，也不会产生需要提交的文件。

### 2. 配置

仓库根目录的 `api_key.txt` 是空模板，直接填入自己的 Key 和 thread_id：

`api_key.txt` 格式（**必须放在项目根目录，且从根目录启动**，`agent.py` 用相对路径读取）：

```text
DEEPSEEK_API_KEY: sk-你的deepseek-api-key
thread_id: 任意对话线程标识
```

- 第 1 行：DeepSeek API Key（[控制台获取](https://platform.deepseek.com/api_keys)）
- 第 2 行：`thread_id`，同一线程共享对话记忆（记忆保存在内存里，服务重启后清空）

> ⚠️ `api_key.txt` 是仓库里被 Git 跟踪的模板文件：填入真实 Key 后**不要提交**，可执行 `git update-index --skip-worktree api_key.txt` 让 Git 忽略本地改动。

可选环境变量（`fast_api.py`）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `WECLAW_API` | `http://127.0.0.1:18011` | WeClaw 本地 API 地址 |
| `WECLAW_TARGET` | 空 | 接收推送的 iLink 用户 ID；为空则只能同步返回 |
| `MEDIA_BASE_URL` | `http://127.0.0.1:8000` | 音频静态文件对外地址 |
| `AGENT_WAIT_SECONDS` | `15` | 同步等待 Agent 的秒数，超时先回占位 |

### 3. 启动

先起 API 服务，再起微信 Bot（两个终端）：

```bash
# 终端 1
python fast_api.py

# 终端 2（首次运行会打印二维码，微信扫码登录）
python wx_bot.py

# 强制重新扫码登录
python wx_bot.py --login
```

登录成功后会在项目根目录生成 `weixin_creds.json`（微信凭据）和 `weixin_creds.json.sync`（长轮询 cursor），**这两个文件不要提交**。

### 4. 试试看

在微信里和 bot 私聊：

```
来一首周杰伦的晴天
把稻香转成 mp3
想看流浪地球
```

## 🔗 HTTP 接口

| 方法与路径 | 说明 |
| --- | --- |
| `POST /chat` | 请求体 `{"message": "..."}`，返回 Agent 回复文本 |
| `POST /v1/chat/completions` | OpenAI 兼容接口，供 WeClaw 的 http agent 调用 |
| `GET /media/music/<file>` | 静态音频文件（对应 `music/` 目录，另有两个目录同理） |

## ⚠️ 说明与免责

- 音频通过第三方公开接口取链（oiapi、酷我搜索/换链）并下载，接口随时可能失效或变更；**下载得到的音乐版权归原权利人所有**，仅限个人学习、离线试听使用，请勿再分发。
- 影片地址来自第三方 CMS 采集站接口，同样不保证长期可用。
- 微信 iLink Bot 为腾讯面向「个人号 1v1 助手」场景的协议，本项目的使用请遵守微信平台规范。

## 📄 License

[MIT](LICENSE)
