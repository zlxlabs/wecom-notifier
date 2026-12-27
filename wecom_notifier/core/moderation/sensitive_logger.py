"""
敏感消息日志记录器

记录包含敏感词的消息，用于审计和追溯
"""
import json
import logging
import os
import threading
from datetime import datetime
from hashlib import sha256
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import List


_logger_init_lock = threading.Lock()


class _PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):
        # 首开和轮转共用此入口；创建时即为私有，不留 chmod 前的可读窗口。
        stream = open(self.baseFilename, self.mode, encoding=self.encoding,
                      opener=lambda path, flags: os.open(path, flags, 0o600))
        if os.name == "posix":
            try:
                os.fchmod(stream.fileno(), 0o600)
            except OSError:
                stream.close()
                raise
        return stream


class SensitiveMessageLogger:
    """
    敏感消息日志记录器

    使用JSON Lines格式记录包含敏感词的消息
    支持日志轮转，防止文件过大
    """

    def __init__(
        self,
        log_file: str = ".wecom_cache/moderation.log",
        max_bytes: int = 10 * 1024 * 1024,  # 10MB
        backup_count: int = 5
    ):
        """
        初始化日志记录器

        Args:
            log_file: 日志文件路径
            max_bytes: 单个日志文件最大字节数（默认10MB）
            backup_count: 保留的备份文件数量（默认5个）
        """
        self.log_file = log_file
        self.max_bytes = max_bytes
        self.backup_count = backup_count

        canonical_path = os.path.realpath(str(self.log_file))
        path_id = sha256(os.fsencode(canonical_path)).hexdigest()[:16]
        with _logger_init_lock:
            self.logger = logging.getLogger(f"wecom_notifier.sensitive_messages.{path_id}")
            self.logger.setLevel(logging.INFO)
            self.logger.propagate = False

            # 同一路径只有一个句柄负责写入和轮转，沿用活跃句柄的轮转配置。
            for handler in self.logger.handlers[:]:
                if isinstance(handler, RotatingFileHandler) and handler.baseFilename == canonical_path:
                    # 轮转期间 stream 也会短暂为 None，须持有处理器锁再检查。
                    with handler.lock:
                        if handler.stream is not None:
                            self.max_bytes = handler.maxBytes
                            self.backup_count = handler.backupCount
                            return
                    self.logger.removeHandler(handler)

            log_dir = Path(canonical_path).parent
            for directory in reversed((log_dir, *log_dir.parents)):
                try:
                    directory.mkdir(mode=0o700)
                except FileExistsError:
                    if not directory.is_dir():
                        raise
                else:
                    if os.name == "posix":
                        directory.chmod(0o700)
            handler = _PrivateRotatingFileHandler(
                canonical_path, maxBytes=max_bytes, backupCount=backup_count, encoding='utf-8'
            )
            handler.setFormatter(logging.Formatter('%(message)s'))
            self.logger.addHandler(handler)

    def log_sensitive_message(
        self,
        message_id: str,
        content: str,
        detected_words: List[str],
        strategy: str,
        msg_type: str
    ):
        """
        记录敏感消息

        Args:
            message_id: 消息ID
            content: 原始内容（完整）
            detected_words: 检测到的敏感词列表
            strategy: 应用的策略（block/replace/pinyin_reverse）
            msg_type: 消息类型（text/markdown_v2）
        """
        # 构造日志记录（JSON格式）
        log_entry = {
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            "message_id": message_id,
            "strategy": strategy,
            "msg_type": msg_type,
            "detected_words": detected_words,
            "original_content": content
        }

        # 写入日志（JSON Lines格式，每行一个JSON对象）
        self.logger.info(json.dumps(log_entry, ensure_ascii=False))

    def get_log_file_info(self) -> dict:
        """
        获取日志文件信息

        Returns:
            dict: 包含文件路径、大小等信息
        """
        info = {
            "log_file": self.log_file,
            "max_bytes": self.max_bytes,
            "backup_count": self.backup_count,
            "exists": os.path.exists(self.log_file),
        }

        if info["exists"]:
            info["current_size"] = os.path.getsize(self.log_file)
            info["current_size_mb"] = round(info["current_size"] / (1024 * 1024), 2)

        return info
