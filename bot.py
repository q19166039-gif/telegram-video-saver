#!/usr/bin/env python3
"""Telegram 视频转发入库机器人：接收转发视频 -> 下载到影音库 -> 触发 Jellyfin 扫描。"""
import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")

def load_env(path):
    cfg = {}
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg

CFG = load_env(ENV_FILE)
TOKEN = CFG["BOT_TOKEN"]
API = CFG.get("API_BASE", "http://127.0.0.1:8081")
TMP_DIR = CFG.get("TMP_DIR", "/tmp/telegram-dl")
SMB_HOST = CFG.get("SMB_HOST", "//192.168.1.165/telegram")
SMB_AUTH = CFG["SMB_AUTH"]  # 形如 user%password
JF_URL = CFG.get("JF_URL", "http://192.168.1.165:8096")
JF_USER = CFG.get("JF_USER", "admin")
JF_PASS = CFG["JF_PASS"]
MAX_BYTES = 2 * 1024 * 1024 * 1024
CHUNK = 1024 * 1024
EDIT_EVERY = 4.0
STATE_FILE = os.path.join(BASE_DIR, "state.json")

# 本地 bot API server：文件落在容器内该目录，宿主通过 docker exec 读取
CONTAINER = CFG.get("CONTAINER", "tgbotapi")
DATA_DIR = CFG.get("DATA_DIR") or f"/var/lib/telegram-bot-api/{TOKEN}"

os.makedirs(TMP_DIR, exist_ok=True)

_lock = threading.Lock()
STATE = {"current": None, "queue": 0, "cancel": False, "last": None, "done_count": 0}
Q = queue.Queue()

def api(method, params=None, timeout=30):
    url = f"{API}/bot{TOKEN}/{method}"
    data = json.dumps(params or {}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())

def send(chat_id, text, reply_to=None):
    try:
        p = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True}
        if reply_to:
            p["reply_to_message_id"] = reply_to
        return api("sendMessage", p)
    except Exception as e:
        log(f"send failed: {e}")
        return {}

def edit(chat_id, message_id, text):
    try:
        api("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text[:4000], "disable_web_page_preview": True})
    except Exception as e:
        log(f"edit failed: {e}")

def log(msg):
    print(time.strftime("[%F %T] ") + str(msg), flush=True)

def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024.0

def bar(pct):
    filled = int(pct / 10)
    return "▓" * filled + "░" * (10 - filled)

def sanitize(name, fallback):
    name = name or fallback
    name = re.sub(r"[\\/:*?\"<>|\r\n]", "_", name).strip()
    name = re.sub(r"_+", "_", name)
    return name[:90] or fallback

def pick_media(msg):
    """返回 (file_id, file_size, suggested_name, kind) 或 None"""
    if "video" in msg:
        v = msg["video"]
        fn = v.get("file_name") or ""
        ext = ".mp4"
        if fn and "." in fn:
            ext = os.path.splitext(fn)[1]
        base = msg.get("caption") or fn or f"video_{msg['message_id']}"
        return v["file_id"], v.get("file_size", 0), sanitize(os.path.splitext(base)[0] if base.endswith(ext) else base, "video") + ext, "video"
    if "animation" in msg:
        a = msg["animation"]
        fn = a.get("file_name") or ""
        if fn:
            base, ext = os.path.splitext(fn)
            return a["file_id"], a.get("file_size", 0), sanitize(base, "anim") + ext, "animation"
        return a["file_id"], a.get("file_size", 0), sanitize(f"anim_{msg['message_id']}", "anim") + ".mp4", "animation"
    if "document" in msg:
        d = msg["document"]
        mime = d.get("mime_type", "")
        if mime.startswith("video/") or (d.get("file_name", "").lower().endswith((".mp4", ".mkv", ".mov", ".avi", ".webm", ".ts", ".m4v"))):
            fn = d.get("file_name") or f"file_{msg['message_id']}.mp4"
            base, ext = os.path.splitext(fn)
            return d["file_id"], d.get("file_size", 0), sanitize(base, "file") + ext, "document"
    return None

def _cancel_check():
    with _lock:
        if STATE["cancel"]:
            raise RuntimeError("已取消")

def container_size(path):
    """返回容器内文件当前大小，文件不存在返回 None"""
    try:
        p = subprocess.run(["docker", "exec", CONTAINER, "stat", "-c", "%s", path],
                           capture_output=True, text=True, timeout=15)
        if p.returncode != 0:
            return None
        return int((p.stdout or "0").strip() or 0)
    except Exception:
        return None

def _container_bytes():
    """videos 已落盘总量 + temp 中最大单文件（当前正在下载的那一个）"""
    cmd = ("v=$(find %s/videos -type f -exec stat -c %%s {} + 2>/dev/null | awk '{s+=$1} END{print s+0}'); "
           "t=$(find %s/temp -type f -exec stat -c %%s {} + 2>/dev/null | sort -n | tail -1); "
           "[ -z \"$t\" ] && t=0; echo $((v+t))") % (DATA_DIR, DATA_DIR)
    try:
        p = subprocess.run(["docker", "exec", CONTAINER, "sh", "-c", cmd],
                           capture_output=True, text=True, timeout=20)
        return int((p.stdout or "0").strip() or 0)
    except Exception:
        return None

def wait_file_ready(file_id, chat_id, message_id, size_hint, filename):
    """后台线程调 getFile（local 模式会阻塞到文件落地），主线程按字节数刷进度"""
    result = {}

    def _get():
        try:
            r = api("getFile", {"file_id": file_id}, timeout=1800)
            if r.get("ok"):
                result["path"] = r["result"].get("file_path")
            else:
                result["err"] = RuntimeError(r.get("description", "getFile failed"))
        except Exception as e:
            result["err"] = e

    threading.Thread(target=_get, daemon=True).start()
    start = time.time()
    last_edit = 0.0
    limit = 1800
    while time.time() - start < limit:
        _cancel_check()
        if result.get("err"):
            raise result["err"]
        p = result.get("path")
        if p:
            path = os.path.join(DATA_DIR, p)
            size = container_size(path)
            if size and (not size_hint or size >= size_hint):
                return path, size
        got = _container_bytes() or 0
        total = size_hint or 0
        now = time.time()
        if now - last_edit >= EDIT_EVERY:
            if total:
                pct = min(99.0, got * 100.0 / total)
                speed = got / max(now - start, 0.001)
                eta = (total - got) / speed if speed > 0 else 0
                edit(chat_id, message_id,
                     f"⏳ Telegram 拉取中  {bar(pct)}  {pct:.0f}%\n"
                     f"{human(got)} / {human(total)} · {human(speed)}/s · 剩余 {int(eta)}s\n{filename}")
            else:
                edit(chat_id, message_id, f"⏳ Telegram 拉取中… 已收到 {human(got)}\n{filename}")
            last_edit = now
        time.sleep(2.5)
    raise RuntimeError("等待 Telegram 拉取超时（30分钟）")

def copy_out(path, dest, chat_id, message_id, total, filename):
    """docker exec cat 把容器内文件管道读到本地"""
    start = time.time()
    last_edit = 0.0
    got = 0
    p = subprocess.Popen(["docker", "exec", CONTAINER, "cat", path], stdout=subprocess.PIPE)
    try:
        with open(dest, "wb") as f:
            while True:
                _cancel_check()
                chunk = p.stdout.read(CHUNK)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                now = time.time()
                if now - last_edit >= EDIT_EVERY and total:
                    pct = min(99.9, got * 100.0 / total)
                    speed = got / max(now - start, 0.001)
                    edit(chat_id, message_id,
                         f"📥 写入本地  {bar(pct)}  {pct:.0f}%\n"
                         f"{human(got)} / {human(total)} · {human(speed)}/s\n{filename}")
                    last_edit = now
    finally:
        p.stdout.close()
        rc = p.wait()
    if rc != 0:
        raise RuntimeError(f"容器内读取失败 rc={rc}")
    return got

def smb_put(local, remote_name):
    cmd = f'put "{local}" "{remote_name}"'
    p = subprocess.run(["smbclient", SMB_HOST, "-U", SMB_AUTH, "-c", cmd],
                       capture_output=True, text=True, timeout=900)
    return p.returncode == 0, (p.stdout or p.stderr or "").strip()

def jf_scan():
    try:
        login_req = urllib.request.Request(
            f"{JF_URL}/Users/AuthenticateByName",
            data=json.dumps({"Username": JF_USER, "Pw": JF_PASS}).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": 'MediaBrowser Client="TG-Saver", Device="Kali", DeviceId="tg-saver", Version="1.0.0"',
            },
        )
        with urllib.request.urlopen(login_req, timeout=15) as r:
            tok = json.loads(r.read())["AccessToken"]
        scan_req = urllib.request.Request(f"{JF_URL}/Library/Refresh", data=b"{}", method="POST",
                                          headers={"Content-Type": "application/json", "X-Emby-Token": tok})
        with urllib.request.urlopen(scan_req, timeout=20) as r:
            return f"Jellyfin 扫描已触发 ({r.status})"
    except Exception as e:
        return f"Jellyfin 扫描失败: {e}"

def process_job(job):
    chat_id, user_msg_id, file_id, size, filename = job
    local_path = os.path.join(TMP_DIR, f"{int(time.time())}_{filename}")
    with _lock:
        STATE["current"] = {"file": filename, "got": 0, "total": size, "phase": "getFile"}
        STATE["cancel"] = False
    pm = None
    try:
        r0 = send(chat_id, f"⏳ 准备下载：{filename}（{human(size) if size else '大小未知'}）", reply_to=user_msg_id)
        pm = (r0.get("result") or {}).get("message_id")
        file_path = None
        with _lock:
            STATE["current"]["phase"] = "download"
        edit(chat_id, pm, f"⏳ Telegram 拉取中  0%\n{filename}")
        cpath, got = wait_file_ready(file_id, chat_id, pm, size, filename)
        total = size or got
        with _lock:
            STATE["current"].update({"got": got, "total": total, "phase": "copyout"})
        edit(chat_id, pm, f"📥 拉取完成 {human(got)}，正在写入本地…\n{filename}")
        got = copy_out(cpath, local_path, chat_id, pm, total, filename)
        with _lock:
            STATE["current"].update({"got": got, "total": total, "phase": "upload"})
        edit(chat_id, pm, f"📤 下载完成 {human(got)}，正在写入影音库…\n{filename}")
        ok, out = smb_put(local_path, filename)
        if not ok:
            raise RuntimeError(f"写入共享失败: {out[:200]}")
        scan_msg = jf_scan()
        os.remove(local_path)
        elapsed = int(time.time() - int(os.path.basename(local_path).split("_")[0]))
        with _lock:
            STATE["done_count"] += 1
            STATE["last"] = filename
            STATE["current"] = None
        edit(chat_id, pm,
             f"✅ 已入库：{filename}\n{human(got)} · 耗时 {elapsed}s\n{scan_msg}")
        log(f"done: {filename} {human(got)}")
    except Exception as e:
        with _lock:
            STATE["current"] = None
        if pm:
            edit(chat_id, pm, f"❌ 失败：{filename}\n{str(e)[:300]}")
        else:
            send(chat_id, f"❌ 失败：{filename}\n{str(e)[:300]}", reply_to=user_msg_id)
        log(f"fail: {filename} {e}")
        if os.path.exists(local_path):
            try:
                os.remove(local_path)
            except Exception:
                pass
    finally:
        with _lock:
            STATE["cancel"] = False

def worker():
    while True:
        job = Q.get()
        process_job(job)
        with _lock:
            STATE["queue"] = max(0, STATE["queue"] - 1)
        Q.task_done()

def status_text():
    with _lock:
        cur = STATE["current"]
        qn = STATE["queue"]
        done = STATE["done_count"]
    if not cur:
        return f"空闲 · 本次已入库 {done} 个 · 队列 {qn}"
    pct = (cur["got"] * 100.0 / cur["total"]) if cur.get("total") else 0
    return (f"当前：{cur['file']} ({cur['phase']})\n"
            f"{bar(pct)} {pct:.0f}% · {human(cur['got'])} / {human(cur['total'] or 0)} · 队列 {qn}")

def load_offset():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("offset", 0)
    except Exception:
        return 0

def save_offset(v):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump({"offset": v}, f)
    except Exception:
        pass

def main():
    threading.Thread(target=worker, daemon=True).start()
    offset = load_offset()
    log(f"bot started, offset={offset}, api={API}")
    while True:
        try:
            r = api("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message"]}, timeout=40)
            if not r.get("ok"):
                time.sleep(3)
                continue
            for u in r["result"]:
                offset = u["update_id"] + 1
                save_offset(offset)
                msg = u.get("message") or {}
                chat_id = msg.get("chat", {}).get("id")
                if not chat_id:
                    continue
                text = (msg.get("text") or "").strip().lower()
                if text.startswith("/status"):
                    send(chat_id, status_text())
                    continue
                if text.startswith("/cancel"):
                    with _lock:
                        if STATE["current"]:
                            STATE["cancel"] = True
                            send(chat_id, "已请求取消当前下载")
                        else:
                            send(chat_id, "当前没有任务")
                    continue
                if text.startswith("/start"):
                    send(chat_id, "已连接。直接把视频转发给我，我会下载后写入影音库。\n/status 查看进度 · /cancel 取消")
                    continue
                media = pick_media(msg)
                if not media:
                    if text:
                        send(chat_id, "只支持视频/视频文件。转发视频给我即可。")
                    continue
                file_id, size, filename, kind = media
                if size and size > MAX_BYTES:
                    send(chat_id, f"❌ 超过 2GB 上限：{human(size)}，本地 Bot API 无法下载。可以压缩后再发。")
                    continue
                with _lock:
                    STATE["queue"] += 1
                    qn = STATE["queue"]
                Q.put((chat_id, msg["message_id"], file_id, size, filename))
                send(chat_id, f"📥 已收到 {filename}（{human(size) if size else '大小未知'}），排队 {qn}")
        except KeyboardInterrupt:
            log("bye")
            break
        except Exception as e:
            log(f"loop error: {e}")
            time.sleep(2)

if __name__ == "__main__":
    main()
