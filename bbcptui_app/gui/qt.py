"""The graphical version with Qt, through PySide6 or PyQt6."""

import functools
import html
import os
import shutil
import socket
import sys

try:
    from PySide6 import QtCore, QtGui, QtSvg, QtWidgets
except ImportError:
    from PyQt6 import QtCore, QtGui, QtSvg, QtWidgets

from .. import system
from ..panel import format_size
from ..preferences import FieldError
from ..remote import HostKeyProblem
from . import common
from .common import ACTIONS, COLUMNS, LOCAL, LOG_STYLES, QUEUE_COLUMNS, QUEUED, REMOTE, STATUS, TEXT_OPTIONS, TITLE, TRANSFER_OPTIONS, Presenter
from .icons import svg

Qt = QtCore.Qt
DRAG_TYPE = "application/x-bbcp-pane"
ROLE = Qt.ItemDataRole
FRACTION, PATH = ROLE.UserRole, ROLE.UserRole + 1


@functools.cache
def icon(name):
    renderer = QtSvg.QSvgRenderer(QtCore.QByteArray(svg(name).encode()))
    result = QtGui.QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        picture = QtGui.QPixmap(size, size)
        picture.fill(Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(picture)
        renderer.render(painter)
        painter.end()
        result.addPixmap(picture)
    return result


def is_dark(widget):
    return widget.palette().color(QtGui.QPalette.ColorRole.Base).lightness() < 128


class Files(QtCore.QAbstractTableModel):
    """The entries of one pane. Large folders need a model to stay quick."""

    def __init__(self, presenter, side, view):
        super().__init__(view)
        self.presenter, self.side, self.view = presenter, side, view
        self.entries, self.colors = [], {}

    def update(self):
        self.beginResetModel()
        self.entries = self.presenter.panels[self.side].entries
        self.colors = self.presenter.comparison(self.side)
        self.endResetModel()

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.entries)

    def columnCount(self, parent=None):
        return len(COLUMNS[self.side])

    def headerData(self, section, orientation, role=ROLE.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == ROLE.DisplayRole:
            return COLUMNS[self.side][section][1]
        return None

    def data(self, index, role=ROLE.DisplayRole):
        entry = self.entries[index.row()]
        if role == ROLE.DisplayRole:
            return self.presenter.file_cells(self.side, entry)[index.column()]
        if role == ROLE.DecorationRole and index.column() == 0:
            return icon(self.presenter.file_icon(entry))
        if role == ROLE.TextAlignmentRole and COLUMNS[self.side][index.column()][3]:
            return Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        if role == ROLE.BackgroundRole and entry.name in self.colors:
            return QtGui.QBrush(QtGui.QColor(common.COMPARISON[self.colors[entry.name]][is_dark(self.view)]))
        return None

    def flags(self, index):
        flags = super().flags(index)
        return flags | Qt.ItemFlag.ItemIsDragEnabled if index.isValid() else flags


class FileList(QtWidgets.QTreeView):
    def __init__(self, window, side):
        super().__init__()
        self.main, self.side = window, side
        self.files = Files(window.presenter, side, self)
        self.ahead = common.TypeAhead()
        # Opens the find bar of the pane.
        self.find = lambda: None
        self.setModel(self.files)
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setAllColumnsShowFocus(True)
        self.setSelectionMode(self.SelectionMode.ExtendedSelection)
        self.setEditTriggers(self.EditTrigger.NoEditTriggers)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.setDragDropMode(self.DragDropMode.DragDrop)
        self.setAcceptDrops(True)
        header = self.header()
        header.setSectionsClickable(True)
        header.setSortIndicatorShown(True)
        header.setStretchLastSection(True)
        for at, (_, _, width, _) in enumerate(COLUMNS[side]):
            header.resizeSection(at, width)
        header.sectionClicked.connect(lambda at: window.presenter.panels[side].sort_by(COLUMNS[side][at][0]))
        self.doubleClicked.connect(lambda index: window.presenter.open(side, self.files.entries[index.row()]))
        self.customContextMenuRequested.connect(self.open_menu)
        self.selectionModel().selectionChanged.connect(self.selected)

    def selected(self, *_):
        # Select All and ranges include the parent folder, which is only for opening.
        chosen = self.chosen()
        if len(chosen) > 1 and any(entry.name == ".." for entry in chosen):
            Flag = QtCore.QItemSelectionModel.SelectionFlag
            self.selectionModel().select(self.files.index(0, 0), Flag.Deselect | Flag.Rows)
        self.main.presenter.entered(self.side)

    def refresh(self):
        chosen = {entry.name for entry in self.chosen()}
        panel = self.main.presenter.panels[self.side]
        same = self.files.entries and getattr(self, "location", None) == panel.location
        self.location = panel.location
        top = self.verticalScrollBar().value()
        self.files.update()
        keys = [key for key, *_ in COLUMNS[self.side]]
        down = panel.reverse if panel.sort not in ("size", "date") else not panel.reverse
        self.header().setSortIndicator(keys.index(panel.sort), Qt.SortOrder.DescendingOrder if down else Qt.SortOrder.AscendingOrder)
        if not self.files.entries:
            return
        Flag = QtCore.QItemSelectionModel.SelectionFlag
        model = self.selectionModel()
        current = self.files.index(panel.index, 0)
        model.setCurrentIndex(current, Flag.NoUpdate)
        if same:
            # Keep what was selected, for as long as it is there.
            selection = QtCore.QItemSelection()
            for row, entry in enumerate(self.files.entries):
                if entry.name in chosen:
                    selection.select(self.files.index(row, 0), self.files.index(row, 0))
            model.select(selection, Flag.Select | Flag.Rows)
            self.verticalScrollBar().setValue(top)
        else:
            self.scrollTo(current)

    def chosen(self):
        model = self.selectionModel()
        return [self.files.entries[index.row()] for index in model.selectedRows()] if model else []

    def open_menu(self, point):
        self.main.presenter.entered(self.side)
        self.main.update_actions()
        menu = QtWidgets.QMenu(self)
        for name in common.FILE_MENU:
            menu.addAction(self.main.actions[name]) if name else menu.addSeparator()
        menu.exec(self.viewport().mapToGlobal(point))

    def focusInEvent(self, event):
        self.main.presenter.entered(self.side)
        super().focusInEvent(event)

    def keyPressEvent(self, event):
        presenter = self.main.presenter
        control = event.modifiers() & Qt.KeyboardModifier.ControlModifier
        if event.text() == "/" and not control or control and event.key() == Qt.Key.Key_F:
            self.find()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.currentIndex().isValid():
            entries = self.chosen()
            if len(entries) > 1:
                presenter.side = self.side
                presenter.run("transfer")
            else:
                presenter.open(self.side, self.files.entries[self.currentIndex().row()])
        elif event.key() == Qt.Key.Key_Backspace and presenter.panels[self.side].location:
            presenter.visit(self.side, "..")
        elif not self.jump(event):
            super().keyPressEvent(event)

    def jump(self, event):
        """Go to the next name that starts with what is typed."""
        text, Modifier = event.text(), Qt.KeyboardModifier
        if (event.modifiers() & (Modifier.ControlModifier | Modifier.AltModifier | Modifier.MetaModifier) or not text
                or not text.isprintable() or text == " " and not self.ahead.typing):
            return False
        at = self.ahead.find(text, [entry.name for entry in self.files.entries], self.currentIndex().row())
        if at is not None:
            self.go_to(at)
        return True

    def go_to(self, at):
        """Select only the row `at`, and show it."""
        index, Flag = self.files.index(at, 0), QtCore.QItemSelectionModel.SelectionFlag
        self.selectionModel().setCurrentIndex(index, Flag.ClearAndSelect | Flag.Rows)
        self.scrollTo(index)

    def startDrag(self, actions):
        entries = [entry for entry in self.chosen() if entry.name != ".."]
        if not entries:
            return
        data = QtCore.QMimeData()
        data.setData(DRAG_TYPE, str(self.side).encode())
        location = self.main.presenter.panels[self.side].location
        if not location.host:
            data.setUrls([QtCore.QUrl.fromLocalFile(location.child(entry.name).path) for entry in entries])
        drag = QtGui.QDrag(self)
        drag.setMimeData(data)
        drag.setPixmap(icon("file" if len(entries) == 1 else "folder").pixmap(32, 32))
        drag.exec(Qt.DropAction.CopyAction)

    def accepts(self, data):
        if data.hasFormat(DRAG_TYPE):
            return bytes(data.data(DRAG_TYPE)).decode() != str(self.side)
        return data.hasUrls()

    def dragEnterEvent(self, event):
        event.acceptProposedAction() if self.accepts(event.mimeData()) else event.ignore()

    dragMoveEvent = dragEnterEvent

    def dropEvent(self, event):
        data, presenter = event.mimeData(), self.main.presenter
        if not self.accepts(data):
            event.ignore()
            return
        event.acceptProposedAction()
        if data.hasFormat(DRAG_TYPE):
            # Questions about existing files must wait until the drag is over.
            QtCore.QTimer.singleShot(0, lambda: presenter.transfer(True, 1 - self.side))
        else:
            paths = [url.toLocalFile() for url in data.urls() if url.isLocalFile()]
            presenter.guard(presenter.drop)(self.side, paths)


class FolderTree(QtWidgets.QTreeWidget):
    """All folders that are known. Opening one asks for those inside."""

    def __init__(self, window, side):
        super().__init__()
        self.main, self.side = window, side
        self.login = None
        self.setHeaderHidden(True)
        self.itemExpanded.connect(self.fill)
        self.itemClicked.connect(self.visit)
        self.itemActivated.connect(self.visit)

    def location(self, path):
        return common.Location(path, self.login or "")

    def node(self, parent, name, path):
        item = QtWidgets.QTreeWidgetItem([name]) if parent is None else QtWidgets.QTreeWidgetItem(parent, [name])
        item.setData(0, PATH, path)
        item.setIcon(0, icon("folder"))
        # Until it is opened, nobody knows whether anything is inside.
        item.setChildIndicatorPolicy(item.ChildIndicatorPolicy.ShowIndicator)
        return item

    def child(self, item, name):
        for at in range(item.childCount()):
            if item.child(at).text(0) == name:
                return item.child(at)
        path = item.data(0, PATH).rstrip("/") + "/" + name
        return self.node(item, name, path)

    def follow(self):
        """Show and select the folder that the list shows."""
        location = self.main.presenter.panels[self.side].location
        if location is None:
            self.clear()
            self.login = None
            return
        if self.login != location.host or not self.topLevelItemCount():
            self.clear()
            self.login = location.host
            for root in system.drives() if system.WINDOWS and not location.host else ["/"]:
                self.node(self, root, root)
        chain = common.parents(location.path)
        tops = [self.topLevelItem(at) for at in range(self.topLevelItemCount())]
        # A drive that appeared later, such as a USB stick.
        item = next((top for top in tops if top.data(0, PATH) == chain[0]), None) or self.node(self, chain[0], chain[0])
        for path in chain[1:]:
            item = self.child(item, path.rsplit("/", 1)[1])
            item.parent().setExpanded(True)
        names = [entry.name for entry in self.main.presenter.panels[self.side].everything if entry.is_directory]
        self.filled(item, location, names)
        self.setCurrentItem(item)
        self.scrollToItem(item)

    def fill(self, item):
        location = self.location(item.data(0, PATH))
        self.main.presenter.subfolders(location, functools.partial(self.filled, item, location))

    def filled(self, item, location, names):
        try:
            if location.host != (self.login or ""):
                return
            known = {item.child(at).text(0): item.child(at) for at in range(item.childCount())}
            open_folder = self.main.presenter.panels[self.side].location
            for name, child in known.items():
                on_the_way = open_folder and f"{open_folder.path}/".startswith(f"{child.data(0, PATH)}/")
                # A folder that cannot be listed may still have one that can.
                if name not in names and not on_the_way:
                    item.removeChild(child)
            # All at once: one by one takes seconds for thousands of folders.
            base = item.data(0, PATH).rstrip("/")
            item.addChildren([self.node(None, name, f"{base}/{name}") for name in names if name not in known])
            item.sortChildren(0, Qt.SortOrder.AscendingOrder)
            policy = item.ChildIndicatorPolicy
            item.setChildIndicatorPolicy(policy.ShowIndicator if item.childCount() else policy.DontShowIndicator)
            if open_folder and f"{open_folder.path}/".startswith(f"{location.path.rstrip('/')}/") and self.currentItem():
                # New entries above it have pushed the open folder out of view.
                self.scrollToItem(self.currentItem())
        except RuntimeError:
            # The tree was cleared while the answer was on its way.
            pass

    def visit(self, item, *_):
        self.main.presenter.entered(self.side)
        path = item.data(0, PATH)
        panel = self.main.presenter.panels[self.side]
        if panel.location and panel.location.path != path:
            self.main.presenter.browse(self.side, self.location(path))


class Progress(QtWidgets.QStyledItemDelegate):
    """Draws the status of a running transfer over a progress bar."""

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        size.setHeight(size.height() + 8)
        return size

    def paint(self, painter, option, index):
        fraction = index.data(FRACTION)
        if fraction is None:
            super().paint(painter, option, index)
            return
        area = option.rect.adjusted(2, 2, -2, -2)
        palette = option.palette
        painter.save()
        painter.setPen(palette.color(QtGui.QPalette.ColorRole.Mid))
        painter.setBrush(palette.color(QtGui.QPalette.ColorRole.Base))
        painter.drawRoundedRect(area, 3, 3)
        done = area.adjusted(1, 1, 0, 0)
        done.setWidth(int((area.width() - 1) * fraction))
        painter.fillRect(done, QtGui.QColor("#3f8f5a" if is_dark(option.widget) else "#9fdcae"))
        painter.setPen(palette.color(QtGui.QPalette.ColorRole.Text))
        painter.drawText(area.adjusted(6, 0, -4, 0), Qt.AlignmentFlag.AlignVCenter, index.data())
        painter.restore()


class QueueList(QtWidgets.QTreeWidget):
    def __init__(self, window, tab):
        super().__init__()
        self.main, self.tab, self.rows = window, tab, []
        self.setRootIsDecorated(False)
        self.setUniformRowHeights(True)
        self.setAllColumnsShowFocus(True)
        self.setSelectionMode(self.SelectionMode.ExtendedSelection)
        self.setHeaderLabels([name for name, _ in QUEUE_COLUMNS[tab]])
        for at, (_, width) in enumerate(QUEUE_COLUMNS[tab]):
            self.header().resizeSection(at, width)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.open_menu)
        self.itemDoubleClicked.connect(lambda *_: self.details())
        if tab == QUEUED:
            self.setItemDelegateForColumn(STATUS, Progress(self))

    def show_rows(self, rows):
        if [id(row.item) for row in rows] != [id(row.item) for row in self.rows]:
            chosen = {id(item) for item in self.chosen()}
            self.clear()
            self.addTopLevelItems([QtWidgets.QTreeWidgetItem(list(row.cells)) for row in rows])
            for at, row in enumerate(rows):
                self.topLevelItem(at).setTextAlignment(3, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                if id(row.item) in chosen:
                    self.topLevelItem(at).setSelected(True)
        self.rows = rows
        for at, row in enumerate(rows):
            item = self.topLevelItem(at)
            for column, text in enumerate(row.cells):
                if item.text(column) != text:
                    item.setText(column, text)
            item.setData(STATUS, FRACTION, row.fraction)

    def chosen(self):
        return [self.rows[index.row()].item for index in self.selectionModel().selectedRows() if index.row() < len(self.rows)]

    def details(self):
        for item in self.chosen()[:1]:
            self.main.show_text("Transfer", self.main.presenter.describe(item))

    def open_menu(self, point):
        presenter, items = self.main.presenter, self.chosen()
        menu = QtWidgets.QMenu(self)
        if self.tab == QUEUED:
            menu.addAction(self.main.actions["process"])
            menu.addSeparator()
            priorities = menu.addMenu(icon("priority"), "Set Priority")
            priorities.setEnabled(bool(items))
            for value, name in reversed(common.PRIORITIES.items()):
                priorities.addAction(name, functools.partial(presenter.prioritize, items, value))
        else:
            again = menu.addAction(icon("refresh"), "Reset and Requeue" if self.tab == common.FAILED else "Transfer Again",
                                   functools.partial(presenter.retry, items))
            again.setEnabled(bool(items))
        menu.addAction(icon("view"), "Details", self.details).setEnabled(len(items) == 1)
        menu.addSeparator()
        menu.addAction(icon("remove"), "Remove Selected", functools.partial(presenter.remove_transfers, items)).setEnabled(bool(items))
        menu.addAction(icon("delete"), "Remove All", lambda: presenter.remove_transfers([row.item for row in self.rows])).setEnabled(
            bool(self.rows))
        menu.exec(self.viewport().mapToGlobal(point))

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.main.presenter.remove_transfers(self.chosen())
        else:
            super().keyPressEvent(event)


class Pane(QtWidgets.QWidget):
    """One side: the path, the tree, the list, and a summary."""

    def __init__(self, window, side):
        super().__init__()
        self.main, self.side = window, side
        self.label = QtWidgets.QLabel("Local site:" if side == LOCAL else "Remote site:")
        self.path = QtWidgets.QComboBox()
        self.path.setEditable(True)
        self.path.setInsertPolicy(self.path.InsertPolicy.NoInsert)
        self.path.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
        self.path.lineEdit().returnPressed.connect(self.typed)
        self.path.activated.connect(lambda *_: self.typed())
        self.tree = FolderTree(window, side)
        self.files = FileList(window, side)
        # Find as you type, like / in a web browser.
        self.find = QtWidgets.QLineEdit()
        self.find.setPlaceholderText(common.FIND_HINT)
        self.find.setClearButtonEnabled(True)
        self.find.hide()
        self.find.textChanged.connect(lambda: self.search(0))
        self.find.installEventFilter(self)
        self.files.find = self.open_find
        self.summary = QtWidgets.QLabel()
        self.summary.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
        self.splitter = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.splitter.addWidget(self.tree)
        self.splitter.addWidget(self.files)
        self.splitter.setSizes([140, 300])
        self.splitter.setStretchFactor(1, 1)
        top = QtWidgets.QHBoxLayout()
        top.setContentsMargins(4, 2, 4, 0)
        top.addWidget(self.label)
        top.addWidget(self.path, 1)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        layout.addLayout(top)
        layout.addWidget(self.splitter, 1)
        layout.addWidget(self.find)
        layout.addWidget(self.summary)

    def open_find(self):
        self.find.show()
        self.find.setFocus()
        self.find.selectAll()

    def close_find(self):
        self.find.hide()
        self.files.setFocus()

    def eventFilter(self, watched, event):
        if watched is self.find and event.type() == QtCore.QEvent.Type.KeyPress:
            key, shift = event.key(), bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            if key == Qt.Key.Key_Escape:
                self.close_find()
            elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_F3):
                self.search(-1 if shift else 1)
            elif key in (Qt.Key.Key_Down, Qt.Key.Key_Up):
                self.search(1 if key == Qt.Key.Key_Down else -1)
            else:
                return False
            return True
        return super().eventFilter(watched, event)

    def search(self, step):
        """Go to the nearest name with what is in the find bar."""
        text = self.find.text()
        names = [entry.name for entry in self.files.files.entries]
        at = common.find_name(text, names, self.files.currentIndex().row(), step)
        # Red when nothing has it.
        self.find.setStyleSheet("QLineEdit { background: rgba(214, 69, 65, 0.35); }" if text and at is None else "")
        if at is not None:
            self.files.go_to(at)

    def typed(self):
        self.main.presenter.type_path(self.side, self.path.currentText())

    def show_location(self):
        location = self.main.presenter.panels[self.side].location
        path = location.path if location else ""
        if path:
            at = self.path.findText(path)
            if at >= 0:
                self.path.removeItem(at)
            self.path.insertItem(0, path)
        self.path.setEditText(path)
        self.path.setEnabled(self.side == LOCAL or location is not None)
        self.files.setEnabled(location is not None)


class SiteManager(QtWidgets.QDialog):
    def __init__(self, window, draft):
        super().__init__(window)
        self.main, self.draft = window, draft
        self.row = None
        self.loading = False
        self.setWindowTitle("Site Manager")
        self.resize(760, 460)
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.currentItemChanged.connect(lambda item, _: self.show_row(item))
        self.tree.itemDoubleClicked.connect(lambda *_: self.connect_site())
        self.fields, self.tabs = {}, QtWidgets.QTabWidget()
        for title, names in common.SITE_FIELDS:
            page = QtWidgets.QWidget()
            form = QtWidgets.QFormLayout(page)
            form.setFieldGrowthPolicy(form.FieldGrowthPolicy.ExpandingFieldsGrow)
            for name, label in names:
                field = QtWidgets.QLineEdit()
                field.setPlaceholderText(common.SITE_HINTS[name])
                field.textEdited.connect(functools.partial(self.edited, name))
                form.addRow(label, self.with_button(field) if name in common.FILE_FIELDS else field)
                self.fields[name] = field
            self.tabs.addTab(page, title)
        self.problem = QtWidgets.QLabel()
        self.problem.setWordWrap(True)
        self.problem.setStyleSheet("color: #d64541")
        buttons = QtWidgets.QGridLayout()
        self.buttons = {}
        for at, (name, work) in enumerate((("New site", self.new), ("New bookmark", self.bookmark), ("Rename", self.rename),
                                           ("Delete", self.delete), ("Duplicate", self.duplicate))):
            button = self.buttons[name] = QtWidgets.QPushButton(name)
            button.setAutoDefault(False)
            button.clicked.connect(work)
            buttons.addWidget(button, at // 2, at % 2)
        left = QtWidgets.QVBoxLayout()
        left.addWidget(QtWidgets.QLabel("Select entry:"))
        left.addWidget(self.tree, 1)
        left.addLayout(buttons)
        right = QtWidgets.QVBoxLayout()
        right.addWidget(self.tabs, 1)
        right.addWidget(self.problem)
        sides = QtWidgets.QHBoxLayout()
        sides.addLayout(left, 2)
        sides.addLayout(right, 3)
        box = QtWidgets.QDialogButtonBox()
        Role = box.ButtonRole
        self.connect_button = box.addButton("Connect", Role.YesRole)
        self.connect_button.setDefault(True)
        self.connect_button.clicked.connect(self.connect_site)
        box.addButton("OK", Role.AcceptRole).clicked.connect(lambda: self.save() and self.accept())
        box.addButton("Cancel", Role.RejectRole).clicked.connect(self.reject)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(sides, 1)
        layout.addWidget(box)
        if not draft.sites:
            draft.new()
        self.reload(draft.sites[-1] if len(draft.sites) > len(window.presenter.config.preferences.servers) else draft.sites[0])

    def with_button(self, field):
        """Put a button for choosing a file beside a field."""
        row = QtWidgets.QWidget()
        layout = QtWidgets.QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        self.browse = QtWidgets.QPushButton("Browse…")
        self.browse.setAutoDefault(False)
        self.browse.clicked.connect(self.choose_key)
        layout.addWidget(field, 1)
        layout.addWidget(self.browse)
        return row

    def choose_key(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Choose a private key", common.key_folder(self.row["key"]))
        if path:
            self.fields["key"].setText(common.short_path(path))
            self.edited("key", common.short_path(path))

    def reload(self, select=None):
        self.loading = True
        self.tree.clear()
        root = QtWidgets.QTreeWidgetItem(self.tree, ["My Sites"])
        root.setIcon(0, icon("folder"))
        chosen, parents = root, {}
        for at, (row, site) in enumerate(self.draft.rows()):
            parent = parents[id(site)] if site is not None else root
            item = QtWidgets.QTreeWidgetItem(parent, [self.draft.title(row)])
            item.setData(0, PATH, at)
            item.setIcon(0, icon("computer" if isinstance(row, dict) else "bookmark"))
            parents[id(row)] = item
            if row is select:
                chosen = item
        self.tree.expandAll()
        self.loading = False
        self.tree.setCurrentItem(chosen)
        self.show_row(chosen)

    def show_row(self, item):
        if self.loading:
            return
        at = item.data(0, PATH) if item else None
        self.row = None if at is None else self.draft.rows()[at][0]
        site = isinstance(self.row, dict)
        for name, field in self.fields.items():
            value = self.row[name] if site else getattr(self.row, name, "") if self.row and name in ("local", "remote") else ""
            field.setText(value)
            field.setEnabled(site)
        self.browse.setEnabled(site)
        for name in ("Rename", "Delete"):
            self.buttons[name].setEnabled(self.row is not None)
        self.buttons["Duplicate"].setEnabled(site)
        self.connect_button.setEnabled(self.row is not None)

    def edited(self, name, text):
        if isinstance(self.row, dict):
            self.row[name] = text
            self.problem.clear()

    def new(self):
        self.reload(self.draft.new())
        self.tabs.setCurrentIndex(0)
        self.fields["host"].setFocus()

    def duplicate(self):
        self.reload(self.draft.new(self.row))

    def bookmark(self):
        presenter = self.main.presenter

        def save(name):
            presenter.save_bookmark(name)
            mark = presenter.config.preferences.bookmarks[-1]
            self.draft.bookmarks.append(mark)
            self.reload(mark)

        self.main.ask("New bookmark", "Name for the two open folders:", presenter.bookmark_name, "Save",
                      presenter.guard(save), self)

    def rename(self):
        self.main.ask("Rename", "New name:", self.draft.title(self.row), "Rename",
                      lambda name: name.strip() and self.reload(self.draft.rename(self.row, name.strip())), self)

    def delete(self):
        self.draft.remove(self.row)
        self.reload()

    def save(self):
        try:
            return self.main.presenter.save_sites(self.draft) or True
        except FieldError as error:
            self.reload(error.site)
            if error.field in self.fields:
                self.tabs.setCurrentIndex(0 if error.field in dict(common.SITE_FIELDS[0][1]) else 1)
                self.fields[error.field].setFocus()
            self.problem.setText(str(error))
        except common.ERRORS as error:
            self.problem.setText(str(error))
        return None

    def connect_site(self):
        if self.row is None:
            return
        at = next((at for at, site in enumerate(self.draft.sites) if site is self.row), None)
        servers = self.save()
        if servers:
            place = servers[at] if at is not None else self.row
            self.accept()
            self.main.presenter.open_place(place)


class Settings(QtWidgets.QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.presenter = window.presenter
        self.setWindowTitle("Settings")
        self.setMinimumWidth(560)
        form = QtWidgets.QFormLayout()
        self.choices = {}
        preferences = window.presenter.config.preferences
        for name, values, label, names, details in TRANSFER_OPTIONS:
            box = QtWidgets.QComboBox()
            for value in values:
                detail = details.get(value)
                box.addItem(str(names.get(value, value)) + (f" – {detail}" if detail else ""), value)
            box.setCurrentIndex(values.index(getattr(preferences, name)))
            form.addRow(f"{label}:", box)
            self.choices[name] = (box, values)
        self.texts = {}
        for name, label, hint, *_ in TEXT_OPTIONS:
            field = self.texts[name] = QtWidgets.QLineEdit(self.presenter.settings_text(name))
            field.setPlaceholderText(hint)
            field.setToolTip(hint)
            form.addRow(f"{label}:", field)
        self.problem = QtWidgets.QLabel()
        self.problem.setWordWrap(True)
        self.problem.setStyleSheet("color: #d64541")
        note = QtWidgets.QLabel("These apply to transfers that you add from now on.")
        Button = QtWidgets.QDialogButtonBox.StandardButton
        buttons = QtWidgets.QDialogButtonBox(Button.Ok | Button.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(self.problem)
        layout.addWidget(buttons)

    def accept(self):
        try:
            self.presenter.save_settings(
                {name: values[box.currentIndex()] for name, (box, values) in self.choices.items()},
                {name: field.text() for name, field in self.texts.items()})
        except common.ERRORS as error:
            self.problem.setText(str(error))
        else:
            super().accept()


class Conflicts(QtWidgets.QDialog):
    """Files that the destination has in another size, each with a check to overwrite it."""

    def __init__(self, window, title, text, conflicts):
        super().__init__(window)
        self.conflicts = conflicts
        self.setWindowTitle(title)
        self.resize(760, 460)
        label = QtWidgets.QLabel(text)
        label.setWordWrap(True)
        self.list = QtWidgets.QTreeWidget()
        self.list.setHeaderLabels(["File", "At destination", "At source", ""])
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        Item = Qt.ItemFlag
        for conflict in conflicts:
            item = QtWidgets.QTreeWidgetItem([
                conflict.path, format_size(conflict.existing), format_size(conflict.size),
                conflict.note])
            item.setFlags(Item.ItemIsEnabled | Item.ItemIsSelectable | Item.ItemIsUserCheckable)
            item.setCheckState(0, Qt.CheckState.Checked if conflict.replace else Qt.CheckState.Unchecked)
            for column in (1, 2):
                item.setTextAlignment(column, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.list.addTopLevelItem(item)
        header = self.list.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3):
            header.setSectionResizeMode(column, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        # Space checks or unchecks every selected file.
        self.list.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.list.installEventFilter(self)
        buttons = QtWidgets.QDialogButtonBox()
        Role = QtWidgets.QDialogButtonBox.ButtonRole
        buttons.addButton("Overwrite All", Role.AcceptRole).clicked.connect(lambda: self.finish(True))
        buttons.addButton("Keep All", Role.AcceptRole).clicked.connect(lambda: self.finish(False))
        go = buttons.addButton("Copy", Role.AcceptRole)
        go.clicked.connect(lambda: self.finish(None))
        go.setToolTip("Overwrite the checked files, and keep the others")
        go.setDefault(True)
        buttons.addButton(QtWidgets.QDialogButtonBox.StandardButton.Cancel).clicked.connect(self.reject)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(label)
        layout.addWidget(self.list, 1)
        layout.addWidget(buttons)

    def eventFilter(self, watched, event):
        if event.type() == QtCore.QEvent.Type.KeyPress and event.key() == Qt.Key.Key_Space:
            items = self.list.selectedItems()
            if items:
                state = Qt.CheckState.Unchecked if items[0].checkState(0) == Qt.CheckState.Checked else Qt.CheckState.Checked
                for item in items:
                    item.setCheckState(0, state)
                return True
        return super().eventFilter(watched, event)

    def finish(self, everything):
        for at, conflict in enumerate(self.conflicts):
            checked = self.list.topLevelItem(at).checkState(0) == Qt.CheckState.Checked
            conflict.replace = checked if everything is None else everything
        self.accept()


class Form(QtWidgets.QDialog):
    """Asks for the fields of a form. `save` gets the texts and may raise ValueError."""

    def __init__(self, parent, title, fields, values, save, logins=()):
        super().__init__(parent)
        self.save = save
        self.setWindowTitle(title)
        self.setMinimumWidth(580)
        self.form = QtWidgets.QFormLayout()
        self.form.setFieldGrowthPolicy(self.form.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.fields, self.choices = {}, {}
        for name, label, hint, choices in fields:
            if choices:
                field = QtWidgets.QComboBox()
                field.addItems([text for _, text in choices])
                self.choices[name] = [value for value, _ in choices]
                field.setCurrentIndex(self.choices[name].index(values[name]))
            elif name == "login":
                field = QtWidgets.QComboBox(editable=True)
                field.addItems(logins)
                field.setCurrentText(values[name])
                field.lineEdit().setPlaceholderText(hint)
            else:
                field = QtWidgets.QLineEdit(values[name])
                field.setPlaceholderText(hint)
                if name == "password":
                    field.setEchoMode(field.EchoMode.Password)
            field.setToolTip(hint)
            self.fields[name] = field
            self.form.addRow(f"{label}:", self.with_button(field) if name == "folder" else field)
        self.problem = QtWidgets.QLabel()
        self.problem.setWordWrap(True)
        Button = QtWidgets.QDialogButtonBox.StandardButton
        self.buttons = QtWidgets.QDialogButtonBox(Button.Ok | Button.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(self.form)
        layout.addWidget(self.problem)
        layout.addWidget(self.buttons)

    def with_button(self, field):
        row = QtWidgets.QWidget()
        layout = QtWidgets.QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        browse = QtWidgets.QPushButton("Browse…")
        browse.setAutoDefault(False)
        browse.clicked.connect(lambda: self.choose_folder(field))
        layout.addWidget(field, 1)
        layout.addWidget(browse)
        return row

    def choose_folder(self, field):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Choose the folder to watch", common.key_folder(f"{field.text()}/"))
        if path:
            field.setText(common.short_path(path))

    @property
    def values(self):
        return {name: self.choices[name][field.currentIndex()] if name in self.choices else
                field.currentText() if isinstance(field, QtWidgets.QComboBox) else field.text()
                for name, field in self.fields.items()}

    def tell(self, text, good=False):
        self.problem.setStyleSheet(f"color: {'#2f9e5b' if good else '#d64541'}")
        self.problem.setText(text)

    def attempt(self, work):
        """Show problems here. Returns whether there were none."""
        try:
            work(self.values)
            return True
        except FieldError as error:
            self.fields[error.field].setFocus()
            self.tell(str(error))
        except common.ERRORS as error:
            self.tell(str(error))
        return False

    def accept(self):
        if self.attempt(self.save):
            super().accept()


class SshKeys(QtWidgets.QDialog):
    """Makes an SSH key and puts it on servers, for people who never used ssh-keygen."""

    def __init__(self, window, servers):
        from .. import sshlib

        super().__init__(window)
        self.main, self.sshlib = window, sshlib
        self.path = sshlib.SSH_FOLDER / "id_ed25519"
        self.setWindowTitle("SSH Keys")
        self.resize(660, 500)
        intro = QtWidgets.QLabel(
            "A key lets bbcptui log in to servers without a password. Create one here, then put it on each server "
            "once, with your password for that server.")
        intro.setWordWrap(True)

        mine = QtWidgets.QGroupBox("Your key")
        self.where = QtWidgets.QLabel()
        self.where.setWordWrap(True)
        self.where.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.public = QtWidgets.QPlainTextEdit(readOnly=True)
        self.public.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        self.public.setMaximumHeight(90)
        self.create_button = QtWidgets.QPushButton("Create Key")
        self.copy_button = QtWidgets.QPushButton("Copy Public Key")
        folder = QtWidgets.QPushButton("Open Folder")
        for button, work in ((self.create_button, self.create), (self.copy_button, self.copy), (folder, self.open_folder)):
            button.setAutoDefault(False)
            button.clicked.connect(work)
        row = QtWidgets.QHBoxLayout()
        for button in (self.create_button, self.copy_button):
            row.addWidget(button)
        row.addStretch(1)
        row.addWidget(folder)
        note = QtWidgets.QLabel("The public key may be given to anyone, such as the administrator of a server. "
                                "The private key, the file without .pub, stays on this computer.")
        note.setWordWrap(True)
        layout = QtWidgets.QVBoxLayout(mine)
        for widget in (self.where, self.public):
            layout.addWidget(widget)
        layout.addLayout(row)
        layout.addWidget(note)

        server_box = QtWidgets.QGroupBox("Put your key on a server")
        self.server = QtWidgets.QComboBox(editable=True)
        for site in servers:
            self.server.addItem(f"{site.name} ({site.address})", (site.login, site.port))
        self.server.lineEdit().setPlaceholderText("user@host, or user@host:port")
        self.server.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
        self.server.setCurrentIndex(0 if servers else -1)
        self.password = QtWidgets.QLineEdit(echoMode=QtWidgets.QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText("Used once, and not saved")
        self.install_button = QtWidgets.QPushButton("Put Key on Server")
        self.install_button.setAutoDefault(False)
        self.install_button.clicked.connect(self.install)
        self.password.returnPressed.connect(self.install)
        form = QtWidgets.QFormLayout(server_box)
        form.setFieldGrowthPolicy(form.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.addRow("Server", self.server)
        form.addRow("Password", self.password)
        form.addRow("", self.install_button)

        self.status = QtWidgets.QLabel()
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.reject)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(intro)
        layout.addWidget(mine)
        layout.addWidget(server_box)
        layout.addWidget(self.status)
        layout.addStretch(1)
        layout.addWidget(box)
        self.refresh()

    def say(self, text, good=True):
        self.status.setStyleSheet("color: #3fa34d" if good else "color: #d64541")
        self.status.setText(text)

    def line(self):
        try:
            return self.sshlib.public_line(self.path) if self.path.exists() else ""
        except OSError as error:
            self.say(str(error), False)
            return ""

    def refresh(self):
        line = self.line()
        self.where.setText(f"Private key: {self.path}\nPublic key: {self.path}.pub" if line
                           else "You have no key yet. Create one, and bbcptui uses it from then on.")
        self.public.setPlainText(line)
        self.public.setVisible(bool(line))
        self.create_button.setVisible(not self.path.exists())
        self.copy_button.setEnabled(bool(line))
        self.install_button.setEnabled(bool(line))

    def create(self):
        comment = f"{os.environ.get('USERNAME') or os.environ.get('USER', '')}@{socket.gethostname()}".strip("@")
        try:
            self.sshlib.new_key(self.path, comment)
        except OSError as error:
            self.say(f"Could not create the key: {error}", False)
            return
        self.refresh()
        self.say("Created your key. Now put it on your servers.")

    def copy(self):
        QtWidgets.QApplication.clipboard().setText(self.public.toPlainText())
        self.say("Copied the public key.")

    def open_folder(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(self.path.parent)))

    def target(self):
        """The login and port that were chosen or typed."""
        index = self.server.currentIndex()
        if index >= 0 and self.server.currentText() == self.server.itemText(index):
            return self.server.itemData(index)
        text = self.server.currentText().strip()
        login, colon, port = text.rpartition(":")
        if not colon or not port.isdigit():
            login, port = text, None
        return login, int(port) if port else None

    def install(self):
        login, port = self.target()
        if "@" not in login or not login.split("@")[-1]:
            self.say("Enter the server as user@host, such as kim@files.example.com.", False)
            return
        if not self.password.text():
            self.say(f"Enter your password for {login}.", False)
            return
        line, password = self.public.toPlainText(), self.password.text()
        self.install_button.setEnabled(False)
        self.say(f"Connecting to {login}…")

        def done(_):
            self.password.clear()
            self.install_button.setEnabled(True)
            self.say(f"Your key is on {login} now. bbcptui logs in there without a password from now on.")

        def failed(error):
            self.install_button.setEnabled(True)
            if isinstance(error, HostKeyProblem):
                self.say("")
                self.main.presenter.ask_host_key(error, lambda: self.trusted(error))
            else:
                self.say(str(error), False)

        self.main.presenter.tasks.start(lambda: self.sshlib.install_key(login, port, line, password), done, failed)

    def trusted(self, problem):
        try:
            problem.trust()
        except OSError as error:
            self.say(f"Could not save the host key: {error}", False)
            return
        self.install()


class WatchedFolders(QtWidgets.QDialog):
    def __init__(self, window, control):
        super().__init__(window)
        self.main, self.control = window, control
        self.setWindowTitle("Watched Folders")
        self.resize(940, 520)
        self.summary = QtWidgets.QLabel()
        self.summary.setWordWrap(True)
        self.power = QtWidgets.QPushButton()
        self.power.setAutoDefault(False)
        self.power.clicked.connect(self.switch)
        top = QtWidgets.QHBoxLayout()
        top.addWidget(self.summary, 1)
        top.addWidget(self.power)
        self.list = QtWidgets.QTreeWidget()
        self.list.setRootIsDecorated(False)
        self.list.setAllColumnsShowFocus(True)
        self.list.setHeaderLabels([title for title, _ in common.WATCH_COLUMNS])
        for at, (_, width) in enumerate(common.WATCH_COLUMNS):
            self.list.header().resizeSection(at, width)
        self.list.itemDoubleClicked.connect(lambda *_: self.edit())
        self.list.currentItemChanged.connect(lambda *_: self.update_buttons())
        row, self.buttons = QtWidgets.QHBoxLayout(), {}
        for name, work in (("Add…", self.add), ("Edit…", self.edit), ("Pause", self.pause), ("Remove", self.remove),
                           ("Try Again", self.retry), ("Notifications…", self.notices)):
            button = self.buttons[name] = QtWidgets.QPushButton(name)
            button.setAutoDefault(False)
            button.clicked.connect(lambda _=False, work=work: work())
            if name == "Notifications…":
                row.addStretch(1)
            row.addWidget(button)
        self.recent = QtWidgets.QPlainTextEdit(readOnly=True)
        self.recent.setLineWrapMode(self.recent.LineWrapMode.NoWrap)
        box = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.reject)
        layout = QtWidgets.QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(self.list, 3)
        layout.addLayout(row)
        layout.addWidget(QtWidgets.QLabel("Recent:"))
        layout.addWidget(self.recent, 2)
        layout.addWidget(box)
        self.error = ""
        self.fill()
        self.timer = QtCore.QTimer(self, interval=1000)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

    @property
    def current(self):
        at = self.list.indexOfTopLevelItem(self.list.currentItem()) if self.list.currentItem() else -1
        return self.control.watches[at] if 0 <= at < len(self.control.watches) else None

    def fill(self, select=None):
        self.list.clear()
        for watch in self.control.watches:
            item = QtWidgets.QTreeWidgetItem(self.list, list(self.control.cells(watch)))
            item.setIcon(0, icon("watch"))
            if watch is select or self.list.currentItem() is None:
                self.list.setCurrentItem(item)
        self.refresh()

    def refresh(self):
        control = self.control
        control.refresh()
        for at, watch in enumerate(control.watches):
            for column, text in enumerate(control.cells(watch)):
                if self.list.topLevelItem(at).text(column) != text:
                    self.list.topLevelItem(at).setText(column, text)
                    self.list.topLevelItem(at).setToolTip(column, text)
        self.summary.setText(self.error or control.summary)
        self.summary.setStyleSheet("color: #d64541" if self.error or control.bad else "")
        if not self.main.presenter.tasks.running or self.power.isEnabled():
            self.power.setText("Turn Off" if control.running else "Turn On")
        recent = "\n".join(control.recent())
        if recent != self.recent.toPlainText():
            self.recent.setPlainText(recent)
        self.update_buttons()

    def update_buttons(self):
        watch = self.current
        for name in ("Edit…", "Pause", "Remove"):
            self.buttons[name].setEnabled(watch is not None)
        self.buttons["Pause"].setText("Resume" if watch and watch.paused else "Pause")
        self.buttons["Try Again"].setEnabled(self.control.running)

    def attempt(self, work):
        self.error = ""
        try:
            return work()
        except common.ERRORS as error:
            self.error = str(error)
        finally:
            self.refresh()

    def switch(self):
        control = self.control
        self.power.setEnabled(False)
        self.power.setText("One moment…")
        self.error = ""

        def done(error=None):
            self.error = str(error) if error else ""
            self.power.setEnabled(True)
            self.refresh()

        self.main.presenter.tasks.start(control.stop if control.running else control.start, lambda _: done(), done)

    def open_form(self, watch):
        saved = []
        form = Form(self, "Watched Folder", common.WATCH_FIELDS, self.control.form(watch),
                    lambda values: saved.append(self.control.save(watch, values)), self.control.logins)
        if form.exec():
            self.fill(saved[-1])

    def add(self):
        self.open_form(None)

    def edit(self):
        if self.current:
            self.open_form(self.current)

    def pause(self):
        new = self.attempt(lambda: self.control.toggle(self.current))
        self.fill(new)

    def remove(self):
        watch = self.current
        text = f"Stop watching “{watch.name}”? This deletes no files."
        Button = QtWidgets.QMessageBox.StandardButton
        if QtWidgets.QMessageBox.question(self, "Remove", text, Button.Yes | Button.Cancel, Button.Cancel) == Button.Yes:
            self.attempt(lambda: self.control.remove(watch))
            self.fill()

    def retry(self):
        self.attempt(self.control.retry)

    def notices(self):
        form = Form(self, "Notifications", common.NOTICE_FIELDS, self.control.notices(), self.control.save_notices)
        test = form.buttons.addButton("Send Test", form.buttons.ButtonRole.ActionRole)
        test.setAutoDefault(False)

        def finished(error=None):
            # The form may be closed by now.
            if form.isVisible():
                test.setEnabled(True)
                form.tell(str(error) if error else "The test was sent.", not error)

        def send(values):
            work = self.control.test_notices(values)
            test.setEnabled(False)
            form.tell("Sending…", True)
            self.main.presenter.tasks.start(work, lambda _: finished(), finished)

        test.clicked.connect(lambda: form.attempt(send))
        form.exec()


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, queue, config, history, state):
        super().__init__()
        self.setWindowTitle(TITLE)
        self.setWindowIcon(icon("app"))
        self.closing = False
        # The presenter reports problems while it starts, before there is a log.
        self.presenter = Presenter(self, queue, config, history, state)
        self.make_actions()
        self.make_menus()
        self.make_quickconnect()
        self.log = QtWidgets.QPlainTextEdit(readOnly=True, maximumBlockCount=2000)
        self.panes = [Pane(self, side) for side in (LOCAL, REMOTE)]
        self.middle = QtWidgets.QSplitter(Qt.Orientation.Horizontal)
        for pane in self.panes:
            self.middle.addWidget(pane)
        self.middle.setSizes([1, 1])
        self.queues = [QueueList(self, tab) for tab in range(3)]
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setTabPosition(self.tabs.TabPosition.South)
        self.tabs.setDocumentMode(True)
        for queue_list, name in zip(self.queues, ("Queued files", "Failed transfers", "Successful transfers")):
            self.tabs.addTab(queue_list, name)
        self.rows = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        for widget, stretch in ((self.log, 0), (self.middle, 1), (self.tabs, 0)):
            self.rows.addWidget(widget)
            self.rows.setStretchFactor(self.rows.count() - 1, stretch)
        self.rows.setSizes([90, 480, 160])
        self.setCentralWidget(self.rows)
        self.queue_state = QtWidgets.QLabel()
        self.statusBar().addPermanentWidget(self.queue_state)
        self.parts = {"show_quickconnect": self.quick, "show_log": self.log, "show_queue": self.tabs,
                      "show_local_tree": self.panes[LOCAL].tree, "show_remote_tree": self.panes[REMOTE].tree}
        self.resize(1180, 800)
        self.restore()
        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.presenter.tick)
        self.timer.start(common.TICK)

    # Building

    def make_actions(self):
        self.actions = {}
        for name, spec in ACTIONS.items():
            action = QtGui.QAction(spec.label, self)
            if spec.icon:
                action.setIcon(icon(spec.icon))
            if spec.shortcut:
                action.setShortcut(QtGui.QKeySequence(spec.shortcut))
                action.setToolTip(f"{spec.label.rstrip('…')} ({action.shortcut().toString(QtGui.QKeySequence.SequenceFormat.NativeText)})")
            action.setCheckable(spec.toggle)
            action.triggered.connect(functools.partial(self.run, name))
            self.actions[name] = action
        Role = QtGui.QAction.MenuRole
        self.actions["quit"].setMenuRole(Role.QuitRole)
        self.actions["settings"].setMenuRole(Role.PreferencesRole)
        self.actions["about"].setMenuRole(Role.AboutRole)

    def run(self, name, *_):
        # These keys also belong to text fields.
        focus = QtWidgets.QApplication.focusWidget()
        if name in ("delete", "rename") and isinstance(focus, QtWidgets.QLineEdit):
            return
        self.presenter.run(name)
        self.update_actions()

    def make_menus(self):
        for title, names in common.MENUS:
            menu = self.menuBar().addMenu(title)
            for name in names:
                menu.addAction(self.actions[name]) if name else menu.addSeparator()
            if title == "Bookmarks":
                menu.addSeparator()
                self.bookmark_menu, self.bookmark_start = menu, len(menu.actions())
        bar = self.addToolBar("Main")
        bar.setObjectName("main")
        bar.setMovable(False)
        bar.setIconSize(QtCore.QSize(22, 22))
        for name in common.TOOLBAR:
            bar.addAction(self.actions[name]) if name else bar.addSeparator()
        # The saved sites, without opening the Site Manager.
        button = bar.widgetForAction(self.actions["sites"])
        self.site_menu = QtWidgets.QMenu(self)
        button.setMenu(self.site_menu)
        button.setPopupMode(button.ToolButtonPopupMode.MenuButtonPopup)

    def make_quickconnect(self):
        self.addToolBarBreak()
        self.quick = self.addToolBar("Quickconnect")
        self.quick.setObjectName("quickconnect")
        self.quick.setMovable(False)
        self.quick_fields = []
        for label, width, hint in (("Host:", 220, ""), ("Username:", 130, ""), ("Port:", 60, "22")):
            field = QtWidgets.QLineEdit(placeholderText=hint)
            field.setMaximumWidth(width)
            field.returnPressed.connect(self.quickconnect)
            self.quick.addWidget(QtWidgets.QLabel(f" {label} "))
            self.quick.addWidget(field)
            self.quick_fields.append(field)
        button = QtWidgets.QToolButton()
        button.setText("Quickconnect")
        button.clicked.connect(self.quickconnect)
        self.recent_menu = QtWidgets.QMenu(self)
        self.recent_menu.aboutToShow.connect(self.fill_recent)
        button.setMenu(self.recent_menu)
        button.setPopupMode(button.ToolButtonPopupMode.MenuButtonPopup)
        self.quick.addWidget(QtWidgets.QLabel(" "))
        self.quick.addWidget(button)

    def quickconnect(self):
        self.presenter.quickconnect(*(field.text() for field in self.quick_fields))

    def fill_recent(self):
        self.recent_menu.clear()
        recent = self.presenter.state.values["recent"]
        for server in recent:
            name = f"{server['user']}@{server['host']}" if server["user"] else server["host"]
            self.recent_menu.addAction(name + (f":{server['port']}" if server["port"] else ""), functools.partial(
                self.presenter.quickconnect, server["host"], server["user"], server["port"]))
        if recent:
            self.recent_menu.addSeparator()
        self.recent_menu.addAction("Clear History", lambda: self.presenter.state.values.update(recent=[])).setEnabled(bool(recent))

    # What the presenter asks for

    def show_files(self, side):
        self.panes[side].files.refresh()
        self.panes[side].tree.follow()

    def show_location(self, side):
        self.panes[side].show_location()
        site, location = self.presenter.site, self.presenter.panels[REMOTE].location
        self.setWindowTitle(f"{site.name} - {site.address} - {TITLE}" if site and location else TITLE)

    def show_summary(self, side):
        self.panes[side].summary.setText(" " + self.presenter.summary(side))

    def show_messages(self, messages):
        for moment, text, style in messages:
            label, light, dark = LOG_STYLES[style]
            color = dark if is_dark(self.log) else light
            self.log.appendHtml(f'<span style="color:{color}; white-space:pre">{moment}  {label:<9} {html.escape(text)}</span>')
        bar = self.log.verticalScrollBar()
        bar.setValue(bar.maximum())

    def show_queue(self, tab, rows):
        self.queues[tab].show_rows(rows)
        name = ("Queued files", "Failed transfers", "Successful transfers")[tab]
        self.tabs.setTabText(tab, f"{name} ({len(rows)})" if rows else name)

    def show_status(self, text):
        self.queue_state.setText(f"{text} ")

    def show_bookmarks(self):
        for action in self.bookmark_menu.actions()[self.bookmark_start:]:
            self.bookmark_menu.removeAction(action)
        preferences = self.presenter.config.preferences
        for mark in preferences.bookmarks:
            self.bookmark_menu.addAction(icon("bookmark"), mark.name, functools.partial(self.presenter.open_place, mark))
        self.site_menu.clear()
        for server in preferences.servers:
            self.site_menu.addAction(icon("computer"), server.name, functools.partial(self.presenter.open_place, server))
        self.site_menu.setEnabled(bool(preferences.servers))

    def update_actions(self):
        for name, action in self.actions.items():
            action.setEnabled(self.presenter.enabled(name))
            if action.isCheckable():
                action.setChecked(self.presenter.checked(name))
        label = "Upload" if self.presenter.side == LOCAL else "Download"
        self.actions["transfer"].setText(label)
        self.actions["transfer"].setIcon(icon(label.lower()))
        self.actions["enqueue"].setIcon(icon(f"enqueue_{label.lower()}"))
        for name, part in self.parts.items():
            part.setVisible(self.presenter.checked(name))

    def selected(self, side):
        return self.panes[side].files.chosen()

    def set_clipboard(self, text):
        QtWidgets.QApplication.clipboard().setText(text)

    def open_file(self, path):
        problem = f"Could not open {path}: there is no application for this type of file"
        if not sys.platform.startswith("linux") or not shutil.which("xdg-open"):
            if not QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(path)):
                self.presenter.fail(problem)
            return
        # Qt would go through the desktop portal, which can wait on a question
        # the user never sees. xdg-open asks the desktop directly.
        process = QtCore.QProcess(self)
        process.setStandardOutputFile(QtCore.QProcess.nullDevice())
        process.setStandardErrorFile(QtCore.QProcess.nullDevice())

        def finished(code, _status):
            if code:
                self.presenter.fail(problem)
            process.deleteLater()

        process.finished.connect(finished)
        process.errorOccurred.connect(lambda error: error == QtCore.QProcess.ProcessError.FailedToStart and finished(1, None))
        process.start("xdg-open", [path])

    def ask(self, title, label, value, action, done, parent=None):
        dialog = QtWidgets.QInputDialog(parent or self)
        dialog.setWindowTitle(title)
        dialog.setLabelText(label)
        dialog.setTextValue(value)
        dialog.setOkButtonText(action)
        dialog.resize(420, dialog.height())
        if dialog.exec():
            done(dialog.textValue())

    def choose(self, title, text, choices, done):
        dialog = QtWidgets.QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setIcon(dialog.Icon.Question)
        dialog.setText(text)
        buttons = {dialog.addButton(label, dialog.ButtonRole.AcceptRole): value for value, label in choices}
        cancel = dialog.addButton("Cancel", dialog.ButtonRole.RejectRole)
        dialog.setDefaultButton(cancel)
        dialog.setEscapeButton(cancel)
        dialog.exec()
        choice = next((value for button, value in buttons.items() if button is dialog.clickedButton()
                       or button == dialog.clickedButton()), None)
        if choice:
            done(choice)

    def confirm(self, title, text, action, done):
        self.choose(title, text, (("yes", action),), lambda _: done())

    def resolve(self, title, text, conflicts, done):
        if Conflicts(self, title, text, conflicts).exec():
            done()

    def show_text(self, title, text):
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(720, 460)
        view = QtWidgets.QPlainTextEdit(text, readOnly=True)
        view.setFont(QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont))
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout = QtWidgets.QVBoxLayout(dialog)
        layout.addWidget(view)
        layout.addWidget(buttons)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.show()

    def open_sites(self, draft):
        SiteManager(self, draft).exec()

    def open_settings(self):
        Settings(self).exec()

    def open_watch(self, control):
        WatchedFolders(self, control).exec()

    def open_keys(self, servers):
        SshKeys(self, servers).exec()

    def later(self, work):
        QtCore.QTimer.singleShot(0, work)

    def close_window(self):
        self.close()

    # Sizes

    def restore(self):
        saved = self.presenter.state.values.get("qt", {})
        try:
            self.restoreGeometry(QtCore.QByteArray.fromBase64(saved["window"].encode()))
            for splitter, name in self.splitters():
                splitter.restoreState(QtCore.QByteArray.fromBase64(saved[name].encode()))
        except (KeyError, AttributeError, TypeError):
            pass
        self.update_actions()

    def splitters(self):
        return ((self.rows, "rows"), (self.middle, "middle"), (self.panes[LOCAL].splitter, "local"),
                (self.panes[REMOTE].splitter, "remote"))

    def closeEvent(self, event):
        question = None if self.closing else self.presenter.closing_question()
        if question:
            self.confirm("Quit", question, "Quit", lambda: setattr(self, "closing", True))
            if not self.closing:
                event.ignore()
                return
        encode = lambda data: bytes(data.toBase64()).decode()
        self.presenter.state.values["qt"] = {
            "window": encode(self.saveGeometry()), **{name: encode(part.saveState()) for part, name in self.splitters()}}
        self.presenter.state.save()
        self.timer.stop()
        event.accept()


def main(left, right, queue, config, history, state):
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
    application.setApplicationName(TITLE)
    application.setDesktopFileName("bbcptui")
    application.setWindowIcon(icon("app"))
    window = MainWindow(queue, config, history, state)
    window.presenter.open_first(left, right)
    window.show()
    window.presenter.tick()
    application.exec()
