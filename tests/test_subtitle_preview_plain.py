from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QHeaderView

from core.subtitles import PostProcessSettings, SubtitleDocument
from gui.subtitle_table import (
    COL_END,
    COL_SOURCE,
    COL_START,
    COL_TRANSLATION,
    COLUMN_COUNT,
    COLUMN_TITLES,
    SubtitlePreviewTable,
    SubtitleTableModel,
)
from subforge_app.srt_parser import Subtitle


def test_preview_table_has_four_plain_columns_and_keeps_full_text(qtbot):
    long_source = "hello," + "原文" * 247
    long_translation = "译文" * 150
    subtitles = [
        Subtitle(1, "00:00:01,000", "00:00:02,500", long_source),
        Subtitle(2, "00:00:02,500", "00:00:03,000", "how are you"),
        Subtitle(3, "00:00:03,000", "00:00:04,000", "Ends with comma,"),
    ]
    document = SubtitleDocument(subtitles=subtitles)
    settings = PostProcessSettings(preserve_model_linebreaks=True)
    document.set_translation(1, long_translation, settings)
    document.set_translation(2, "", settings)

    table = SubtitlePreviewTable()
    qtbot.addWidget(table)
    model = SubtitleTableModel(table)
    table.setModel(model)
    model.set_document(document, settings)

    assert model.columnCount() == COLUMN_COUNT == 4
    assert COLUMN_TITLES == ("开始时间", "结束时间", "原文", "译文")
    assert model.data(model.index(0, COL_START), Qt.DisplayRole) == "00:00:01.000"
    assert model.data(model.index(0, COL_END), Qt.DisplayRole) == "00:00:02.500"
    assert model.data(model.index(0, COL_SOURCE), Qt.DisplayRole) == long_source
    assert model.data(model.index(0, COL_SOURCE), Qt.ToolTipRole) == long_source
    assert model.data(model.index(0, COL_TRANSLATION), Qt.DisplayRole) == long_translation
    assert model.data(model.index(0, COL_TRANSLATION), Qt.ToolTipRole) == long_translation

    for row in range(model.rowCount()):
        for column in (COL_SOURCE, COL_TRANSLATION):
            index = model.index(row, column)
            assert model.data(index, Qt.BackgroundRole) is None
            assert model.data(index, Qt.ForegroundRole) is None
        assert not table.isRowHidden(row)

    assert model.flags(model.index(1, COL_TRANSLATION)) & Qt.ItemIsEditable
    assert all(
        not table.isColumnHidden(column)
        for column in (COL_START, COL_END, COL_SOURCE, COL_TRANSLATION)
    )
    assert table.horizontalHeader().sectionResizeMode(COL_SOURCE) == QHeaderView.ResizeMode.Stretch
    assert table.horizontalHeader().sectionResizeMode(COL_TRANSLATION) == QHeaderView.ResizeMode.Stretch
