#!/usr/bin/env python3
# sync_engine.py
# 同步引擎主入口：扫描 → SHA-256 → 与 manifest 对比 → 分发 → 删除传播 → 抽查回读。
#
# 用法：
#   python3 sync_engine.py              # 正常同步
#   python3 sync_engine.py --dry-run    # 只打印，不执行任何写操作
#   python3 sync_engine.py --config /path/to/config.yaml

import os
import sys
import hashlib
import logging
import argparse
import random
import yaml

from manifest import Manifest
from alerter import Alerter
from adapters import (
    BaiduAdapter, NotionAdapter, GitAdapter, LocalArchiveAdapter
)

logger = logging.getLogger("sync")


def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)],
    )


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def scan_inbox(inbox_dir):
    """返回 {relpath: (abs_path, size, mtime)}。relpath 统一为 '/' 分隔。"""
    result = {}
    if not os.path.isdir(inbox_dir):
        return result
    for root, dirs, files in os.walk(inbox_dir):
        # 跳过隐藏目录
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for fn in files:
            if fn.startswith("."):
                continue
            abs_path = os.path.join(root, fn)
            relpath = os.path.relpath(abs_path, inbox_dir).replace(os.sep, "/")
            try:
                st = os.stat(abs_path)
                result[relpath] = (abs_path, st.st_size, st.st_mtime)
            except OSError:
                continue
    return result


def build_adapters(cfg, dry_run):
    adapters = {}
    if cfg.get("baidu", {}).get("enabled"):
        adapters["baidu"] = BaiduAdapter(cfg["baidu"], dry_run)
    if cfg.get("notion", {}).get("enabled"):
        adapters["notion"] = NotionAdapter(cfg["notion"], dry_run)
    if cfg.get("gitee", {}).get("enabled"):
        adapters["gitee"] = GitAdapter(cfg["gitee"], dry_run, name="gitee")
    if cfg.get("github", {}).get("enabled"):
        adapters["github"] = GitAdapter(cfg["github"], dry_run, name="github")
    if cfg.get("local_archive", {}).get("enabled"):
        adapters["local_archive"] = LocalArchiveAdapter(cfg["local_archive"], dry_run)
    return adapters


def record_result(manifest, relpath, sha256, size, target, status, remote_id, note, alerter, threshold):
    if status == "synced":
        manifest.upsert_file(relpath, sha256, size, target, "synced", remote_id)
        manifest.set_failures(target, 0)
        if manifest.is_alerted(target):
            manifest.clear_alerted(target)
    elif status == "skipped":
        # skipped 不改变已有同步状态，避免下次重复尝试；只记录日志
        logger.info("跳过 %s @ %s: %s", relpath, target, note)
    elif status == "failed":
        failures = manifest.get_failures(target) + 1
        manifest.set_failures(target, failures)
        logger.error("失败 %s @ %s (连续%d次): %s", relpath, target, failures, note)
        if failures >= threshold and not manifest.is_alerted(target):
            alerter.send(
                f"⚠️ 云同步目标连续失败: {target}",
                f"目标 `{target}` 已连续失败 {failures} 次。\n最后错误：{note}",
            )
            manifest.mark_alerted(target)


def main():
    setup_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    with open(args.config, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    general = cfg["general"]
    dry_run = args.dry_run
    if dry_run:
        logger.info("========== DRY-RUN 模式，不会执行任何写操作 ==========")

    manifest = Manifest(general["manifest_file"])
    alerter = Alerter(cfg.get("alert", {}))
    adapters = build_adapters(cfg, dry_run)
    threshold = general.get("failure_alert_threshold", 3)

    inbox_dir = general["inbox_dir"]
    scan = scan_inbox(inbox_dir)

    # ---------- 1. 上传/更新 ----------
    for relpath, (abs_path, size, _mtime) in scan.items():
        try:
            sha256 = sha256_of(abs_path)
        except Exception as e:
            logger.error("计算哈希失败 %s: %s", relpath, e)
            continue

        entry = manifest.get_file(relpath)
        # 快照本轮开始前的已记录哈希。注意 entry 是 manifest 内部 dict 的引用，
        # 处理第一个目标后 upsert_file 会改写 entry["sha256"]，若直接用 entry["sha256"]
        # 比较，后续目标会被误判为"已同步"而跳过。故用 prev_sha 固定比较基准。
        prev_sha = (entry or {}).get("sha256")
        for target_name, adapter in adapters.items():
            target_state = (entry or {}).get("targets", {}).get(target_name, {})
            # 已同步且哈希一致 → 跳过；哈希记录在文件条目级别（非 target 级别）
            if target_state.get("status") == "synced" and prev_sha == sha256:
                continue

            logger.info("处理 %s -> %s", relpath, target_name)
            try:
                status, remote_id, note = adapter.upload(relpath, abs_path, sha256)
            except Exception as e:
                status, remote_id, note = "failed", "", f"适配器异常: {e}"
            record_result(manifest, relpath, sha256, size, target_name, status, remote_id, note, alerter, threshold)

        if not dry_run:
            manifest.save()

    # ---------- 2. 删除传播 ----------
    # 找出 manifest 中存在但 inbox 中已不存在的文件
    inbox_relpaths = set(scan.keys())
    for relpath in list(manifest.all_relpaths()):
        if relpath in inbox_relpaths:
            continue
        entry = manifest.get_file(relpath) or {}
        targets = entry.get("targets", {})
        for target_name, adapter in adapters.items():
            if target_name not in targets:
                continue
            logger.info("删除传播 %s @ %s", relpath, target_name)
            remote_id = targets[target_name].get("remote_id", "")
            try:
                status, note = adapter.delete(relpath, remote_id)
            except Exception as e:
                status, note = "failed", f"适配器异常: {e}"
            if status == "deleted":
                manifest.remove_target(relpath, target_name)
                manifest.set_failures(target_name, 0)
            elif status == "failed":
                failures = manifest.get_failures(target_name) + 1
                manifest.set_failures(target_name, failures)
                logger.error("删除失败 %s @ %s: %s", relpath, target_name, note)
                if failures >= threshold and not manifest.is_alerted(target_name):
                    alerter.send(
                        f"⚠️ 云同步删除连续失败: {target_name}",
                        f"目标 `{target_name}` 删除 `{relpath}` 连续失败 {failures} 次。\n最后错误：{note}",
                    )
                    manifest.mark_alerted(target_name)
        if not dry_run:
            manifest.save()

    # ---------- 3. 随机抽查回读校验 ----------
    spot_count = general.get("spot_check_count", 0)
    if spot_count > 0 and not dry_run:
        all_files = manifest.all_relpaths()
        if all_files:
            samples = random.sample(all_files, min(spot_count, len(all_files)))
            for relpath in samples:
                entry = manifest.get_file(relpath) or {}
                for target_name, adapter in adapters.items():
                    tstate = entry.get("targets", {}).get(target_name, {})
                    if tstate.get("status") != "synced":
                        continue
                    remote_id = tstate.get("remote_id", "")
                    data = adapter.readback(relpath, remote_id)
                    if data is None:
                        logger.warning("抽查回读不可用 %s @ %s（适配器不支持或读取失败）", relpath, target_name)
                        continue
                    actual = hashlib.sha256(data).hexdigest()
                    expected = entry.get("sha256", "")
                    if actual == expected:
                        logger.info("抽查通过 %s @ %s", relpath, target_name)
                    else:
                        logger.error("抽查哈希不一致 %s @ %s: 期望 %s 实际 %s", relpath, target_name, expected[:16], actual[:16])
                        alerter.send(
                            f"❌ 抽查哈希不一致: {relpath} @ {target_name}",
                            f"文件：{relpath}\n目标：{target_name}\n期望：{expected}\n实际：{actual}",
                        )

    if not dry_run:
        manifest.save()
    logger.info("同步完成。inbox 文件数=%d, manifest 文件数=%d", len(scan), len(manifest.all_relpaths()))


if __name__ == "__main__":
    main()
