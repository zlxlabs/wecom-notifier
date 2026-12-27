"""
内容审核策略

实现三种审核策略：
1. BlockStrategy - 拒绝发送
2. ReplaceStrategy - 替换为[敏感词]
3. PinyinReverseStrategy - 拼音/字母倒置
"""
from abc import ABC, abstractmethod
from typing import List, Optional, Set, Tuple

from ..logger import get_logger
from .filter import SensitiveWordMatch

# 模块级别的 logger
logger = get_logger()
_DEFAULT_REPLACEMENT = "[敏感词]"


def _merge_overlaps(matches: List[SensitiveWordMatch]) -> List[Tuple[int, int, Set[str]]]:
    merged = []
    for match in sorted(matches, key=lambda match: match.start_pos):
        start, end = match.start_pos, match.end_pos
        if merged and start < merged[-1][1]:
            previous_start, previous_end, words = merged[-1]
            words.add(match.word)
            merged[-1] = (previous_start, max(previous_end, end), words)
        else:
            merged.append((start, end, {match.word}))
    return merged


class ModerationStrategy(ABC):
    """审核策略基类"""

    @abstractmethod
    def apply(self, content: str, matches: List[SensitiveWordMatch]) -> Optional[str]:
        """
        应用审核策略

        Args:
            content: 原始内容
            matches: 检测到的敏感词匹配列表

        Returns:
            Optional[str]: 处理后的内容，None表示拒绝发送
        """
        pass


class BlockStrategy(ModerationStrategy):
    """
    拒绝发送策略

    如果检测到敏感词，直接拒绝发送
    """

    def apply(self, content: str, matches: List[SensitiveWordMatch]) -> Optional[str]:
        """
        应用拒绝策略

        Args:
            content: 原始内容
            matches: 检测到的敏感词匹配列表

        Returns:
            None: 始终返回None，表示拒绝发送
        """
        if matches:
            logger.warning(f"Content blocked due to {len(matches)} sensitive word(s)")
            return None
        return content


class ReplaceStrategy(ModerationStrategy):
    """
    替换策略

    将敏感词替换为固定字符串 [敏感词]
    """

    def __init__(self, replacement: str = _DEFAULT_REPLACEMENT):
        """
        Args:
            replacement: 替换字符串（默认"[敏感词]"）
        """
        self.replacement = replacement

    def apply(self, content: str, matches: List[SensitiveWordMatch]) -> Optional[str]:
        """
        应用替换策略

        Args:
            content: 原始内容
            matches: 检测到的敏感词匹配列表

        Returns:
            str: 替换后的内容
        """
        if not matches:
            return content

        parts = []
        cursor = 0
        for start, end, _ in _merge_overlaps(matches):
            parts.extend((content[cursor:start], self.replacement))
            cursor = end
        parts.append(content[cursor:])

        logger.info(f"Replaced {len(matches)} sensitive word(s)")
        return "".join(parts)


class PinyinReverseStrategy(ModerationStrategy):
    """
    拼音/字母倒置策略

    - 中文：提取拼音首字母倒置
    - 英文：整个单词字母倒置
    - 倒置后不变或仍包含任意原命中词（忽略大小写）：替换为[敏感词]
    """

    def apply(self, content: str, matches: List[SensitiveWordMatch]) -> Optional[str]:
        """
        应用拼音倒置策略

        Args:
            content: 原始内容
            matches: 检测到的敏感词匹配列表

        Returns:
            str: 处理后的内容
        """
        if not matches:
            return content

        parts = []
        cursor = reversed_count = replaced_count = 0
        for start, end, words in _merge_overlaps(matches):
            original_word = content[start:end]
            updated = self._reverse_word(original_word)
            folded = updated.casefold()
            if folded == original_word.casefold() or any(word.casefold() in folded for word in words):
                updated = _DEFAULT_REPLACEMENT
                replaced_count += 1
            else:
                reversed_count += 1
            parts.extend((content[cursor:start], updated))
            cursor = end
        parts.append(content[cursor:])

        logger.info(f"Reversed {reversed_count} sensitive span(s); replaced {replaced_count} fallback span(s)")
        return "".join(parts)

    def _reverse_word(self, word: str) -> str:
        """
        倒置单个词

        处理逻辑：
        1. 识别连续的中文字符、英文字符、其他字符
        2. 分别处理：
           - 中文：提取拼音首字母并倒置
           - 英文：字母倒置
           - 其他：保持原样
        3. 合并结果

        Args:
            word: 原始词

        Returns:
            str: 倒置后的词
        """
        if not word:
            return word

        # 分段处理
        segments = self._segment_word(word)
        reversed_segments = []

        for seg_type, seg_text in segments:
            if seg_type == 'chinese':
                # 中文：拼音首字母倒置
                reversed_segments.append(self._reverse_chinese(seg_text))
            elif seg_type == 'english':
                # 英文：字母倒置
                reversed_segments.append(seg_text[::-1])
            else:
                # 其他：保持原样
                reversed_segments.append(seg_text)

        return ''.join(reversed_segments)

    def _segment_word(self, word: str) -> List[tuple]:
        """
        将词分段为连续的中文、英文、其他字符

        Args:
            word: 原始词

        Returns:
            List[tuple]: [(类型, 文本), ...]
        """
        segments = []
        current_type = None
        current_text = []

        for char in word:
            if '\u4e00' <= char <= '\u9fff':
                char_type = 'chinese'
            elif char.isalpha():
                char_type = 'english'
            else:
                char_type = 'other'

            if char_type == current_type:
                current_text.append(char)
            else:
                if current_text:
                    segments.append((current_type, ''.join(current_text)))
                current_type = char_type
                current_text = [char]

        # 添加最后一段
        if current_text:
            segments.append((current_type, ''.join(current_text)))

        return segments

    def _reverse_chinese(self, text: str) -> str:
        """
        处理中文：提取拼音首字母并倒置

        Args:
            text: 中文文本

        Returns:
            str: 拼音首字母倒置结果
        """
        # 延迟导入
        from pypinyin import lazy_pinyin

        # 获取拼音列表
        pinyin_list = lazy_pinyin(text)

        # 提取首字母
        initials = [py[0] for py in pinyin_list]

        # 倒置
        reversed_initials = initials[::-1]

        return ''.join(reversed_initials)


def create_strategy(strategy_name: str, **kwargs) -> ModerationStrategy:
    """
    创建审核策略

    Args:
        strategy_name: 策略名称 ("block" | "replace" | "pinyin_reverse")
        **kwargs: 策略参数

    Returns:
        ModerationStrategy: 策略实例

    Raises:
        ValueError: 未知的策略名称
    """
    if strategy_name == "block":
        return BlockStrategy()
    elif strategy_name == "replace":
        replacement = kwargs.get("replacement", _DEFAULT_REPLACEMENT)
        return ReplaceStrategy(replacement)
    elif strategy_name == "pinyin_reverse":
        return PinyinReverseStrategy()
    else:
        raise ValueError(f"Unknown strategy: {strategy_name}")
