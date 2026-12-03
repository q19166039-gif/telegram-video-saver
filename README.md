# Telegram 视频转发入库机器人

把 Telegram 里的视频转发给一个机器人，它就自动下载、写入你的 SMB 影音库目录，并触发 Jellyfin 扫描。全程在 Telegram 里能看到实时进度。

> 面向自建影音库（Jellyfin / Emby 等）场景。用本地 telegram-bot-api server 把官方 20MB 的上传/下载限制提到 2GB。

## 它解决什么问题

- 在手机 Telegram 里看到想收藏的视频，想直接进家里的影音库，而不是先下载到手机再传电脑。
- 官方 Bot API 对 `getFile` 下载限制 20MB，稍大一点的视频就直接下不动。
- 希望下载过程可见：百分比、速度、剩余时间，而不是干等。

## 工作流程

```
Telegram 客户端
   │  转发视频
   ▼
你的 bot（本脚本，长轮询 getUpdates）
   │  getFile
   ▼
本地 telegram-bot-api server（Docker，--local 模式）
   │  从 Telegram DC 拉取文件，落在容器内数据目录，先写 temp 再落 videos
   ▼
本脚本轮询容器内字节数 → 实时进度
   │  完成后 docker exec cat 管道读到本地
   ▼
smbclient 写入 SMB 共享（影音库目录）
   │
   ▼
Jellyfin API 触发媒体库扫描
```

关键设计：**下载不走 HTTP `/file` 端点**。`--local` 模式下 `getFile` 会阻塞到文件真正落地，`/file` 端点对未就绪文件会 404 或长时间阻塞，这是这套方案里最容易踩的坑（见「常见问题」）。

## 特性

- 实时进度：拉取百分比、速度、剩余时间，每 2.5 秒刷新同一条消息
- 队列串行处理，`/status` 查看当前任务与队列，`/cancel` 取消
- 文件名清洗：替换非法字符、限制长度，避免 SMB/Jellyfin 侧报错
- 断点偏移持久化到 `state.json`，重启不重复处理旧消息
- 支持 video、animation、以及 mime 为 video 的 document
- 单文件上限 2GB（本地 Bot API 的限制）

## 前置条件

- Linux 主机（在 Kali / Debian 上验证）
- Docker
- Python 3.8+（只用标准库，无第三方依赖）
- `smbclient`（Samba 客户端）
- 一个可写的 SMB 共享目录（影音库所在目录）
- Jellyfin（可选，仅用于自动扫描）

## 部署

### 1. 申请 api_id / api_hash

访问 <https://my.telegram.org> → API development tools，创建一个应用，记下 `api_id` 和 `api_hash`。

### 2. 创建机器人

在 Telegram 里找 [@BotFather](https://t.me/BotFather)，`/newbot`，拿到 `BOT_TOKEN`。

### 3. 启动本地 Bot API server

```bash
mkdir -p ~/tgbotapi-data

docker run -d --name tgbotapi --restart unless-stopped \
  -e TELEGRAM_API_ID=<你的 api_id> \
  -e TELEGRAM_API_HASH=<你的 api_hash> \
  -e TELEGRAM_LOCAL=1 \
  -v ~/tgbotapi-data:/var/lib/telegram-bot-api \
  -p 127.0.0.1:8081:8081 \
  aiogram/telegram-bot-api:latest
```

验证：

```bash
curl --noproxy '*' "http://127.0.0.1:8081/bot<你的 BOT_TOKEN>/getMe"
```

返回 `"ok":true` 即可。

两点说明：

- **必须把数据目录挂到宿主机**。否则文件只在容器内，脚本取不到；挂了之后脚本用 `docker exec` 读，绕开容器内文件 750/600 的权限限制。
- 端口只绑 `127.0.0.1`，不对外暴露。

### 4. 配置

```bash
cp .env.example .env
chmod 600 .env
```

编辑 `.env`，至少填 `BOT_TOKEN`、`SMB_HOST`、`SMB_AUTH`、`JF_PASS`。

### 5. 准备 SMB 共享与影音库

在文件服务器上加一个共享（示例为 Samba）：

```ini
[telegram]
   path = /media/downloads/telegram
   valid users = media
   force user = media
   force group = media
   writable = yes
```

Jellyfin 里新建一个媒体库，路径指向该共享的宿主目录；下载完成后脚本会调 `Library/Refresh` 自动扫描。

### 6. 运行

```bash
python3 bot.py
```

长期运行建议用 systemd：

```ini
[Unit]
Description=Telegram Video Saver
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/telegram-video-saver
ExecStart=/usr/bin/python3 -u bot.py
Restart=always
RestartSec=5
User=<运行用户>

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable --now telegram-video-saver
```

### 7. 使用

- 把视频**转发**给机器人（私聊或把它拉进群都可以，脚本按消息里的 chat_id 回复）
- `/status` 看进度，`/cancel` 取消当前任务
- 完成后机器人会回复「✅ 已入库」并给出耗时与扫描结果

## 配置项

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `BOT_TOKEN` | 是 | BotFather 给的 token |
| `API_BASE` | 否 | 本地 Bot API 地址，默认 `http://127.0.0.1:8081` |
| `CONTAINER` | 否 | 容器名，默认 `tgbotapi` |
| `DATA_DIR` | 否 | 容器内数据目录，默认 `/var/lib/telegram-bot-api/<TOKEN>` |
| `TMP_DIR` | 否 | 本地中转目录，默认 `/tmp/telegram-dl` |
| `SMB_HOST` | 是 | 形如 `//host/share` |
| `SMB_AUTH` | 是 | 形如 `user%password` |
| `JF_URL` | 否 | Jellyfin 地址 |
| `JF_USER` / `JF_PASS` | 否 | Jellyfin 账号，填了才会自动扫描 |

## 常见问题

**下载报 `HTTP Error 404` 或 `timed out`**

不要用 `http://127.0.0.1:8081/file/bot<TOKEN>/<file_path>` 下载。`--local` 模式下 `getFile` 本身会阻塞到文件落地，此时再请求 `/file` 端点，文件没就绪就 404，大文件流式读取中途卡住就超时。正确做法是：`getFile` 放到后台线程用长超时（本脚本 30 分钟），主线程轮询容器内字节数做进度，完成后 `docker exec cat` 读出来。

**进度一直是 0**

容器是 Alpine/BusyBox，`find` 不支持 `-printf`。统计字节要用 `find ... -exec stat -c %s {} +`。

**`Permission denied` 读容器内文件**

镜像以 `telegram-bot-api` 用户（uid 101）运行，数据目录 750、文件 600，普通用户进不去。用 `docker exec` 以容器内 root 读取即可。

**超过 2GB 的视频**

本地 Bot API 上限就是 2GB，超过会被拒绝。需要更大就得走用户账号（MTProto 客户端，上限 4GB），不在本项目范围。

**下载很慢**

速度取决于你到 Telegram DC 的链路。本项目只负责「能下、可见」，链路本身请自行优化。

## 安全

- `.env` 含 token、api_hash、SMB 密码、Jellyfin 密码，已在 `.gitignore` 中排除，**不要提交**
- token 一旦泄露，去 BotFather `/revoke` 重置
- Bot API server 只监听回环地址

## License

MIT
