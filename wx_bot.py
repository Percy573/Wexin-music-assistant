"""微信音乐助手入口：用 weixin-ilink 收消息，调用本地 FastAPI /chat，再把回复和音频文件发回微信。"""
from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import requests
from weixin_ilink import IncomingMessage, MessageType, WeixinBot

PROJECT_DIR = Path(__file__).resolve().parent
CREDS_FILE = PROJECT_DIR / "weixin_creds.json"
SYNC_FILE = PROJECT_DIR / "weixin_creds.json.sync"
INBOX_DIR = PROJECT_DIR / "inbox"
FASTAPI_CHAT_URL = "http://127.0.0.1:8000/chat"
REQUEST_TIMEOUT = 600
SESSION_EXPIRED = -14
API_TIMEOUT = 60.0  # 发送消息接口超时（SDK 默认 15 秒，网络抖动时容易超时）
SEND_RETRIES = 3
SEND_RETRY_DELAY = 2

_WIN_AUDIO_RE = re.compile(r"[A-Za-z]:[\\/][^\r\n'\"\[\]]+?\.(?:flac|mp3)", re.IGNORECASE)


def extract_audio_paths(text: str) -> list[str]:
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


def drop_audio_path_lines(text: str, paths: list[str]) -> str:
    """音频改走 reply_file 发送，把这些“纯路径行”从文字里去掉。"""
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


def _tune_client(bot: WeixinBot) -> WeixinBot:
    """放宽发送接口的超时时间。"""
    bot.client.opts.api_timeout = API_TIMEOUT
    return bot


def _send_with_retry(send, description: str) -> bool:
    """发送失败（超时/断连）时重试，返回最终是否成功。"""
    for attempt in range(1, SEND_RETRIES + 1):
        try:
            send()
            return True
        except Exception as e:
            print(f"[wx] {description}失败（第 {attempt}/{SEND_RETRIES} 次）：{e}")
            if attempt < SEND_RETRIES:
                time.sleep(SEND_RETRY_DELAY)
    return False


def login_new_bot() -> WeixinBot:
    """扫码登录一个新的微信 bot（终端会打印二维码）。"""
    last_err = None
    for i in range(1, 6):
        try:
            print("[wx] 正在获取登录二维码…")
            return _tune_client(WeixinBot.from_login(save_to=CREDS_FILE))
        except Exception as e:
            last_err = e
            print(f"[wx] 扫码登录失败（第 {i}/5 次）：{e}")
            if i < 5:
                time.sleep(5)
    raise SystemExit(f"[wx] 登录失败，可能是网络或 DNS 不稳定，请检查网络后重试：{last_err}")


def make_bot(force_login: bool = False) -> WeixinBot:
    if force_login:
        CREDS_FILE.unlink(missing_ok=True)
        SYNC_FILE.unlink(missing_ok=True)
    if CREDS_FILE.exists():
        try:
            return _tune_client(WeixinBot(credentials_file=CREDS_FILE))
        except Exception as e:
            print(f"[wx] 凭据读取失败，重新登录：{e}")
    return login_new_bot()


def register_handlers(bot: WeixinBot) -> None:
    @bot.on_text
    def handle_text(msg):
        print(f"[wx] text from {msg.from_user}: {msg.text[:80]}")
        try:
            resp = requests.post(FASTAPI_CHAT_URL, json={"message": msg.text}, timeout=REQUEST_TIMEOUT)
            resp.raise_for_status()
            reply = resp.json()
        except Exception as e:
            _send_with_retry(lambda: msg.reply_text(f"请求本地 FastAPI 失败：{e}"), "发送错误提示")
            return
        if not isinstance(reply, str):
            reply = str(reply)

        files = extract_audio_paths(reply)
        text = drop_audio_path_lines(reply, files) if files else reply
        if text.strip():
            _send_with_retry(lambda: msg.reply_text(text), "发送回复")
        for path in files:
            if _send_with_retry(lambda p=path: msg.reply_file(p), f"发送文件 {Path(path).name}"):
                print(f"[wx] sent file: {path}")
            else:
                _send_with_retry(
                    lambda name=Path(path).name: msg.reply_text(f"发送文件失败：{name}"),
                    "发送失败提示",
                )

    @bot.on_file
    def handle_file(msg):
        INBOX_DIR.mkdir(exist_ok=True)
        name = Path(msg.file_name or f"file_{msg.message_id or 'x'}").name
        try:
            p = msg.save(INBOX_DIR / f"{int(time.time())}_{name}")
        except Exception as e:
            _send_with_retry(lambda: msg.reply_text(f"接收文件失败：{e}"), "发送错误提示")
            return
        _send_with_retry(lambda: msg.reply_text(f"收到文件，已保存：{p.name}"), "发送回复")


def run_bot(bot: WeixinBot) -> None:
    """长轮询。session 过期（errcode/ret = -14）时清掉旧凭据并重新弹出二维码。"""
    while True:
        print(f"[wx] bot running — account={bot.account_id}")
        need_relogin = False
        consecutive = 0
        while not need_relogin:
            try:
                resp = bot.client.poll()
            except Exception as err:
                consecutive += 1
                print(f"[wx] poll 异常 ({consecutive}/3): {err}")
                time.sleep(30 if consecutive >= 3 else 2)
                if consecutive >= 3:
                    consecutive = 0
                continue

            ret = resp.get("ret") or 0
            errcode = resp.get("errcode") or 0
            if ret == SESSION_EXPIRED or errcode == SESSION_EXPIRED:
                print("[wx] session 过期，重新扫码登录…")
                need_relogin = True
                break
            if ret or errcode:
                consecutive += 1
                print(f"[wx] poll 错误 ret={ret} errcode={errcode}")
                time.sleep(30 if consecutive >= 3 else 2)
                if consecutive >= 3:
                    consecutive = 0
                continue

            consecutive = 0
            if bot._auto_save_cursor and bot._cursor_file:
                try:
                    bot._cursor_file.write_text(bot.client.cursor, encoding="utf-8")
                except OSError:
                    pass

            for msg in resp.get("msgs") or []:
                if msg.get("message_type") != int(MessageType.USER):
                    continue
                from_user = msg.get("from_user_id")
                if not from_user:
                    continue
                if msg.get("context_token"):
                    bot._ctx_cache[from_user] = msg["context_token"]
                for item in msg.get("item_list") or []:
                    incoming = IncomingMessage(raw_message=msg, raw_item=item, _bot=bot)
                    try:
                        bot._dispatch(incoming)
                    except Exception as e:
                        print(f"[wx] handler 调用异常: {e}")

        if need_relogin:
            CREDS_FILE.unlink(missing_ok=True)
            SYNC_FILE.unlink(missing_ok=True)
            bot = login_new_bot()
            register_handlers(bot)


def main() -> None:
    force_login = "--login" in sys.argv[1:]
    bot = make_bot(force_login=force_login)
    register_handlers(bot)
    try:
        run_bot(bot)
    except KeyboardInterrupt:
        print("\n已退出")


if __name__ == "__main__":
    main()
