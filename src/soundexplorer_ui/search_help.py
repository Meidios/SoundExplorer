"""Shared, copyable search syntax for the file list and Create."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from . import theme
from .i18n import is_chinese, tr
from .icons import icon

EXAMPLE = 'ice hit, fire hit, explosion, magic impact -"dark magic"'
BILINGUAL_EXAMPLE = "木头，wood dur:<2s"


def add_search_help(field):
    action = field.addAction(icon("book"), QLineEdit.TrailingPosition)
    action.setObjectName("searchSyntax")
    action.setText(tr("Search syntax"))
    action.setToolTip(action.text())

    def show():
        owner = field.window()
        guide = owner.findChild(SearchHelp, options=Qt.FindDirectChildrenOnly)
        if guide is None:
            guide = SearchHelp(owner)
        guide.show()
        guide.raise_()
        guide.activateWindow()

    action.triggered.connect(show)


def _label(text, style=""):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setObjectName(style)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse | Qt.TextSelectableByKeyboard)
    return label


class SearchHelp(QDialog):
    """Stay open beside the workspace while the user edits the query."""

    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle(tr("Search syntax"))
        self.setWindowIcon(icon("book"))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(theme.INSET)
        example_text = BILINGUAL_EXAMPLE if is_chinese() else EXAMPLE
        example = QHBoxLayout()
        example.addWidget(_label(example_text, "supportHeading"), 1)
        copy = QPushButton(icon("copy"), tr("Copy"))
        copy.setAccessibleName(tr("Copy example"))
        copy.clicked.connect(lambda: QApplication.clipboard().setText(example_text))
        example.addWidget(copy)
        layout.addLayout(example)
        explanation = _bilingual_hint() if is_chinese() else _group_hint()
        layout.addWidget(_label(explanation, "guideBody"))

        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        body = QWidget()
        grid = QGridLayout(body)
        grid.setContentsMargins(14, 12, 14, 14)
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(8)
        grid.setColumnStretch(0, 5)
        grid.setColumnStretch(1, 6)
        row = 0
        for title, examples in _sections():
            if row:
                rule = QFrame()
                rule.setObjectName("supportDivider")
                rule.setFixedHeight(1)
                grid.addWidget(rule, row, 0, 1, 2)
                row += 1
            grid.addWidget(_label(title, "supportHeading"), row, 0, 1, 2)
            row += 1
            for query, meaning in examples:
                grid.addWidget(_label(query), row, 0, Qt.AlignTop)
                grid.addWidget(_label(meaning, "guideBody"), row, 1, Qt.AlignTop)
                row += 1
        grid.setRowStretch(row, 1)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        screen = parent.screen().availableGeometry()
        self.resize(min(max(640, self.fontMetrics().horizontalAdvance(example_text) + 180), screen.width() - 48),
                    min(680, screen.height() - 96))


def _bilingual_hint():
    return tr("You can search in Chinese or mix languages. This finds files under 2 seconds matching 木头 or wood.")


def _group_hint():
    return tr("Match any of the four groups. Exclusions and filters apply to every group.")


def _sections():
    filename = ("name:木头", tr("Find 木头 anywhere in a filename. Plain Chinese keywords also search descriptions and tags."))
    yield tr("Searching in Chinese"), (
        filename if is_chinese() else (BILINGUAL_EXAMPLE, _bilingual_hint()),
        ("金属撞击", tr("Enable Chinese to English in Advanced search to also match metal impact.")),
        ("2 秒以内的立体声金属撞击", tr("Enable Natural language in Advanced search to filter by duration and channels.")),
        ("空心木块敲击", tr("Use Bilingual terms to match Chinese descriptions against names and tags.")),
    )
    keywords = [
        ("ice hit", tr("Both words in any order. A space means AND by default.")),
        ('"ice hit"', tr("Adjacent words in this order. Keep commas inside quotes.")),
        ("ice hit, fire hit", tr("Either group. Also accepts a Chinese comma, | or OR.")),
        ('-far  -"dark magic"', tr("Exclude a word or phrase. NOT also works.")),
    ]
    if is_chinese():
        keywords.append((EXAMPLE, _group_hint()))
    yield tr("Keywords and phrases"), keywords
    yield tr("Personal"), (
        ('#foley  #"metal hit"  -#far', tr("Include both tags and exclude far. Also accepts personal:foley.")),
        ("@Red  @蓝色", tr("Red or blue. For red alone, use @红色 or color:Red.")),
        ("4*   4*+   4*-", tr("Exactly 4, at least 4, or at most 4 stars.")),
        ("4星以上", tr("At least 4 stars. Equivalent to rating:>=4.")),
        ("未评分", tr("Unrated files. Also accepts 0* or rating:0.")),
        ("hidden:yes", tr("Only hidden files. Use hidden:all to include visible files too.")),
        ("used:yes   heard:no", tr("Used before but never auditioned. Both accept yes or no.")),
    )
    yield tr("UCS and metadata"), (
        ("cat:WEAPONS  subcat:ARMOR", tr("Category and subcategory.")),
        ("catid:WEAPArmr  library:FOLEY", tr("CatID and library name.")),
        ("name:impact  tag:steel", tr("Filename and embedded keyword.")),
        ('artist:"Jane Doe"  -path:"old takes"', tr("Quote multi-word values. A minus excludes a field value.")),
        ("added:7d", tr("Added within the last seven days.")),
        ("missing:ucs", tr("No CatID. Also try missing:description or missing:keywords.")),
    )
    yield tr("Audio properties"), (
        ("fmt:WAV  channels:mono", tr("Format and channels. Use mono, stereo or a number.")),
        ("sr:>=96k  bits:24", tr("At least 96 kHz and 24-bit depth.")),
        ("dur:<2s", tr("File duration under 2 seconds. Use <, <=, =, >= or >.")),
    )
    yield tr("Takes"), (
        ("takes:>=5", tr("At least five takes per file. Use takes:2-8 for a range.")),
        ("take:200ms-1s", tr("At least one take lasting 200 ms to 1 second, before padding.")),
    )
