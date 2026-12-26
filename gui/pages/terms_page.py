"""构造术语配置和字幕检查卡片，由 SettingsPage 分类展示。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QDialog, QHBoxLayout, QLabel, QVBoxLayout, QWidget
from qfluentwidgets import (
    CheckBox,
    LineEdit,
    PrimaryPushButton,
    FluentIcon,
    PushButton,
    RadioButton,
    SettingCardGroup,
    SpinBox,
)

from core.subtitle_checks import DEFAULT_DICTIONARY_ID, discover_hunspell
from core.terms.presets import DEFAULT_PRESET_ID
from gui.components.responsive_widgets import ResponsiveComboBox, ResponsiveFlowLayout
from gui.fluent_dialogs import exec_modal
from gui.fluent_theme import apply_primary_button_style
from gui.native_title_bar import install_native_title_bar_sync
from gui.setting_cards import setting_card

if TYPE_CHECKING:  # pragma: no cover - 仅供类型标注，避免运行时循环 import
    from gui.main_window import MainWindow

#: 入口按钮的静止文案；检查进行中会临时换成"停止检查"，结束后复位到这里。
CHECK_SUBTITLES_LABEL = "检查字幕与人名..."


def _row(*widgets: QWidget) -> QWidget:
    """把一组控件放在一起，窄设置列中按原顺序换行。

    ``setting_card`` 会给每个传进去的控件之间插空隙并按 ``width`` 定宽；
    「导入 / 管理 / 计数」这类操作保留相邻关系与原控件身份。
    """
    holder = QWidget()
    layout = ResponsiveFlowLayout(holder, horizontal_spacing=8, vertical_spacing=6)
    layout.setContentsMargins(0, 0, 0, 0)
    policy = holder.sizePolicy()
    policy.setHeightForWidth(True)
    holder.setSizePolicy(policy)
    for widget in widgets:
        layout.addWidget(widget)
    return holder


class _PresetNameDialog(QDialog):
    def __init__(self, title: str, initial: str, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        install_native_title_bar_sync(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(QLabel("预设名称", self))
        self.name_edit = LineEdit(self)
        self.name_edit.setMaxLength(80)
        self.name_edit.setText(initial)
        self.name_edit.selectAll()
        layout.addWidget(self.name_edit)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = PushButton("取消", self)
        confirm = PrimaryPushButton("确定", self)
        apply_primary_button_style(confirm)
        cancel.clicked.connect(self.reject)
        confirm.clicked.connect(self._accept_nonempty)
        buttons.addWidget(cancel)
        buttons.addWidget(confirm)
        layout.addLayout(buttons)
        confirm.setDefault(True)

    def _accept_nonempty(self) -> None:
        if self.name_edit.text().strip():
            self.accept()


def ask_preset_name(parent: QWidget, title: str, initial: str = "") -> str | None:
    dialog = _PresetNameDialog(title, initial, parent)
    if exec_modal(dialog, "TermPresetNameDialog", parent) != QDialog.Accepted:
        return None
    return dialog.name_edit.text().strip()


def build_term_preset_group(main_window: "MainWindow") -> SettingCardGroup:
    """选择和管理完整的双表术语预设。"""
    group = SettingCardGroup("术语预设")
    main_window.term_preset_combo = ResponsiveComboBox()
    main_window.term_preset_combo.setMinimumWidth(180)
    main_window.btn_term_preset_create = PushButton("新建")
    main_window.btn_term_preset_copy = PushButton("复制")
    main_window.btn_term_preset_rename = PushButton("重命名")
    main_window.btn_term_preset_delete = PushButton("删除")
    for button in (
        main_window.btn_term_preset_create,
        main_window.btn_term_preset_copy,
        main_window.btn_term_preset_rename,
        main_window.btn_term_preset_delete,
    ):
        main_window._cap_button(button, 80)
    group.addSettingCard(
        setting_card(
            FluentIcon.DOCUMENT,
            "当前预设",
            "含替换表与专名表；切换只影响后续翻译",
            _row(
                main_window.term_preset_combo,
                main_window.btn_term_preset_create,
                main_window.btn_term_preset_copy,
                main_window.btn_term_preset_rename,
                main_window.btn_term_preset_delete,
            ),
        )
    )
    main_window._refresh_term_preset_controls()
    main_window.term_preset_combo.currentIndexChanged.connect(
        main_window._on_term_preset_selected
    )
    main_window.btn_term_preset_create.clicked.connect(
        main_window._on_create_term_preset
    )
    main_window.btn_term_preset_copy.clicked.connect(main_window._on_copy_term_preset)
    main_window.btn_term_preset_rename.clicked.connect(
        main_window._on_rename_term_preset
    )
    main_window.btn_term_preset_delete.clicked.connect(
        main_window._on_delete_term_preset
    )
    main_window.btn_term_preset_rename.setEnabled(
        main_window._current_term_preset_id != DEFAULT_PRESET_ID
    )
    main_window.btn_term_preset_delete.setEnabled(
        main_window._current_term_preset_id != DEFAULT_PRESET_ID
    )
    return group


def build_glossary_group(main_window: "MainWindow") -> SettingCardGroup:
    """字段替换：规则来源、启用开关、模式、以及进提示词的筛选阈值。"""
    group = SettingCardGroup("字段替换")

    main_window.btn_import_glossary = PushButton("导入...")
    main_window._cap_button(main_window.btn_import_glossary, 110)
    main_window.btn_import_glossary.setToolTip("支持 CSV / Excel，导入原文与译文的对应关系")
    main_window.btn_manage_glossary = PushButton("管理...")
    main_window._cap_button(main_window.btn_manage_glossary, 110)
    main_window.glossary_count_label = QLabel("规则: 0")
    main_window.glossary_count_label.setProperty("muted", True)
    group.addSettingCard(
        setting_card(
            FluentIcon.DICTIONARY,
            "替换规则",
            "",
            _row(
                main_window.btn_import_glossary,
                main_window.btn_manage_glossary,
                main_window.glossary_count_label,
            ),
        )
    )

    main_window.chk_use_glossary = CheckBox("启用字段替换")
    main_window.chk_use_glossary.setChecked(True)
    main_window.chk_use_glossary.setEnabled(False)
    group.addSettingCard(
        setting_card(
            FluentIcon.ACCEPT,
            "启用字段替换",
            "添加规则后可启用",
            main_window.chk_use_glossary,
        )
    )
    # 用户的显式勾选是持久化设置，不能被「当前规则数」派生覆盖。
    main_window.chk_use_glossary.toggled.connect(main_window._on_use_glossary_toggled)

    main_window.radio_prompt_only = RadioButton("仅提示词")
    main_window.radio_replace_only = RadioButton("仅处理替换")
    main_window.radio_pre_prompt_post = RadioButton("替换并提供翻译参考")
    main_window.radio_pre_prompt_post.setChecked(True)
    group.addSettingCard(
        setting_card(
            FluentIcon.TILES,
            "规则应用方式",
            "",
            _row(
                main_window.radio_prompt_only,
                main_window.radio_replace_only,
                main_window.radio_pre_prompt_post,
            ),
        )
    )

    # 提示词匹配设置：只控制字段替换规则，不影响专有名词表。
    main_window.chk_glossary_force_all = CheckBox("开启")
    main_window.chk_glossary_force_all.setChecked(False)
    group.addSettingCard(
        setting_card(
            FluentIcon.SEND_FILL,
            "强制全部放入提示词",
            "增加请求长度；不按相似度和字数筛选",
            main_window.chk_glossary_force_all,
        )
    )

    main_window.glossary_similarity_spin = SpinBox()
    main_window.glossary_similarity_spin.setRange(0, 100)
    main_window.glossary_similarity_spin.setValue(50)
    main_window.glossary_similarity_spin.setSuffix("%")
    main_window.glossary_similarity_spin.setAccessibleName("提示词匹配相似度")
    group.addSettingCard(
        setting_card(
            FluentIcon.SEARCH,
            "提示词匹配相似度",
            "只提供达到此相似度的规则",
            main_window.glossary_similarity_spin,
            width=170,
        )
    )

    main_window.glossary_min_chars_spin = SpinBox()
    main_window.glossary_min_chars_spin.setRange(0, 50)
    main_window.glossary_min_chars_spin.setValue(5)
    main_window.glossary_min_chars_spin.setAccessibleName("最小匹配字数")
    group.addSettingCard(
        setting_card(
            FluentIcon.UNIT,
            "最小匹配字数",
            "仅限制模糊匹配；完整词语精确命中不受限",
            main_window.glossary_min_chars_spin,
            width=170,
        )
    )

    main_window.chk_glossary_force_all.toggled.connect(
        main_window._on_glossary_force_all_toggled
    )
    main_window.btn_import_glossary.clicked.connect(main_window._on_import_glossary)
    main_window.btn_manage_glossary.clicked.connect(main_window._on_manage_glossary)

    return group


def build_proper_noun_group(main_window: "MainWindow") -> SettingCardGroup:
    """专有名词表：提示词独立筛选，同时充当拼写检查的完整已知名称表。"""
    group = SettingCardGroup("专有名词表")

    main_window.btn_import_proper_noun = PushButton("导入...")
    main_window._cap_button(main_window.btn_import_proper_noun, 110)
    main_window.btn_manage_proper_noun = PushButton("管理...")
    main_window._cap_button(main_window.btn_manage_proper_noun, 110)
    main_window.proper_noun_count_label = QLabel("专有名词: 0")
    main_window.proper_noun_count_label.setProperty("muted", True)
    group.addSettingCard(
        setting_card(
            FluentIcon.PEOPLE,
            "名词条目",
            "为翻译提供参考，并加入拼写检查已知名称",
            _row(
                main_window.btn_import_proper_noun,
                main_window.btn_manage_proper_noun,
                main_window.proper_noun_count_label,
            ),
        )
    )

    main_window.chk_use_proper_nouns = CheckBox("启用专有名词表 (仅提示词)")
    main_window.chk_use_proper_nouns.setChecked(True)
    main_window.chk_use_proper_nouns.setEnabled(False)
    group.addSettingCard(
        setting_card(
            FluentIcon.ACCEPT,
            "启用专有名词表",
            "仅供提示词参考，不直接替换；添加条目后可用",
            main_window.chk_use_proper_nouns,
        )
    )

    main_window.chk_proper_noun_force_all = CheckBox("开启")
    main_window.chk_proper_noun_force_all.setChecked(False)
    group.addSettingCard(
        setting_card(
            FluentIcon.SEND_FILL,
            "强制全部放入提示词",
            "增加请求长度；不按相似度和字数筛选",
            main_window.chk_proper_noun_force_all,
        )
    )

    main_window.proper_noun_similarity_spin = SpinBox()
    main_window.proper_noun_similarity_spin.setRange(0, 100)
    main_window.proper_noun_similarity_spin.setValue(50)
    main_window.proper_noun_similarity_spin.setSuffix("%")
    main_window.proper_noun_similarity_spin.setAccessibleName("专有名词提示词匹配相似度")
    group.addSettingCard(
        setting_card(
            FluentIcon.SEARCH,
            "提示词匹配相似度",
            "只提供达到此相似度的专有名词",
            main_window.proper_noun_similarity_spin,
            width=170,
        )
    )

    main_window.proper_noun_min_chars_spin = SpinBox()
    main_window.proper_noun_min_chars_spin.setRange(0, 50)
    main_window.proper_noun_min_chars_spin.setValue(5)
    main_window.proper_noun_min_chars_spin.setAccessibleName("专有名词最小匹配字数")
    group.addSettingCard(
        setting_card(
            FluentIcon.UNIT,
            "最小匹配字数",
            "仅限制模糊匹配；完整词语精确命中不受限",
            main_window.proper_noun_min_chars_spin,
            width=170,
        )
    )

    main_window.btn_import_proper_noun.clicked.connect(
        main_window._on_import_proper_noun
    )
    main_window.btn_manage_proper_noun.clicked.connect(
        main_window._on_manage_proper_noun
    )
    main_window.chk_proper_noun_force_all.toggled.connect(
        main_window._on_proper_noun_force_all_toggled
    )

    return group


def build_subtitle_check_group(main_window: "MainWindow") -> SettingCardGroup:
    """字幕检查：入口按钮 + 参与拼写判断的词典。"""
    group = SettingCardGroup("字幕检查")

    # 纯本地检查：不需要 API 配置，也不访问网络。
    main_window.btn_check_subtitles = PushButton(CHECK_SUBTITLES_LABEL)
    main_window._cap_button(main_window.btn_check_subtitles, 180)
    group.addSettingCard(
        setting_card(
            FluentIcon.SEARCH_MIRROR,
            "检查当前字幕",
            "本地检查重复与拼写；再次点击停止",
            main_window.btn_check_subtitles,
        )
    )
    main_window.btn_check_subtitles.clicked.connect(main_window._on_check_subtitles)

    group.addSettingCard(_build_dictionary_card(main_window))

    return group


def _build_dictionary_card(main_window: "MainWindow"):
    """参与拼写判断的 Hunspell 词典多选。

    候选来自旧版镜像与组件管理器的活动安装。非英语词典只会在用户勾选后启用。
    """
    holder = QWidget()
    layout = QVBoxLayout(holder)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(4)

    main_window._spell_dictionary_holder = holder
    main_window._spell_dictionary_layout = layout
    main_window.spell_dictionary_checks = {}
    refresh_hunspell_dictionary_controls(main_window)

    return setting_card(
        FluentIcon.LIBRARY,
        "参与拼写判断的词典",
        "至少保留一套；英式英语需选英式词典",
        holder,
    )


def refresh_hunspell_dictionary_controls(main_window: "MainWindow") -> None:
    """Re-discover installed dictionaries and rebuild their live checkboxes."""
    state = vars(main_window)
    holder = state.get("_spell_dictionary_holder")
    layout = state.get("_spell_dictionary_layout")
    if not isinstance(holder, QWidget) or not isinstance(layout, QVBoxLayout):
        return

    old_checks = state.get("spell_dictionary_checks", {})
    if not isinstance(old_checks, dict):
        old_checks = {}
    had_choices = bool(old_checks)
    checked_ids = {
        dictionary_id for dictionary_id, box in old_checks.items() if box.isChecked()
    }
    for box in old_checks.values():
        try:
            box.toggled.disconnect()
        except (RuntimeError, TypeError):
            pass
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.deleteLater()

    candidates, _ = discover_hunspell()
    if had_choices:
        selected_ids = checked_ids
    else:
        available_ids = {candidate.dictionary_id for candidate in candidates}
        selected_ids = (
            {DEFAULT_DICTIONARY_ID} if DEFAULT_DICTIONARY_ID in available_ids else set()
        )

    new_checks = {}
    for candidate in candidates:
        dictionary_id = candidate.dictionary_id
        box = CheckBox(dictionary_id)
        box.setChecked(dictionary_id in selected_ids)
        box.toggled.connect(
            lambda checked, name=dictionary_id: (
                main_window._on_spell_dictionary_toggled(name, checked)
            )
        )
        new_checks[dictionary_id] = box
        layout.addWidget(box)

    if not candidates:
        empty = QLabel(
            "未找到已安装词典，拼写检查会跳过\n请前往“工具与组件”下载 Hunspell 词典"
        )
        empty.setProperty("muted", True)
        empty.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        layout.addWidget(empty)

    main_window.spell_dictionary_checks = new_checks
    # 卡片右侧的控件是被挤着排的，这一列不定宽就会被压成只剩勾选框。
    holder.setFixedWidth(max(layout.sizeHint().width(), 200))
