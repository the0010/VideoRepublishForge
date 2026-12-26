from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PostProcessSettings:
    """译文后处理规则：保留模型换行或按视觉长度排版。"""

    preserve_model_linebreaks: bool = False
    target_visual_chars: int = 14
    hard_max_visual_chars: int = 18

    def __post_init__(self) -> None:
        if self.target_visual_chars <= 0 or self.hard_max_visual_chars <= 0:
            raise ValueError("断句长度必须大于 0")
        if self.target_visual_chars > self.hard_max_visual_chars:
            raise ValueError("断句目标不能大于断句上限")
