# 多云端自动同步系统（multi-cloud-sync）

把「收件箱」里的任意格式文件**单向备份**到多个云目标：**百度网盘、Notion、Gitee、GitHub**（本地归档可选，ima 等更多目标预留扩展位）。

- **触发**：服务器开 WebDAV 收件箱，放 / 改 / 删文件自动同步；文件量小，`cron` 每 5 分钟轮询。
- **环境**：国内云主机（1 核 1G Ubuntu，磁盘 10-20GB），只做转发 + 触发，不长期存储。
- **原则**：原格式上传不转码；SHA-256 记 manifest + 定期抽查校验；删除传播；每目标独立 `try/except` + 重试 + 告警；`--dry-run` 干跑；Python 依赖越少越好。

---

## 1. 目录结构

```text
multi-cloud-sync/
├── config.yaml          # 配置模板（密钥、路径、目标开关）
├── sync_engine.py       # 主入口：扫描、比对、调度适配器、抽查
├── adapters.py          # 百度网盘 / Notion / Gitee / GitHub / 本地归档适配器
├── alerter.py           # Server酱 + 通用 webhook 告警
├── manifest.py          # manifest 读写与状态管理
├── requirements.txt     # PyYAML、requests
├── deploy.sh            # Ubuntu 一键部署脚本
└── README.md
```

运行时生成的目录（部署到 `/opt/cloud-sync/`）：

```text
/opt/cloud-sync/
├── config.yaml
├── sync_engine.py / adapters.py / alerter.py / manifest.py
├── state/               # manifest.json + git 工作副本
├── inbox/               # WebDAV 收件箱（rclone serve webdav 的 root）
├── archive_local/       # 本地归档（调试 / manifest 备份）
└── tmp/
```

---

## 2. 依赖

- Python 3.8+，仅两个三方库：`PyYAML`、`requests`
- `git`（Gitee/GitHub 目标）
- `rclone`（百度网盘目标，经 Alist 的 WebDAV）

```bash
sudo apt install -y python3 python3-pip git rclone
pip3 install PyYAML requests
```

---

## 3. 同步判定规则

| 情况 | 动作 |
|---|---|
| 文件在 inbox，且 SHA-256 与 manifest 该目标记录**不一致** | 上传 / 更新 |
| 文件在 manifest，但**已不在 inbox** | 删除传播（调各目标删除接口） |
| 文件在 inbox，且 SHA-256 与 manifest 该目标记录**一致** | 跳过 |
| 超过目标大小限制 | 跳过并记 `skipped`，不阻断其他目标 |

> 注意：SHA-256 记录在「文件条目」级别（`entry["sha256"]`），并非每个 target 各存一份。
> 一个文件一次运行内对所有启用目标同步到同一版本。

---

## 4. 各目标接入方式

| 目标 | 接入 | 大小限制 |
|---|---|---|
| 百度网盘 | `rclone` 经 Alist 暴露的 WebDAV 推送 | 无硬限制（流式） |
| Notion | 官方 API：文本直写页面 body；非文本无公开 URL 则跳过 | 文本按 1800 字符切块 |
| Gitee | `git clone --depth 1` → 复制 → commit → push | >10MB 跳过 |
| GitHub | 同上 | >10MB 跳过 |
| 本地归档 | 直接复制到 `archive_local/` | 无 |
| 其他（如 ima） | 预留适配器（当前未实现，按需扩展） | — |

---

## 5. 快速开始（本地测试）

```bash
cd multi-cloud-sync

# 1) 干跑，看计划
python3 sync_engine.py --config config.yaml --dry-run

# 2) 正式运行
python3 sync_engine.py --config config.yaml
```

只启用本地归档 + 本地 git 仓库的最小验证（不碰真实云）：

```bash
# 造一个本地 bare 仓库当 gitee/github 远端
git init -b main seed && (cd seed && echo hi > README.md && \
  git add . && git -c user.email=b@e.c -c user.name=b commit -m init)
git clone --bare seed remote.git && rm -rf seed
# 在 config.yaml 里把 gitee/github 的 remote_url 指向 remote.git 的绝对路径即可
```

---

## 6. 部署到服务器

```bash
# 把整个 multi-cloud-sync 目录上传到服务器后：
sudo bash deploy.sh
```

`deploy.sh` 会：装依赖 → 建目录 → 拷代码 → 建 WebDAV systemd 服务 → 打印需手动完成的步骤。

手动步骤清单（脚本末尾也会打印）：

1. **填写 `config.yaml`**：Notion token/parent_page_id、Gitee/GitHub remote_url/token。
2. **配置 rclone 百度网盘**（见下）。
3. **配置 cron**（每 5 分钟）：
   ```cron
   */5 * * * * cd /opt/cloud-sync && /usr/bin/python3 sync_engine.py --config /opt/cloud-sync/config.yaml >> /var/log/cloud-sync.log 2>&1
   ```
4. **安全加固**：改 WebDAV 密码；安全组只放行自己的 IP。

### 6.1 百度网盘（rclone + Alist WebDAV）

1. Alist 里添加百度网盘存储，挂载路径如 `/baidu`，记下 WebDAV 账号密码。
2. 服务器上创建 rclone remote：

   ```bash
   rclone config create baidu_alist webdav \
     url=http://127.0.0.1:5244/dav \
     vendor=other user=admin pass="$(rclone obscure '你的Alist密码')"
   ```

3. 验证：

   ```bash
   rclone lsd baidu_alist:
   rclone copyto /tmp/test.txt baidu_alist:cloud-sync/test.txt
   ```

> Alist 对百度网盘有 QPS 限制，适配器已内置 `--retries 3 --low-level-retries 3`，
> 并建议保持 cron 间隔 5 分钟；必要时再加 `--tpslimit 5`。

### 6.2 Notion

1. 在 [Notion Integrations](https://www.notion.so/my-integrations) 新建 integration，复制 token（新版 `ntn_` 或旧版 `secret_` 开头均可）。
2. 建一个父页面，`...` 菜单 → 「Connect to」选该 integration。
3. 父页面 URL 里的 32 位十六进制串即 `parent_page_id`。

### 6.3 Gitee / GitHub

- 建**私有**仓库，生成私人令牌（Gitee 勾 `projects`；GitHub 用 Fine-grained token 或 `repo` PAT）。
- 把 `remote_url` 与 `token` 写入 `config.yaml`。Gitee 还需填 `git_user`（你的 Gitee 用户名）。
- 当前适配器用 HTTPS + 令牌；也可改用 SSH deploy key（token 留空）。

---

## 7. 告警

- `config.yaml` 里配置 `alert.serverchan_sendkey`（Server酱）或 `alert.webhook_url`（通用 webhook，POST JSON `{"title","text"}`）。
- 每个目标独立计数 `consecutive_failures`，达到 `failure_alert_threshold`（默认 3）触发告警，并在恢复后自动清除告警标记、避免重复刷屏。

---

## 8. manifest 与数据一致性

- `state/manifest.json` 记录每个文件的 `sha256`、`size`、各目标 `status`/`remote_id`（commit sha / page id / 远端路径）。
- 写入用「临时文件 + `os.replace`」原子替换；损坏时自动回退空状态，不会 crash。
- 每次运行按 `spot_check_count` 随机抽查回读并比对哈希（百度网盘免费账号回读慢，可设 0）。

---

## 9. 常见坑（摘要）

| 平台 | 坑 | 对策 |
|---|---|---|
| 百度网盘 | Alist QPS 限制 / token 过期 / 回读慢 | `--retries`、cron 5min、`spot_check_count` 设小、定期检查 Alist 存储状态 |
| Notion | 429 限速 / token 被撤销 / 大文本 | 读 `Retry-After` 重试；失败告警；`.log` 等大文件移出 `text_extensions` |
| Gitee | 单文件 50MB、容量 0.5GB | 10MB 阈值跳过 git 平台 |
| GitHub | 单文件 100MB、推送频率 | 同上 |
| 通用 | manifest 损坏、远端已删 | 原子写 + 幂等删除（`--ignore-errors`、`archived:true` 可重复） |

---

## 10. 设计要点与安全性

- **每目标独立容错**：任一目标失败不影响其他目标，独立 `try/except` + 独立失败计数。
- **删除传播幂等**：远端已不存在时不会误报（`rclone deletefile --ignore-errors`、git「文件本就不存在」、Notion 重复 `archived`）。
- **`--dry-run` 不写盘**：干跑模式短路所有写操作，也不写 manifest。
- **Git 令牌安全**：令牌仅注入一次性认证 URL，clone 后立即清除 `.git/config` 里的凭证，日志与报错统一脱敏为 `***:***@`，不落盘、不外泄。
- **跨平台**：`relpath` 统一 `/` 分隔，兼容 Linux / Windows / git 命令。

> ⚠️ 请务必将包含令牌的 `config.yaml` 权限设为 `600`，且**不要把真实令牌提交进任何代码仓库**。

---

## 11. License

MIT License —— 详见 [LICENSE](LICENSE)。
