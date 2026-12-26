"""Small, reversible appearance recipes built from the existing preferences."""

from dataclasses import dataclass


@dataclass(frozen=True)
class AppearancePreset:
    key: str
    title: str
    description: str
    background_opacity: int
    surface_opacity: int
    blur_radius: int = 32


APPEARANCE_PRESETS = (
    AppearancePreset("soft", "柔和背景", "背景轻磨砂，卡片与导航柔和透出背景；优先使用已选图片。", 75, 85),
    AppearancePreset("image", "图片背景", "图片铺满窗口，卡片、表格和导航透出背景。", 35, 70),
)
