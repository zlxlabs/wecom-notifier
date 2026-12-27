"""
敏感词加载器

从URL加载敏感词列表，支持本地缓存
"""
import hashlib
import json
import os
import tempfile
from datetime import datetime
from email.message import Message
from typing import List, Optional, Tuple
from urllib.parse import urlsplit, urlunsplit

import requests

from ..logger import get_logger


def _source_url_for_log(url: str) -> str:
    """定位词表来源而不暴露 userinfo、查询参数或片段。"""
    try:
        parts = urlsplit(url)
        if parts.scheme in ("http", "https") and parts.hostname:
            host = parts.netloc.rsplit("@", 1)[-1]
            return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        pass  # 无法解析时也不能把原始 URL 写到日志中。
    return "<invalid URL>"


class SensitiveWordLoader:
    """敏感词加载器"""

    def __init__(self, config: dict):
        """
        初始化加载器

        Args:
            config: 配置字典，包含：
                - sensitive_word_urls: List[str] - 敏感词URL列表
                - cache_dir: str - 缓存目录
                - url_timeout: int - URL请求超时（秒）
        """
        self.logger = get_logger()
        self.urls = tuple(config.get("sensitive_word_urls", []))
        self.cache_dir = config.get("cache_dir", ".wecom_cache")
        self.timeout = config.get("url_timeout", 10)
        # 按完整 URL 列表派生缓存键，不受配置中的 URL 顺序影响。
        sources = json.dumps(sorted(self.urls)).encode("utf-8")
        source_key = hashlib.sha256(sources).hexdigest()
        self.cache_file = os.path.join(self.cache_dir, f"sensitive_words_{source_key}.json")

    def load(self) -> List[str]:
        """
        加载敏感词列表

        只有所有 URL 均返回非空词表时才更新缓存；否则合并本次可用词与旧缓存。

        Returns:
            List[str]: 敏感词列表（去重、去空）
        """
        self.logger.info(f"Loading sensitive words from {len(self.urls)} URLs")

        words, complete = self._fetch_from_urls()
        if complete:
            try:
                self._save_cache(words)
            except OSError as error:
                self.logger.warning(
                    f"Failed to update sensitive word cache ({type(error).__name__}, errno={error.errno}); "
                    "using downloaded words"
                )
            self.logger.info(f"Successfully loaded {len(words)} sensitive words from URLs")
            return words

        cached_words = self._load_cache() or []
        available = sorted(set(words).union(cached_words))
        if not available:
            self.logger.error("No sensitive words from URLs or cache; content moderation will be disabled")
        elif cached_words:
            self.logger.info(f"Using {len(cached_words)} cached sensitive words alongside available downloads")
        return available

    def _fetch_from_urls(self) -> Tuple[List[str], bool]:
        """返回去重词表，以及所有已配置来源是否均可用。"""
        all_words = set()
        complete = bool(self.urls)
        for url in self.urls:
            try:
                response = requests.get(url, timeout=self.timeout)
                response.raise_for_status()
                # 不使用 requests 为 text/plain 推断的 ISO-8859-1。
                headers = Message()
                headers["Content-Type"] = response.headers.get("Content-Type", "")
                charset = headers.get_content_charset() or "utf-8-sig"
                content = response.content.decode(charset)
                if content.startswith("\ufeff"):
                    content = content[1:]
                words = self._parse_content(content)
            except (requests.RequestException, UnicodeError, LookupError) as error:
                # 请求异常正文可能再次带上未脱敏的 URL，只记录异常类型。
                self.logger.warning(f"Sensitive word source {_source_url_for_log(url)} failed "
                                    f"({type(error).__name__})")
                complete = False
                continue
            if not words:
                self.logger.warning(f"Sensitive word source {_source_url_for_log(url)} returned no words")
                complete = False
            all_words.update(words)
        return sorted(all_words), complete

    def _parse_content(self, content: str) -> List[str]:
        """
        解析敏感词文本内容

        规则：
        - 每行一个词
        - 去除空行
        - 去除行首行尾空格
        - 支持注释行（以#开头）

        Args:
            content: 文本内容

        Returns:
            List[str]: 敏感词列表
        """
        words = []
        for line in content.splitlines():
            line = line.strip()
            # 跳过空行和注释行
            if not line or line.startswith('#'):
                continue
            words.append(line)
        return words

    def _save_cache(self, words: List[str]):
        """仅发布已完整写入并关闭的同目录临时文件。"""
        os.makedirs(self.cache_dir, exist_ok=True)
        cache_data = {
            "version": "1.0",
            "last_update": datetime.now().isoformat(),
            "source_urls": self.urls,
            "word_count": len(words),
            "words": words
        }
        temporary = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.cache_dir, delete=False
        )
        try:
            with temporary:
                json.dump(cache_data, temporary, ensure_ascii=False, indent=2)
            os.replace(temporary.name, self.cache_file)
        finally:
            if os.path.exists(temporary.name):
                os.unlink(temporary.name)

    def _load_cache(self) -> Optional[List[str]]:
        """
        从缓存文件加载敏感词

        Returns:
            Optional[List[str]]: 敏感词列表，失败返回None
        """
        try:
            if not os.path.exists(self.cache_file):
                self.logger.debug("Cache file does not exist")
                return None

            with open(self.cache_file, 'r', encoding='utf-8') as f:
                cache_data = json.load(f)

            words = cache_data.get("words", [])
            last_update = cache_data.get("last_update", "unknown")
            self.logger.debug(f"Loaded {len(words)} words from cache (last update: {last_update})")

            return words

        except Exception as e:
            self.logger.error(f"Failed to load cache: {e}")
            return None
