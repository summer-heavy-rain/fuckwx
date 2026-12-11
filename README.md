# fuckwx — 微信「合并转发」直注 AI Coding 会话桥接器

打破微信封闭围墙：利用企业微信官方 **「微信客服 (`kf/sync_msg`)」** 原生支持接收个人微信 `merged_msg`（合并转发聊天记录 + 内嵌图片/附件）的合法通道，配合零第三方依赖的通用 **MCP Server**，让你在手机或电脑微信里随手点一下「合并转发」，当前正在进行的 **Antigravity / Claude Code / Cursor / Codex** 对话就能直接收到完整聊天记录与本地高清截图。

## 核心特性

- **100% 零封号 & 手机/电脑双端随时转**：在个人微信里表现为一个普通置顶联系人（如 `测试demo`），不注入内存、不破解本地数据库。
- **多层嵌套 `merged_msg` 递归剥洋葱**：完整保留群聊/私聊里每个同事的昵称、时间戳、文字，以及**合并记录里夹带的报错截图与文件**（自动调 `media/get` 拉取原图落盘）。
- **20 秒滑动窗口智能聚包**：连转多段记录 + 补发单张截图 + 补一句文字说明，自动合并进同一个 `#001` 编号。
- **零信任公钥加密落盘 & 私钥签名防删锁 (`X25519 + AES-256-GCM` & `Ed25519`)**：云服务器仅保存公钥（`E2EE_PUBLIC_KEY` 与 `OWNER_SIGN_PUBLIC_KEY`），所有文本与图片在内存中加密后才写入 SQLite 与磁盘——即便服务器 `root` 管理员打包拖走数据库和 `.env` 也无法解密一字一图；删除任何批次必须持有本机私钥签名（`wx_delete_batch`）。
- **跨所有 IDE 通用 MCP 注入**：`mcp_server/server.py` 自动用本机 `~/.fuckwx/config.json` 中的唯一私钥解密文本与原图到本地 `~/.fuckwx/media/`，供多模态模型直接 `read_file` 看图。
- **完全解耦，随时撤退到私人服务器**：所有企微凭证均由 `.env` 驱动，无任何业务硬编码。

## 目录结构

```text
fuckwx/
├── server/                 # 云端 FastAPI 回调验签、sync_msg 游标拆包、SQLite 队列与长轮询服务
├── mcp_server/             # 本地零依赖通用 stdio MCP Server (wx_pull_unread / wx_get_batch / wx_wait_next)
├── deploy/                 # Docker Compose 与 Nginx 反向代理片段
└── tests/                  # 加解密、多层嵌套解析、聚合入库与 MCP 协议单测
```

## 快速部署（云端中继）

1. 复制 `.env.example` 为 `.env` 并填入企微自建应用与回调参数：
   ```bash
   cp .env.example .env
   ```
2. 使用 Docker Compose 启动（默认监听 `127.0.0.1:18019`）：
   ```bash
   cd deploy && docker compose up -d --build
   ```
3. 在 Nginx HTTPS 站点中引入 `deploy/nginx-im-bridge.conf`，将 `https://<你的备案域名>/im-bridge/wecom/callback` 填入企微自建应用的「接收消息 -> 设置API接收」。

## 本地接入 MCP（通杀所有 Agent）

创建 `~/.fuckwx/config.json`（或直接通过 MCP `env` 传参）：

```json
{
  "server_url": "https://你的域名/im-bridge",
  "api_token": "你的_BRIDGE_API_TOKEN"
}
```

在 Claude Code / Cursor / Antigravity 的 `mcpServers` 中加入：

```json
{
  "mcpServers": {
    "fuckwx": {
      "command": "python",
      "args": ["D:/fuckwx/mcp_server/server.py"]
    }
  }
}
```

### 日常使用姿势
1. 微信多选与同事的对话 -> **合并转发** 给置顶的 `测试demo`（微信秒回 `📥 已入列 #001...`）。
2. 在当前正在进行的 AI Conversation 中直接说：**`看微信`** 或 **`结合 #001 改一下接口`**。
3. 微信端内置快捷口令：`/inbox`（查看未读队列）、`/new`（强制切新包）、`/drop`（撤回上一包）、`/help`。
