"""Application language, selected once when the workspace starts."""

from PySide6.QtCore import QCoreApplication, QLibraryInfo, QTranslator

_messages = {}
_qt_translator = None


def set_language(language):
    global _messages, _qt_translator
    app = QCoreApplication.instance()
    if _qt_translator is not None:
        app.removeTranslator(_qt_translator)
        _qt_translator = None
    _messages = {}
    if language == "zh_CN":
        from .zh_cn import MESSAGES

        _messages = MESSAGES
        translator = QTranslator()
        if translator.load("qtbase_zh_CN", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
            app.installTranslator(translator)
            _qt_translator = translator


def is_chinese():
    return bool(_messages)


def add_options(combo, values):
    """Keep the source values as item data for settings, recipes and audio processing."""
    for value in values:
        combo.addItem(tr(str(value)), value)


def tr(source, *values):
    """Translate a UI literal before inserting filenames, numbers or other user data."""
    text = _messages.get(source, source)
    return text.format(*values) if values else text
