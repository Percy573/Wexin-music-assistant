import asyncio
import os
import re
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from agent import run_agent

app = FastAPI()

PROJECT_DIR = Path(__file__).resolve().parent

# WeClaw 的本地 API 地址；WECLAW_TARGET 是你的 iLink 用户 ID（形如 xxx@im.wechat）
WECLAW_API = os.getenv("WECLAW_API", "http://127.0.0.1:18011").rstrip("/")
WECLAW_TARGET = os.getenv("WECLAW_TARGET", "")
# WeClaw 通过这个地址下载静态音乐文件
MEDIA_BASE_URL = os.getenv("MEDIA_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
# 同步等待 Agent 的秒数；超过就先回复“处理中”，完成后用 /api/send 推送（WeClaw v0.7.1 的 HTTP 超时是 120s）
WAIT_SECONDS = float(os.getenv("AGENT_WAIT_SECONDS", "15"))

MEDIA_DIRS = ("music", "music_flac", "music_mp3")

# 把音乐目录挂成静态 HTTP 地址，供 WeClaw 的 /api/send 下载（media_url 只支持 http(s) URL）
for _name in MEDIA_DIRS:
    _dir = PROJECT_DIR / _name
    _dir.mkdir(exist_ok=True)
    app.mount(f"/media/{_name}", StaticFiles(directory=str(_dir)), name=f"media-{_name}")


class ChatRequests(BaseModel):  # 规定前端必须传的参数
    message: str


class ChatMessage(BaseModel):
    role: str
    content: object = ""


class ChatCompletionRequest(BaseModel):
    model: str | None = None
    messages: list[ChatMessage]


def _message_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text", "")))
        return "\n".join(parts)
    return "" if content is None else str(content)


_WIN_AUDIO_RE = re.compile(r"[A-Za-z]:[\\/][^\r\n'\"\[\]]+?\.(?:flac|mp3)", re.IGNORECASE)


def _extract_audio_paths(text: str) -> list[str]:
    """从 Agent 回复里找出真实存在的 .flac/.mp3 文件路径。"""
    candidates = [m.group(0).strip() for m in _WIN_AUDIO_RE.finditer(text)]
    for line in text.splitlines():
        c = line.strip().strip("'\"`").strip()
        if c.lower().endswith((".flac", ".mp3")):
            candidates.append(c)
    found: list[str] = []
    for c in candidates:
        p = Path(c)
        if not p.is_absolute():
            p = PROJECT_DIR / p
        try:
            if p.is_file():
                s = str(p.resolve())
                if s not in found:
                    found.append(s)
        except OSError:
            continue
    return found


def _drop_audio_path_lines(text: str, paths: list[str]) -> str:
    """音频改走 /api/send 推送，把这些“纯路径行”从文字里去掉，避免聊天里显示乱路径。"""
    targets = {str(Path(p).resolve()) for p in paths}
    kept = []
    for line in text.splitlines():
        c = line.strip().strip("'\"`").strip()
        same = False
        if c:
            try:
                same = str(Path(c).resolve()) in targets
            except OSError:
                same = False
        if not same:
            kept.append(line)
    return "\n".join(kept)


_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _push_text(text: str) -> None:
    if not text.strip():
        return
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            r = await client.post(f"{WECLAW_API}/api/send", json={
                "to": WECLAW_TARGET,
                "text": text,
            })
            print(f"[weclaw] push text: HTTP {r.status_code} {r.text[:200]}")
    except Exception as e:
        print(f"[weclaw] push text failed: {e}")


async def _push_audio(paths: list[str]) -> None:
    async with httpx.AsyncClient(timeout=600) as client:
        for path in paths:
            p = Path(path)
            try:
                rel = p.relative_to(PROJECT_DIR)
            except ValueError:
                continue
            if len(rel.parts) < 2 or rel.parts[0] not in MEDIA_DIRS:
                continue
            url = f"{MEDIA_BASE_URL}/media/{rel.parts[0]}/" + "/".join(rel.parts[1:])
            try:
                r = await client.post(f"{WECLAW_API}/api/send", json={
                    "to": WECLAW_TARGET,
                    "media_url": url,
                })
                print(f"[weclaw] push {p.name}: HTTP {r.status_code} {r.text[:200]}")
            except Exception as e:
                print(f"[weclaw] push {p.name} failed: {e}")


def _completion(text: str, model: str | None) -> dict:
    return {
        "id": "chatcmpl-music",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or "deepseek-chat",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
    }


async def _finish_late(agent_task: asyncio.Task) -> None:
    """长任务在后台跑完后，把结果文字和音频通过 WeClaw /api/send 推给用户。"""
    try:
        reply = await agent_task
    except Exception as e:
        reply = f"处理失败：{e}"
    if not isinstance(reply, str):
        reply = str(reply)
    audio = _extract_audio_paths(reply)
    if audio:
        reply = _drop_audio_path_lines(reply, audio)
    await _push_text(reply)
    if audio:
        await _push_audio(audio)


def _handle_audio(reply: str) -> tuple[str, list[str]]:
    audio = _extract_audio_paths(reply)
    if audio:
        reply = _drop_audio_path_lines(reply, audio)
    return reply, audio


@app.post("/chat")
async def chat(req: ChatRequests):  # req是路由函数的参数名，指代一个ChatRequests对象
    reply = await run_agent(req.message)
    return reply


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatCompletionRequest):
    """WeClaw http agent 需要的 OpenAI 兼容接口。"""
    user_text = ""
    for m in reversed(req.messages):
        if m.role == "user":
            user_text = _message_text(m.content)
            break

    # 没配置目标用户时只能同步等待，音频无法主动推送
    if not WECLAW_TARGET:
        try:
            reply = await run_agent(user_text)
        except Exception as e:
            reply = f"处理失败：{e}"
        if not isinstance(reply, str):
            reply = str(reply)
        return _completion(reply, req.model)

    agent_task = asyncio.create_task(run_agent(user_text))
    done, _ = await asyncio.wait({agent_task}, timeout=WAIT_SECONDS)

    if agent_task in done:
        try:
            reply = agent_task.result()
        except Exception as e:
            reply = f"处理失败：{e}"
        if not isinstance(reply, str):
            reply = str(reply)
        reply, audio = _handle_audio(reply)
        if audio:
            _spawn(_push_audio(audio))
        return _completion(reply, req.model)

    # 还没跑完：先回占位，任务继续在后台执行
    _tasks.add(agent_task)
    agent_task.add_done_callback(_tasks.discard)
    _spawn(_finish_late(agent_task))
    return _completion("收到，正在处理，结果稍后发给你。", req.model)


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
