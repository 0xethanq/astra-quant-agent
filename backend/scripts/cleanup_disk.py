#!/usr/bin/env python3
"""
Disk Space & Log Cleanup Utility
Features:
- Monitor available disk storage on the server
- Automatically rotate and trim log files (max 10MB per log, keep last 3 archives)
- Clean up old temporary files and caches
- Alert if free disk space falls below safe threshold (< 3GB)
"""

import os
import logging
import shutil

_logger = logging.getLogger(__name__)
import glob
import subprocess
import datetime
import time

_BJ = datetime.timezone(datetime.timedelta(hours=8))

WORKSPACE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOGS_DIR = os.path.join(WORKSPACE_DIR, "logs")
MAX_LOG_SIZE_MB = 10
BACKUP_COUNT = 3
MIN_SAFE_DISK_GB = 3.0

def get_disk_status():
    total, used, free = shutil.disk_usage("/")
    total_gb = total / (1024 ** 3)
    used_gb = used / (1024 ** 3)
    free_gb = free / (1024 ** 3)
    percent_used = (used / total) * 100
    return {
        "total_gb": round(total_gb, 2),
        "used_gb": round(used_gb, 2),
        "free_gb": round(free_gb, 2),
        "percent_used": round(percent_used, 1),
        "is_low": free_gb < MIN_SAFE_DISK_GB
    }

def clean_logs():
    cleaned_files = []
    if not os.path.exists(LOGS_DIR):
        return cleaned_files

    for file_path in glob.glob(os.path.join(LOGS_DIR, "*.log")):
        try:
            size_mb = os.path.getsize(file_path) / (1024 * 1024)
            if size_mb > MAX_LOG_SIZE_MB:
                # 采用 copytruncate 方式轮转日志：先按序顺移历史归档并复制当前日志到 .1，
                # 再以 r+ 模式原地截断原文件。这样可保持原文件 inode 不变，
                # 使已打开该日志句柄的进程（如 uvicorn）继续无缝写入，
                # 避免直接重命名后新日志不再增长的问题。
                for i in range(BACKUP_COUNT - 1, 0, -1):
                    sfn = f"{file_path}.{i}"
                    dfn = f"{file_path}.{i+1}"
                    if os.path.exists(sfn):
                        shutil.move(sfn, dfn)
                shutil.copy2(file_path, f"{file_path}.1")
                with open(file_path, "r+") as fh:
                    fh.truncate(0)
                cleaned_files.append(f"Rotated {os.path.basename(file_path)} ({size_mb:.1f}MB)")
            
            # Remove any backup beyond BACKUP_COUNT
            for old_f in glob.glob(f"{file_path}.*"):
                try:
                    num = int(old_f.split(".")[-1])
                    if num > BACKUP_COUNT:
                        os.remove(old_f)
                        cleaned_files.append(f"Deleted excess backup {os.path.basename(old_f)}")
                except ValueError as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
        except Exception as e:
            cleaned_files.append(f"Rotation failed for {os.path.basename(file_path)}: {e}")

    return cleaned_files

def clean_system_caches():
    actions = []
    # 1. Clean npm cache (shell=False)
    npm_bin = shutil.which("npm")
    if npm_bin:
        try:
            subprocess.run([npm_bin, "cache", "clean", "--force"], shell=False, capture_output=True, timeout=10)
            actions.append("npm cache cleaned")
        except Exception as exc:
            _logger.debug("npm cache cleanup skipped: %s", exc)

    # 2. Clean temporary files in /tmp older than 2 days (pure Python, no shell=True)
    #    仅清理 /tmp 顶层匹配 astra-* 前缀的过期临时条目，
    #    避免误删同用户下的其他程序临时文件。
    try:
        tmp_dir = "/tmp"
        if os.path.isdir(tmp_dir):
            cutoff = time.time() - 2 * 86400
            for entry in os.scandir(tmp_dir):
                if not entry.name.startswith("astra-"):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    if st.st_mtime >= cutoff:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path, ignore_errors=True)
                    else:
                        os.unlink(entry.path)
                except OSError as exc:
                    _logger.debug("Ignored %s in %s: %s", type(exc).__name__, __name__, exc)
                    continue
            actions.append("stale /tmp/astra-* entries cleared")
    except Exception as exc:
        _logger.debug("stale /tmp cleanup skipped: %s", exc)

    return actions

def run_cleanup_and_check():
    disk = get_disk_status()
    log_actions = clean_logs()
    
    # If disk is getting tight (< 5GB), trigger deeper cache purge
    cache_actions = []
    if disk["free_gb"] < 5.0:
        cache_actions = clean_system_caches()

    report = {
        "timestamp": datetime.datetime.now(_BJ).isoformat(sep=" ", timespec="seconds"),
        "disk": disk,
        "log_rotations": log_actions,
        "cache_cleared": cache_actions
    }
    return report

if __name__ == "__main__":
    rep = run_cleanup_and_check()
    print(f"=== 存储与日志清理检查 [{rep['timestamp']}] ===")
    print(f"磁盘状态: 剩余 {rep['disk']['free_gb']} GB / 总计 {rep['disk']['total_gb']} GB (使用率: {rep['disk']['percent_used']}%)")
    if rep["log_rotations"]:
        print(f"日志轮转: {', '.join(rep['log_rotations'])}")
    else:
        print("日志状态: 正常 (文件大小均在 10MB 限制内)")
    if rep["disk"]["is_low"]:
        print("⚠️ 警告: 可用磁盘空间低于 3GB！")
