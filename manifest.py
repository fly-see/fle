# manifest.py
# Manifest 读写与状态管理。
# 结构：
# {
#   "files": {
#     "relative/path.pdf": {
#       "sha256": "....",
#       "size": 12345,
#       "targets": {
#         "baidu": {"status": "synced", "remote_id": "cloud-sync/relative/path.pdf"},
#         "notion": {"status": "synced", "remote_id": "page-id-xxx"},
#         "gitee": {"status": "synced", "remote_id": "commit-sha"},
#         "github": {"status": "synced", "remote_id": "commit-sha"}
#       }
#     }
#   },
#   "consecutive_failures": {"baidu": 0, "notion": 0, ...},
#   "alerted_targets": []   # 已经告警过的目标，避免重复刷屏
# }
import json
import os
import threading


class Manifest:
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.data = {"files": {}, "consecutive_failures": {}, "alerted_targets": []}
        self._load()

    def _load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except Exception:
                # manifest 损坏时不要 crash，保留空状态，下次会重新同步
                pass

    def save(self):
        with self.lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)

    def get_file(self, relpath):
        return self.data["files"].get(relpath)

    def upsert_file(self, relpath, sha256, size, target, status, remote_id=""):
        with self.lock:
            entry = self.data["files"].setdefault(relpath, {})
            entry["sha256"] = sha256
            entry["size"] = size
            entry.setdefault("targets", {})
            entry["targets"][target] = {"status": status, "remote_id": remote_id}

    def remove_target(self, relpath, target):
        with self.lock:
            entry = self.data["files"].get(relpath)
            if not entry:
                return
            entry.get("targets", {}).pop(target, None)
            # 所有目标都删除后，移除文件条目
            if not entry["targets"]:
                self.data["files"].pop(relpath, None)

    def all_relpaths(self):
        return list(self.data["files"].keys())

    def get_failures(self, target):
        return self.data["consecutive_failures"].get(target, 0)

    def set_failures(self, target, value):
        with self.lock:
            self.data["consecutive_failures"][target] = value

    def mark_alerted(self, target):
        with self.lock:
            if target not in self.data["alerted_targets"]:
                self.data["alerted_targets"].append(target)

    def clear_alerted(self, target):
        with self.lock:
            if target in self.data["alerted_targets"]:
                self.data["alerted_targets"].remove(target)

    def is_alerted(self, target):
        return target in self.data["alerted_targets"]
