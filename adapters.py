# adapters.py
# 各目标适配器。统一接口：
#   upload(relpath, local_path, sha256) -> (status, remote_id, note)
#   delete(relpath, remote_id) -> (status, note)
#   readback(relpath, remote_id) -> bytes | None
#
# status 取值：synced / skipped / failed
# dry_run 由适配器在写操作前统一检查。

import os
import subprocess
import logging
import requests

logger = logging.getLogger("adapter")


class BaseAdapter:
    name = "base"

    def __init__(self, cfg, dry_run=False):
        self.cfg = cfg or {}
        self.dry_run = dry_run

    def upload(self, relpath, local_path, sha256):
        raise NotImplementedError

    def delete(self, relpath, remote_id):
        raise NotImplementedError

    def readback(self, relpath, remote_id):
        return None

    def _run(self, cmd, cwd=None, env=None, check=True, log_cmd=None):
        """安全执行外部命令，dry-run 时只打印。log_cmd 用于展示脱敏后的命令。"""
        shown = log_cmd if log_cmd is not None else " ".join(str(c) for c in cmd)
        if self.dry_run:
            logger.info("[DRY-RUN] %s", shown)
            return ""
        try:
            p = subprocess.run(
                cmd, cwd=cwd, env=env, capture_output=True,
                text=True, timeout=120,
            )
            if check and p.returncode != 0:
                raise RuntimeError(
                    f"命令失败 ({p.returncode}): {shown}\nSTDERR: {p.stderr[-500:]}"
                )
            return p.stdout
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"命令超时: {shown}")


class BaiduAdapter(BaseAdapter):
    """百度网盘：通过 Alist 暴露的 WebDAV，由 rclone 推送。"""
    name = "baidu"

    def __init__(self, cfg, dry_run=False):
        super().__init__(cfg, dry_run)
        self.remote = cfg["remote_name"]
        self.root = (cfg.get("remote_root") or "").strip("/")
        self.rclone = cfg.get("rclone_bin", "rclone")

    def _remote_path(self, relpath):
        relpath = relpath.replace(os.sep, "/")
        if self.root:
            return f"{self.remote}:{self.root}/{relpath}"
        return f"{self.remote}:{relpath}"

    def upload(self, relpath, local_path, sha256):
        remote_path = self._remote_path(relpath)
        try:
            self._run([self.rclone, "copyto", local_path, remote_path, "--retries", "3", "--low-level-retries", "3"])
            # rclone 返回成功即视为接口成功；如需回读校验由引擎的抽查负责
            return "synced", remote_path, ""
        except Exception as e:
            return "failed", "", str(e)

    def delete(self, relpath, remote_id):
        remote_path = remote_id or self._remote_path(relpath)
        try:
            # rclone deletefile 在文件不存在时返回非0，用 --ignore-errors 避免误报
            self._run([self.rclone, "deletefile", remote_path, "--ignore-errors"])
            return "deleted", ""
        except Exception as e:
            return "failed", str(e)

    def readback(self, relpath, remote_id):
        if self.dry_run:
            return None
        remote_path = remote_id or self._remote_path(relpath)
        try:
            p = subprocess.run(
                [self.rclone, "cat", remote_path],
                capture_output=True, timeout=60,
            )
            if p.returncode == 0:
                return p.stdout
        except Exception:
            pass
        return None


class NotionAdapter(BaseAdapter):
    """Notion：文本文件直写页面 body；非文本有公开 URL 作附件链接；否则跳过。"""
    name = "notion"
    API = "https://api.notion.com/v1"
    NOTION_VERSION = "2022-06-28"

    def __init__(self, cfg, dry_run=False):
        super().__init__(cfg, dry_run)
        self.token = cfg["token"]
        self.parent_page_id = cfg["parent_page_id"].replace("-", "")
        self.text_ext = set(cfg.get("text_extensions", []))
        self.uploadable_ext = set(cfg.get("uploadable_extensions", []))
        self.skip_unsupported = cfg.get("skip_unsupported", True)
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {self.token}",
            "Notion-Version": self.NOTION_VERSION,
            "Content-Type": "application/json",
        })

    def _ext(self, relpath):
        return os.path.splitext(relpath)[1].lower()

    def _create_page(self, title, children):
        """调用 Notion API 创建子页面。"""
        if self.dry_run:
            logger.info("[DRY-RUN] Notion 创建页面: %s", title)
            return "dry-page-id"
        url = f"{self.API}/pages"
        payload = {
            "parent": {"page_id": self.parent_page_id},
            "properties": {
                "title": {
                    "type": "title",
                    "title": [{"type": "text", "text": {"content": title[:2000]}}],
                }
            },
            "children": children,
        }
        r = self.session.post(url, json=payload, timeout=30)
        if r.status_code == 429:
            import time
            retry_after = int(r.headers.get("Retry-After", "5"))
            time.sleep(min(retry_after, 60))
            r = self.session.post(url, json=payload, timeout=30)
        r.raise_for_status()
        return r.json()["id"]

    def _text_children(self, content):
        """把文本切分成 ≤2000 字符的段落块。"""
        chunks = []
        step = 1800
        for i in range(0, len(content), step):
            chunks.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"type": "text", "text": {"content": content[i:i+step]}}]
                },
            })
        return chunks or [{
            "object": "block",
            "type": "paragraph",
            "paragraph": {"rich_text": [{"type": "text", "text": {"content": "(空文件)"}}]},
        }]

    def upload(self, relpath, local_path, sha256):
        ext = self._ext(relpath)
        title = os.path.basename(relpath)

        # 1) 文本类：直接写入页面
        if ext in self.text_ext:
            try:
                with open(local_path, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except Exception as e:
                return "failed", "", f"读取文本失败: {e}"
            try:
                page_id = self._create_page(title, self._text_children(content))
                return "synced", page_id, ""
            except Exception as e:
                return "failed", "", f"Notion 页面创建失败: {e}"

        # 2) 非文本：需求要求“有公开 URL 则作附件链接，否则跳过”
        # 这里没有公网 URL 生成能力，因此记录 skipped 并写明原因。
        # 若你希望尝试 Notion 文件上传（≤20MB），可在此分支扩展。
        if self.skip_unsupported:
            return "skipped", "", "非文本文件且无公开 URL，按需求跳过 Notion"
        return "skipped", "", "非文本文件无公开 URL"

    def delete(self, relpath, remote_id):
        if not remote_id:
            return "skipped", "无 remote_id，无法删除"
        try:
            if self.dry_run:
                logger.info("[DRY-RUN] Notion 归档页面: %s", remote_id)
                return "deleted", ""
            url = f"{self.API}/pages/{remote_id}"
            r = self.session.patch(
                url,
                json={"archived": True},
                timeout=30,
            )
            if r.status_code == 429:
                import time
                time.sleep(int(r.headers.get("Retry-After", "5")))
                r = self.session.patch(url, json={"archived": True}, timeout=30)
            r.raise_for_status()
            return "deleted", ""
        except Exception as e:
            return "failed", str(e)

    def readback(self, relpath, remote_id):
        if self.dry_run or not remote_id:
            return None
        try:
            url = f"{self.API}/blocks/{remote_id}/children?page_size=100"
            r = self.session.get(url, timeout=30)
            r.raise_for_status()
            texts = []
            for block in r.json().get("results", []):
                if block.get("type") == "paragraph":
                    for rt in block.get("paragraph", {}).get("rich_text", []):
                        texts.append(rt.get("plain_text", ""))
            return "".join(texts).encode("utf-8") if texts else None
        except Exception:
            return None


class GitAdapter(BaseAdapter):
    """Gitee / GitHub 共用 git 适配器：clone → 复制 → commit → push。"""
    name = "git"

    def __init__(self, cfg, dry_run=False, name="gitee"):
        super().__init__(cfg, dry_run)
        self.name = name
        self.repo_dir = cfg["repo_dir"]
        self.remote_url = cfg["remote_url"]
        self.branch = cfg.get("branch", "main")
        self.author_name = cfg.get("author_name", "cloud-sync-bot")
        self.author_email = cfg.get("author_email", "cloud-sync-bot@example.com")
        self.max_size = cfg.get("max_file_size", 10 * 1024 * 1024)
        self.token = (cfg.get("token") or "").strip()
        self._git_user = cfg.get("git_user", "")  # Gitee 需要用户名，GitHub 可留空

    def _env(self):
        env = os.environ.copy()
        env["GIT_AUTHOR_NAME"] = self.author_name
        env["GIT_AUTHOR_EMAIL"] = self.author_email
        env["GIT_COMMITTER_NAME"] = self.author_name
        env["GIT_COMMITTER_EMAIL"] = self.author_email
        # HTTPS 推送时不弹交互、不走系统凭据管理器，避免卡住
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "Never"
        return env

    def _auth_url(self):
        """把 token 注入 HTTPS URL 用于 clone/pull/push；无 token 或非 http(s) 则原样返回。"""
        if not self.token or not self.remote_url.startswith(("http://", "https://")):
            return self.remote_url
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(self.remote_url)
        # GitHub 用 x-access-token；Gitee 用真实用户名（无则尝试从路径推断）
        user = self._git_user
        if not user and "gitee.com" in parts.netloc:
            segs = [s for s in parts.path.split("/") if s]
            user = segs[0] if segs else "oauth2"
        if not user:
            user = "x-access-token"
        from urllib.parse import quote
        netloc = f"{quote(user, safe='')}:{quote(self.token, safe='')}@{parts.netloc}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))

    @staticmethod
    def _mask(text):
        """把 URL 中的 user:token@ 部分脱敏为 ***:***@。"""
        import re
        return re.sub(r"(https?://)[^/@\s]+:[^/@\s]+@", r"\1***:***@", str(text))

    def _log_cmd(self, cmd):
        return self._mask(" ".join(str(c) for c in cmd))

    def _scrub_remote(self):
        """clone 后把 .git/config 里的凭证 URL 还原为原始无凭证地址。"""
        git_cfg = os.path.join(self.repo_dir, ".git", "config")
        if not os.path.exists(git_cfg):
            return
        try:
            with open(git_cfg, "r", encoding="utf-8") as f:
                content = f.read()
            auth = self._auth_url()
            if auth != self.remote_url and auth in content:
                with open(git_cfg, "w", encoding="utf-8") as f:
                    f.write(content.replace(auth, self.remote_url))
                logger.info("已清除 %s 仓库配置中的临时凭证（不会落盘）", self.name)
        except Exception as e:
            logger.warning("清理 %s 凭证失败: %s", self.name, e)

    def _ensure_repo(self):
        if self.dry_run:
            logger.info("[DRY-RUN] git clone/pull %s -> %s", self.remote_url, self.repo_dir)
            return
        auth = self._auth_url()
        if not os.path.isdir(os.path.join(self.repo_dir, ".git")):
            os.makedirs(os.path.dirname(self.repo_dir), exist_ok=True)
            cmd = ["git", "clone", "--depth", "1", "--branch", self.branch, auth, self.repo_dir]
            self._run(cmd, env=self._env(), log_cmd=self._log_cmd(cmd))
            # clone 后立刻把 URL 里的凭证抹掉，防止明文进 .git/config
            self._scrub_remote()
        else:
            # pull 时临时带上凭证，origin 仍保留无凭证地址
            cmd = ["git", "pull", "--ff-only", auth, self.branch]
            self._run(cmd, cwd=self.repo_dir, env=self._env(), log_cmd=self._log_cmd(cmd))

    def _dest_path(self, relpath):
        return os.path.join(self.repo_dir, relpath)

    def upload(self, relpath, local_path, sha256):
        size = os.path.getsize(local_path)
        if size > self.max_size:
            return "skipped", "", f"文件 {size} 字节 > {self.max_size}，跳过 {self.name}"

        try:
            self._ensure_repo()
        except Exception as e:
            return "failed", "", f"仓库准备失败: {e}"

        dest = self._dest_path(relpath)
        if not self.dry_run:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            import shutil
            shutil.copy2(local_path, dest)

        try:
            self._run(["git", "add", "--", relpath], cwd=self.repo_dir, env=self._env())
            # 检查是否有变更
            status = self._run(["git", "status", "--porcelain", "--", relpath], cwd=self.repo_dir)
            if not status.strip() and not self.dry_run:
                # 没有变更，返回当前 HEAD 作为 remote_id
                head = self._run(["git", "rev-parse", "HEAD"], cwd=self.repo_dir).strip()
                return "synced", head, "无变更"
            if self.dry_run:
                logger.info("[DRY-RUN] git commit + push %s", relpath)
                return "dry-commit", "", ""
            self._run(["git", "commit", "-m", f"sync: {relpath}"], cwd=self.repo_dir, env=self._env())
            push_cmd = ["git", "push", self._auth_url(), f"HEAD:{self.branch}"]
            self._run(push_cmd, cwd=self.repo_dir, env=self._env(), log_cmd=self._log_cmd(push_cmd))
            head = self._run(["git", "rev-parse", "HEAD"], cwd=self.repo_dir).strip()
            return "synced", head, ""
        except Exception as e:
            return "failed", "", f"git 提交/推送失败: {e}"

    def delete(self, relpath, remote_id):
        try:
            self._ensure_repo()
        except Exception as e:
            return "failed", f"仓库准备失败: {e}"

        dest = self._dest_path(relpath)
        if not os.path.exists(dest):
            return "deleted", "文件本就不存在"
        if not self.dry_run:
            os.remove(dest)
        try:
            self._run(["git", "rm", "--cached", "--", relpath], cwd=self.repo_dir, env=self._env(), check=False)
            self._run(["git", "add", "-A"], cwd=self.repo_dir, env=self._env())
            if self.dry_run:
                logger.info("[DRY-RUN] git commit + push 删除 %s", relpath)
                return "deleted", ""
            self._run(["git", "commit", "-m", f"delete: {relpath}"], cwd=self.repo_dir, env=self._env())
            push_cmd = ["git", "push", self._auth_url(), f"HEAD:{self.branch}"]
            self._run(push_cmd, cwd=self.repo_dir, env=self._env(), log_cmd=self._log_cmd(push_cmd))
            return "deleted", ""
        except Exception as e:
            return "failed", f"git 删除失败: {e}"

    def readback(self, relpath, remote_id):
        if self.dry_run:
            return None
        try:
            self._ensure_repo()
            # push 走的是显式 URL，不会更新本地 origin/<branch> 引用；
            # 回读前显式 fetch 远端并刷新该引用，确保校验的是远端内容。
            auth = self._auth_url()
            fetch_cmd = ["git", "fetch", "--depth", "1", auth,
                         f"+HEAD:refs/remotes/origin/{self.branch}"]
            self._run(fetch_cmd, cwd=self.repo_dir, env=self._env(), log_cmd=self._log_cmd(fetch_cmd))
            p = subprocess.run(
                ["git", "show", f"origin/{self.branch}:{relpath}"],
                cwd=self.repo_dir, capture_output=True, timeout=60,
            )
            if p.returncode == 0:
                return p.stdout
        except Exception:
            pass
        return None


class LocalArchiveAdapter(BaseAdapter):
    """本地归档：把文件副本存到 archive_dir，用于调试和 manifest 备份。"""
    name = "local_archive"

    def __init__(self, cfg, dry_run=False):
        super().__init__(cfg, dry_run)
        self.archive_dir = cfg["archive_dir"]

    def upload(self, relpath, local_path, sha256):
        dest = os.path.join(self.archive_dir, relpath)
        if self.dry_run:
            logger.info("[DRY-RUN] 本地归档: %s -> %s", local_path, dest)
            return "synced", dest, ""
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            import shutil
            shutil.copy2(local_path, dest)
            return "synced", dest, ""
        except Exception as e:
            return "failed", "", str(e)

    def delete(self, relpath, remote_id):
        dest = remote_id or os.path.join(self.archive_dir, relpath)
        if self.dry_run:
            logger.info("[DRY-RUN] 本地归档删除: %s", dest)
            return "deleted", ""
        try:
            if os.path.exists(dest):
                os.remove(dest)
            return "deleted", ""
        except Exception as e:
            return "failed", str(e)

    def readback(self, relpath, remote_id):
        dest = remote_id or os.path.join(self.archive_dir, relpath)
        try:
            with open(dest, "rb") as f:
                return f.read()
        except Exception:
            return None
