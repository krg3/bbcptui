"""The graphical version with GTK 4."""

import functools

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from ..panel import format_size  # noqa: E402
from ..preferences import FieldError  # noqa: E402
from . import common  # noqa: E402
from .common import (  # noqa: E402
    ACTIONS, COLUMNS, LOCAL, LOG_STYLES, QUEUE_COLUMNS, QUEUED, REMOTE, STATUS, TEXT_OPTIONS, TITLE, TRANSFER_OPTIONS, Presenter,
)
from .icons import svg  # noqa: E402

if Gtk.check_version(4, 10, 0):
    raise ImportError("GTK 4.10 or later is needed")

DRAG_PREFIX = "bbcp-pane:"
QUEUE_NAMES = ("Queued files", "Failed transfers", "Successful transfers")
CSS = """
.bbcp-list > listview > row > cell { padding: 1px 6px; }
.bbcp-tree > row { padding: 0 4px; min-height: 20px; }
.bbcp-tool { padding: 4px 6px; min-height: 0; min-width: 0; }
.bbcp-problem { color: #d64541; }
.bbcp-lonely-light { background: %s; } .bbcp-lonely-dark { background: %s; }
.bbcp-different-light { background: %s; } .bbcp-different-dark { background: %s; }
progressbar.bbcp-progress > trough { min-width: 70px; }
progressbar.bbcp-progress > trough, progressbar.bbcp-progress > trough > progress { min-height: 6px; }
""" % (*common.COMPARISON["lonely"], *common.COMPARISON["different"])


@functools.cache
def texture(name, size):
    """An icon as a picture, or None without support for SVG."""
    try:
        stream = Gio.MemoryInputStream.new_from_bytes(GLib.Bytes.new(svg(name).encode()))
        picture = GdkPixbuf.Pixbuf.new_from_stream_at_scale(stream, size, size, True, None)
        return Gdk.Texture.new_for_pixbuf(picture)
    except GLib.Error:
        return None


def image(name, size=16):
    # Twice the size stays sharp on screens with high density.
    result = Gtk.Image.new_from_paintable(texture(name, size * 2))
    result.set_pixel_size(size)
    return result


def accelerator(shortcut):
    """Turn Ctrl+Shift+T into <Control><Shift>t."""
    *modifiers, key = shortcut.split("+")
    key = {"Del": "Delete", ".": "period"}.get(key, key if len(key) > 1 else key.lower())
    return "".join({"Ctrl": "<Control>", "Shift": "<Shift>"}[name] for name in modifiers) + key


def is_dark(widget):
    color = widget.get_color()
    return color.red + color.green + color.blue > 1.5


def margins(widget, size):
    for side in ("top", "bottom", "start", "end"):
        getattr(widget, f"set_margin_{side}")(size)
    return widget


def scrolled(child):
    result = Gtk.ScrolledWindow(child=child, hexpand=True, vexpand=True)
    result.set_has_frame(True)
    return result


def stacked(top, bottom, **options):
    """Two parts above each other, with a line to drag between them.

    A thin line also takes drags up to 12 pixels away from it. This would cover
    the headings of a list below, whose columns could then not be resized.
    """
    return Gtk.Paned(orientation=Gtk.Orientation.VERTICAL, start_child=top, end_child=bottom, vexpand=True,
                     wide_handle=True, **options)


def on_right_click(widget, work):
    click = Gtk.GestureClick(button=3)
    click.connect("pressed", lambda gesture, _count, x, y: work(gesture, x, y))
    widget.add_controller(click)


def on_text(widget, work):
    """Call `work(letter)` for what is typed without Ctrl or Alt."""
    def pressed(_controller, value, _code, state):
        held = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SUPER_MASK | Gdk.ModifierType.META_MASK
        letter = chr(Gdk.keyval_to_unicode(value))
        return not state & held and letter.isprintable() and bool(work(letter))

    keys = Gtk.EventControllerKey()
    keys.connect("key-pressed", pressed)
    widget.add_controller(keys)


def on_key(widget, work, with_state=False, capture=False):
    """Call `work(key)`, or `work(key, modifiers)`, for each key. It returns
    whether it used the key. With `capture`, before the widget inside."""
    keys = Gtk.EventControllerKey()
    if capture:
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
    keys.connect("key-pressed", lambda _controller, value, _code, state: bool(work(value, state) if with_state else work(value)))
    widget.add_controller(keys)


class Item(GObject.Object):
    """Carries a Python object through a GTK list."""

    __gsignals__ = {"updated": (GObject.SignalFlags.RUN_FIRST, None, ())}

    def __init__(self, value):
        super().__init__()
        self.value = value


class Table(Gtk.ColumnView):
    """A list with columns. Subclasses fill in the cells."""

    def __init__(self, columns):
        self.store = Gio.ListStore(item_type=Item)
        self.choice = Gtk.MultiSelection(model=self.store)
        super().__init__(model=self.choice, show_column_separators=False, reorderable=False)
        self.add_css_class("bbcp-list")
        for at, (title, width, right) in enumerate(columns):
            factory = Gtk.SignalListItemFactory()
            factory.connect("setup", self.setup_cell, at, right)
            factory.connect("bind", self.bind_cell, at)
            factory.connect("unbind", self.unbind_cell)
            column = Gtk.ColumnViewColumn(title=title, factory=factory, resizable=True)
            column.set_fixed_width(width)
            column.set_expand(at == len(columns) - 1)
            self.append_column(column)

    def setup_cell(self, _factory, cell, at, right):
        label = Gtk.Label(xalign=1 if right else 0, ellipsize=Pango.EllipsizeMode.END, single_line_mode=True)
        cell.set_child(self.make_cell(cell, at, label))

    def make_cell(self, _cell, _at, label):
        return label

    def bind_cell(self, _factory, cell, at):
        item = cell.get_item()
        self.fill_cell(cell.get_child(), item.value, at)
        cell.handler = item.connect("updated", lambda item: self.fill_cell(cell.get_child(), item.value, at))

    def unbind_cell(self, _factory, cell):
        item = cell.get_item()
        if item and getattr(cell, "handler", None):
            item.disconnect(cell.handler)
        cell.handler = None

    @property
    def values(self):
        return [self.store.get_item(at).value for at in range(self.store.get_n_items())]

    def chosen(self):
        chosen = self.choice.get_selection()
        return [self.store.get_item(chosen.get_nth(at)).value for at in range(chosen.get_size())]

    def select(self, positions):
        mask = Gtk.Bitset.new_empty()
        for at in positions:
            mask.add(at)
        self.choice.set_selection(mask, Gtk.Bitset.new_range(0, max(1, self.store.get_n_items())))

    def show_menu(self, model, widget, x, y):
        menu = Gtk.PopoverMenu.new_from_model(model)
        menu.set_parent(self)
        menu.set_has_arrow(False)
        menu.set_halign(Gtk.Align.START)
        found, point = widget.compute_point(self, gi_point(x, y))
        area = Gdk.Rectangle()
        area.x, area.y, area.width, area.height = (int(point.x), int(point.y), 1, 1) if found else (0, 0, 1, 1)
        menu.set_pointing_to(area)
        # The menu must outlive the click on it.
        menu.connect("closed", lambda menu: GLib.idle_add(menu.unparent))
        # GTK adds the lines between sections when it is idle. Before that, the
        # menu would get a size without them, and scroll.
        GLib.idle_add(lambda: menu.popup() and None)


def gi_point(x, y):
    from gi.repository import Graphene
    return Graphene.Point().init(x, y)


class FileList(Table):
    def __init__(self, window, side):
        self.main, self.side = window, side
        self.location, self.colors, self.filling = None, {}, False
        super().__init__([(title, width, right) for _, title, width, right in COLUMNS[side]])
        columns = self.get_columns()
        self.keys = {}
        for at, (key, *_) in enumerate(COLUMNS[side]):
            # The presenter sorts. These only make the headings clickable.
            column = columns.get_item(at)
            column.set_sorter(Gtk.CustomSorter.new(lambda *_: 0))
            self.keys[column] = key
        self.sort_by_column(columns.get_item(0), Gtk.SortType.ASCENDING)
        self.get_sorter().connect("changed", self.sorted)
        self.connect("activate", lambda _view, at: window.presenter.open(side, self.store.get_item(at).value))
        self.choice.connect("selection-changed", self.selected)
        on_key(self, self.key)
        self.ahead = common.TypeAhead()
        # Opens the find bar of the pane.
        self.find = lambda: None
        on_text(self, self.jump)
        on_key(self, lambda value, state: value in (Gdk.KEY_f, Gdk.KEY_F) and state & Gdk.ModifierType.CONTROL_MASK
               and (self.find() or True), with_state=True)
        on_right_click(self, lambda gesture, x, y: self.open_menu(None, self, x, y))
        click = Gtk.GestureClick(button=1)
        click.connect("pressed", self.clicked)
        self.add_controller(click)
        drop = Gtk.DropTarget(actions=Gdk.DragAction.COPY)
        drop.set_gtypes([Gdk.FileList, GObject.TYPE_STRING])
        drop.connect("drop", self.dropped)
        self.add_controller(drop)

    def make_cell(self, cell, at, label):
        widget = label
        if at == 0:
            widget = Gtk.Box(spacing=6)
            widget.append(Gtk.Image(pixel_size=16))
            widget.append(label)
        on_right_click(widget, lambda gesture, x, y: self.open_menu(cell, widget, x, y, gesture))
        drag = Gtk.DragSource(actions=Gdk.DragAction.COPY)
        drag.connect("prepare", self.dragged, cell)
        widget.add_controller(drag)
        return widget

    def fill_cell(self, widget, entry, at):
        label = widget
        if at == 0:
            picture, label = widget.get_first_child(), widget.get_last_child()
            picture.set_from_paintable(texture(self.main.presenter.file_icon(entry), 32))
        label.set_text(self.main.presenter.file_cells(self.side, entry)[at])
        difference, shade = self.colors.get(entry.name), "dark" if is_dark(self) else "light"
        for name in common.COMPARISON:
            for other in ("light", "dark"):
                wanted = name == difference and other == shade
                (widget.add_css_class if wanted else widget.remove_css_class)(f"bbcp-{name}-{other}")

    def refresh(self):
        presenter = self.main.presenter
        panel = presenter.panels[self.side]
        chosen = {entry.name for entry in self.chosen()} if self.location == panel.location else set()
        moved, self.location = self.location != panel.location, panel.location
        self.colors = presenter.comparison(self.side)
        self.filling = True
        self.store.splice(0, self.store.get_n_items(), [Item(entry) for entry in panel.entries])
        self.select([at for at, entry in enumerate(panel.entries) if entry.name in chosen])
        self.filling = False
        if moved and panel.entries and hasattr(self, "scroll_to"):
            self.scroll_to(panel.index, None, Gtk.ListScrollFlags.NONE, None)

    def clicked(self, gesture, _count, x, y):
        """Clear the selection on a click in the empty space below the files."""
        held = gesture.get_current_event_state() & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK)
        # Rows and headings are other widgets.
        if not held and isinstance(self.pick(x, y, Gtk.PickFlags.DEFAULT), Gtk.ListView):
            self.choice.unselect_all()
            self.main.presenter.entered(self.side)

    def selected(self, *_):
        if self.filling:
            return
        # Select All and ranges include the parent folder, which is only for opening.
        if (self.choice.is_selected(0) and self.store.get_item(0).value.name == ".."
                and self.choice.get_selection().get_size() > 1):
            self.choice.unselect_item(0)
        self.main.presenter.entered(self.side)

    def sorted(self, sorter, _change):
        column = sorter.get_primary_sort_column()
        if column not in self.keys:
            return
        panel = self.main.presenter.panels[self.side]
        down = sorter.get_primary_sort_order() == Gtk.SortType.DESCENDING
        panel.sort = self.keys[column]
        # Sizes and dates count as reversed when the smallest come first.
        panel.reverse = not down if panel.sort in ("size", "date") else down
        panel.arrange()

    def key(self, value):
        presenter = self.main.presenter
        presenter.entered(self.side)
        if value == Gdk.KEY_BackSpace and presenter.panels[self.side].location:
            presenter.visit(self.side, "..")
        elif value == Gdk.KEY_Delete:
            presenter.run("delete")
        else:
            return False
        return True

    def jump(self, letter):
        """Go to the next name that starts with what is typed."""
        if letter == "/":
            self.find()
            return True
        if letter == " " and not self.ahead.typing:
            return False
        at = self.ahead.find(letter, [entry.name for entry in self.values], self.current)
        if at is not None:
            self.go_to(at)
        return True

    @property
    def current(self):
        """The first selected row, or -1."""
        chosen = self.choice.get_selection()
        return chosen.get_nth(0) if chosen.get_size() else -1

    def go_to(self, at, focus=True):
        """Select only the row `at`, and show it."""
        self.select([at])
        if hasattr(self, "scroll_to"):
            self.scroll_to(at, None, Gtk.ListScrollFlags.FOCUS if focus else Gtk.ListScrollFlags.NONE, None)

    def open_menu(self, cell, widget, x, y, gesture=None):
        if gesture:
            # Otherwise the list behind the cell opens a menu too.
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            if not self.choice.is_selected(cell.get_position()):
                self.choice.select_item(cell.get_position(), True)
        self.main.presenter.entered(self.side)
        self.main.update_actions()
        self.show_menu(self.main.menu(common.FILE_MENU), widget, x, y)

    def dragged(self, _source, _x, _y, cell):
        if not self.choice.is_selected(cell.get_position()):
            self.choice.select_item(cell.get_position(), True)
        entries = [entry for entry in self.chosen() if entry.name != ".."]
        if not entries:
            return None
        contents = [Gdk.ContentProvider.new_for_value(f"{DRAG_PREFIX}{self.side}")]
        if not self.location.host:
            files = [Gio.File.new_for_path(self.location.child(entry.name).path) for entry in entries]
            contents.append(Gdk.ContentProvider.new_for_value(Gdk.FileList.new_from_list(files)))
        return Gdk.ContentProvider.new_union(contents)

    def dropped(self, target, value, _x, _y):
        presenter = self.main.presenter
        drag = target.get_current_drop().get_drag() if target.get_current_drop() else None
        if isinstance(value, str) or drag is not None:
            # From one of our own lists, where only the other one counts.
            other = self.main.files[1 - self.side]
            if value == f"{DRAG_PREFIX}{1 - self.side}" or not isinstance(value, str) and other.chosen():
                GLib.idle_add(lambda: presenter.transfer(True, 1 - self.side))
                return True
            return False
        paths = [file.get_path() for file in value.get_files() if file.get_path()]
        presenter.guard(presenter.drop)(self.side, paths)
        return True


class Node(GObject.Object):
    """A folder in a tree, with those inside it as far as they are known."""

    def __init__(self, name, path):
        super().__init__()
        self.name, self.path = name, path
        self.children = Gio.ListStore(item_type=Node)

    def child(self, name):
        """Find or add a folder, in alphabetical order."""
        for at in range(self.children.get_n_items()):
            other = self.children.get_item(at)
            if other.name == name:
                return other
            if other.name.casefold() > name.casefold():
                break
        else:
            at = self.children.get_n_items()
        node = Node(name, f"{self.path.rstrip('/')}/{name}")
        self.children.insert(at, node)
        return node


class FolderTree(Gtk.ListView):
    def __init__(self, window, side):
        self.main, self.side, self.login, self.filling = window, side, None, False
        self.roots = Gio.ListStore(item_type=Node)
        self.rows = Gtk.TreeListModel.new(self.roots, False, False, lambda node: node.children)
        self.choice = Gtk.SingleSelection(model=self.rows, autoselect=False, can_unselect=True)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self.setup_row)
        factory.connect("bind", self.bind_row)
        factory.connect("unbind", self.unbind_row)
        super().__init__(model=self.choice, factory=factory)
        self.add_css_class("bbcp-tree")
        self.set_single_click_activate(True)
        self.connect("activate", lambda _view, at: self.visit(self.rows.get_item(at).get_item()))

    @staticmethod
    def setup_row(_factory, cell):
        box = Gtk.Box(spacing=6)
        box.append(image("folder"))
        box.append(Gtk.Label(xalign=0))
        expander = Gtk.TreeExpander()
        expander.set_child(box)
        cell.set_child(expander)

    def bind_row(self, _factory, cell):
        row = cell.get_item()
        expander = cell.get_child()
        expander.set_list_row(row)
        expander.get_child().get_last_child().set_text(row.get_item().name)
        cell.handler = row.connect("notify::expanded", lambda row, _: row.get_expanded() and self.fill(row.get_item()))

    @staticmethod
    def unbind_row(_factory, cell):
        if getattr(cell, "handler", None):
            cell.get_item().disconnect(cell.handler)
        cell.handler = None

    def row_of(self, path):
        for at in range(self.rows.get_n_items()):
            if self.rows.get_item(at).get_item().path == path:
                return at
        return None

    def follow(self):
        """Show and select the folder that the list shows."""
        panel = self.main.presenter.panels[self.side]
        location = panel.location
        if location is None or location.host != self.login or not self.roots.get_n_items():
            self.roots.remove_all()
            self.login = location.host if location else None
            if location is None:
                return
            self.roots.append(Node("/", "/"))
        node = self.roots.get_item(0)
        for path in common.parents(location.path)[1:]:
            child = node.child(path.rsplit("/", 1)[1])
            at = self.row_of(node.path)
            if at is not None and not self.rows.get_item(at).get_expanded():
                self.rows.get_item(at).set_expanded(True)
                self.fill(node)
            node = child
        self.filled(node, [entry.name for entry in panel.everything if entry.is_directory])
        self.select_open()

    def select_open(self):
        location = self.main.presenter.panels[self.side].location
        at = self.row_of(location.path) if location else None
        if at is None:
            return
        self.choice.set_selected(at)
        if hasattr(self, "scroll_to"):
            self.scroll_to(at, Gtk.ListScrollFlags.NONE, None)

    def fill(self, node):
        login = self.login

        def arrived(names):
            if login == self.login:
                self.filled(node, names)
                self.select_open()

        self.main.presenter.subfolders(common.Location(node.path, self.login or ""), arrived)

    def filled(self, node, names):
        location = self.main.presenter.panels[self.side].location
        for at in reversed(range(node.children.get_n_items())):
            child = node.children.get_item(at)
            on_the_way = location and f"{location.path}/".startswith(f"{child.path}/")
            # A folder that cannot be listed may still have one that can.
            if child.name not in names and not on_the_way:
                node.children.remove(at)
        known = {node.children.get_item(at).name for at in range(node.children.get_n_items())}
        if not known:
            # All at once: one by one takes seconds for thousands of folders.
            base = node.path.rstrip("/")
            node.children.splice(0, 0, [Node(name, f"{base}/{name}") for name in sorted(names, key=str.casefold)])
            return
        for name in names:
            if name not in known:
                node.child(name)

    def visit(self, node):
        presenter = self.main.presenter
        presenter.entered(self.side)
        location = presenter.panels[self.side].location
        if location and location.path != node.path:
            presenter.browse(self.side, common.Location(node.path, self.login or ""))


class QueueList(Table):
    def __init__(self, window, tab):
        self.main, self.tab = window, tab
        super().__init__([(title, width, title == "Size") for title, width in QUEUE_COLUMNS[tab]])
        self.connect("activate", lambda *_: self.details())
        on_key(self, lambda value: value in (Gdk.KEY_Delete, Gdk.KEY_BackSpace) and (self.remove() or True))
        on_right_click(self, lambda gesture, x, y: self.open_menu(None, self, x, y))

    def make_cell(self, cell, at, label):
        widget = label
        if self.tab == QUEUED and at == STATUS:
            widget = Gtk.Box(spacing=8)
            bar = Gtk.ProgressBar(valign=Gtk.Align.CENTER)
            bar.set_size_request(80, -1)
            bar.add_css_class("bbcp-progress")
            widget.append(bar)
            widget.append(label)
        on_right_click(widget, lambda gesture, x, y: self.open_menu(cell, widget, x, y, gesture))
        return widget

    def fill_cell(self, widget, row, at):
        label = widget
        if isinstance(widget, Gtk.Box):
            bar, label = widget.get_first_child(), widget.get_last_child()
            bar.set_visible(row.fraction is not None)
            bar.set_fraction(row.fraction or 0)
        label.set_text(row.cells[at])

    def show_rows(self, rows):
        if [id(row.item) for row in rows] != [id(row.item) for row in self.values]:
            chosen = {id(row.item) for row in self.chosen()}
            self.store.splice(0, self.store.get_n_items(), [Item(row) for row in rows])
            self.select([at for at, row in enumerate(rows) if id(row.item) in chosen])
            return
        for at, row in enumerate(rows):
            item = self.store.get_item(at)
            item.value = row
            item.emit("updated")

    @property
    def items(self):
        return [row.item for row in self.chosen()]

    def details(self):
        for item in self.items[:1]:
            self.main.show_text("Transfer", self.main.presenter.describe(item))

    def remove(self):
        self.main.presenter.remove_transfers(self.items)

    def open_menu(self, cell, widget, x, y, gesture=None):
        if gesture:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            if not self.choice.is_selected(cell.get_position()):
                self.choice.select_item(cell.get_position(), True)
        presenter, items = self.main.presenter, self.items
        works = []

        def entry(menu, label, work, enabled=True):
            works.append(work)
            name = f"do-{len(works)}"
            action = Gio.SimpleAction(name=name, enabled=enabled)
            action.connect("activate", lambda *_: work())
            group.add_action(action)
            menu.append(label, f"queue.{name}")

        group, menu, first, last = Gio.SimpleActionGroup(), Gio.Menu(), Gio.Menu(), Gio.Menu()
        if self.tab == QUEUED:
            first.append(ACTIONS["process"].label, "win.process")
            priorities = Gio.Menu()
            for value, name in reversed(common.PRIORITIES.items()):
                entry(priorities, name, functools.partial(presenter.prioritize, items, value), bool(items))
            first.append_submenu("Set Priority", priorities)
        else:
            entry(first, "Reset and Requeue" if self.tab == common.FAILED else "Transfer Again",
                  lambda: presenter.retry(items), bool(items))
        entry(first, "Details", self.details, len(items) == 1)
        entry(last, "Remove Selected", lambda: presenter.remove_transfers(items), bool(items))
        entry(last, "Remove All", lambda: presenter.remove_transfers([row.item for row in self.values]), bool(self.values))
        menu.append_section(None, first)
        menu.append_section(None, last)
        self.insert_action_group("queue", group)
        self.show_menu(menu, widget, x, y)


class Dialog(Gtk.Window):
    """A modal window with buttons at the bottom. Esc closes it."""

    def __init__(self, parent, title, width=420, height=-1):
        super().__init__(transient_for=parent, modal=True, title=title, destroy_with_parent=True)
        self.set_default_size(width, height)
        self.body = margins(Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12), 14)
        self.row = Gtk.Box(spacing=8, halign=Gtk.Align.END)
        self.row.set_homogeneous(True)
        self.set_child(self.body)
        on_key(self, lambda value: value == Gdk.KEY_Escape and (self.close() or True))

    def button(self, label, work=None, default=False):
        button = Gtk.Button(label=label)
        button.connect("clicked", lambda _: work() if work else self.close())
        self.row.append(button)
        if default:
            button.add_css_class("suggested-action")
            self.set_default_widget(button)
        return button

    def answer(self, done, *arguments):
        """Close first, because the answer may lead to another question."""
        self.close()
        done(*arguments)

    def open(self):
        self.body.append(self.row)
        self.present()


class SiteManager(Dialog):
    def __init__(self, window, draft):
        super().__init__(window, "Site Manager", 780, 480)
        self.main, self.draft, self.current, self.loading = window, draft, None, False
        self.list = Gtk.ListBox()
        self.list.connect("row-selected", lambda _list, row: self.show_row(row))
        self.list.connect("row-activated", lambda *_: None)
        double = Gtk.GestureClick()
        double.connect("released", lambda _gesture, count, *_: count == 2 and self.connect_site())
        self.list.add_controller(double)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_end=8)
        left.append(Gtk.Label(label="Select entry:", xalign=0))
        left.append(scrolled(self.list))
        grid = Gtk.Grid(row_spacing=6, column_spacing=6, column_homogeneous=True)
        self.buttons = {}
        for at, (name, work) in enumerate((("New site", self.new), ("New bookmark", self.bookmark), ("Rename", self.rename),
                                           ("Delete", self.delete), ("Duplicate", self.duplicate))):
            button = self.buttons[name] = Gtk.Button(label=name)
            button.connect("clicked", lambda _button, work=work: work())
            grid.attach(button, at % 2, at // 2, 1, 1)
        left.append(grid)
        self.fields, self.tabs = {}, Gtk.Notebook(vexpand=True, hexpand=True)
        for title, names in common.SITE_FIELDS:
            page = margins(Gtk.Grid(row_spacing=8, column_spacing=10), 12)
            for at, (name, label) in enumerate(names):
                field = Gtk.Entry(hexpand=True, placeholder_text=common.SITE_HINTS[name], activates_default=True)
                field.connect("changed", self.edited, name)
                page.attach(Gtk.Label(label=label, xalign=0), 0, at, 1, 1)
                page.attach(self.with_button(field) if name in common.FILE_FIELDS else field, 1, at, 1, 1)
                self.fields[name] = field
            self.tabs.append_page(page, Gtk.Label(label=title))
        self.problem = Gtk.Label(xalign=0, wrap=True)
        self.problem.add_css_class("bbcp-problem")
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_start=8)
        right.append(self.tabs)
        right.append(self.problem)
        sides = Gtk.Paned(start_child=left, end_child=right, position=300, vexpand=True,
                          shrink_start_child=False, shrink_end_child=False)
        self.body.append(sides)
        self.connect_button = self.button("Connect", self.connect_site, True)
        self.button("OK", lambda: self.save() and self.close())
        self.button("Cancel")
        if not draft.sites:
            draft.new()
        added = len(draft.sites) > len(window.presenter.config.preferences.servers)
        self.reload(draft.sites[-1 if added else 0])
        self.open()

    def with_button(self, field):
        """Put a button for choosing a file beside a field."""
        row = Gtk.Box(spacing=6)
        self.browse = Gtk.Button(label="Browse…")
        self.browse.connect("clicked", lambda _: self.choose_key())
        row.append(field)
        row.append(self.browse)
        return row

    def choose_key(self):
        def chosen(dialog, result):
            try:
                path = dialog.open_finish(result).get_path()
            except GLib.Error:
                # The dialog was closed without choosing anything.
                return
            self.fields["key"].set_text(common.short_path(path))

        dialog = Gtk.FileDialog(title="Choose a private key", modal=True)
        dialog.set_initial_folder(Gio.File.new_for_path(common.key_folder(self.current["key"])))
        dialog.open(self, None, chosen)

    def reload(self, select=None):
        self.loading = True
        self.list.remove_all() if hasattr(self.list, "remove_all") else [
            self.list.remove(row) for row in iter(lambda: self.list.get_row_at_index(0), None)]
        chosen = None
        for value, site in self.draft.rows():
            box = Gtk.Box(spacing=8)
            box.set_margin_start(6 if site is None else 30)
            is_site = isinstance(value, dict)
            box.append(image("computer" if is_site else "bookmark"))
            box.append(Gtk.Label(label=self.draft.title(value), xalign=0))
            row = Gtk.ListBoxRow(child=box)
            row.value = value
            self.list.append(row)
            if value is select or chosen is None:
                chosen = row
        self.loading = False
        self.list.select_row(chosen)
        self.show_row(chosen)

    def show_row(self, row):
        if self.loading:
            return
        self.current = row.value if row else None
        site = isinstance(self.current, dict)
        self.loading = True
        for name, field in self.fields.items():
            folder = getattr(self.current, name, "") if self.current and not site and name in ("local", "remote") else ""
            field.set_text(self.current[name] if site else folder)
            field.set_sensitive(site)
        self.browse.set_sensitive(site)
        self.loading = False
        for name in ("Rename", "Delete"):
            self.buttons[name].set_sensitive(self.current is not None)
        self.buttons["Duplicate"].set_sensitive(site)
        self.connect_button.set_sensitive(self.current is not None)

    def edited(self, field, name):
        if not self.loading and isinstance(self.current, dict):
            self.current[name] = field.get_text()
            self.problem.set_text("")

    def new(self):
        self.reload(self.draft.new())
        self.tabs.set_current_page(0)
        self.fields["host"].grab_focus()

    def duplicate(self):
        self.reload(self.draft.new(self.current))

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
        self.main.ask("Rename", "New name:", self.draft.title(self.current), "Rename",
                      lambda name: name.strip() and self.reload(self.draft.rename(self.current, name.strip())), self)

    def delete(self):
        self.draft.remove(self.current)
        self.reload()

    def save(self):
        try:
            return self.main.presenter.save_sites(self.draft) or True
        except FieldError as error:
            self.reload(error.site)
            if error.field in self.fields:
                self.tabs.set_current_page(0 if error.field in dict(common.SITE_FIELDS[0][1]) else 1)
                self.fields[error.field].grab_focus()
            self.problem.set_text(str(error))
        except common.ERRORS as error:
            self.problem.set_text(str(error))
        return None

    def connect_site(self):
        if self.current is None:
            return
        at = next((at for at, site in enumerate(self.draft.sites) if site is self.current), None)
        servers = self.save()
        if servers:
            self.answer(self.main.presenter.open_place, servers[at] if at is not None else self.current)


class Form(Dialog):
    """Asks for the fields of a form. `save` gets the texts and may raise ValueError."""

    def __init__(self, parent, title, fields, values, save, logins=()):
        super().__init__(parent, title, 620)
        self.fields, self.choices = {}, {}
        grid = Gtk.Grid(row_spacing=8, column_spacing=10)
        for row, (name, label, hint, choices) in enumerate(fields):
            if choices:
                field = Gtk.DropDown.new_from_strings([text for _, text in choices])
                self.choices[name] = [value for value, _ in choices]
                field.set_selected(self.choices[name].index(values[name]))
            elif name == "password":
                field = Gtk.PasswordEntry(text=values[name], placeholder_text=hint, show_peek_icon=True, activates_default=True)
            else:
                field = Gtk.Entry(text=values[name], placeholder_text=hint, activates_default=True)
            field.set_hexpand(True)
            field.set_tooltip_text(hint or None)
            self.fields[name] = field
            grid.attach(Gtk.Label(label=f"{label}:", xalign=0), 0, row, 1, 1)
            grid.attach(self.with_button(field, name, logins) if name == "folder" or name == "login" and logins else field, 1, row, 1, 1)
        self.problem = Gtk.Label(xalign=0, wrap=True)
        self.problem.add_css_class("bbcp-problem")
        self.body.append(grid)
        self.body.append(self.problem)
        self.button("Cancel")
        self.button("OK", lambda: self.attempt(save) and self.close(), True)

    def with_button(self, field, name, logins):
        row = Gtk.Box(spacing=6)
        row.append(field)
        if name == "folder":
            button = Gtk.Button(label="Browse…")
            button.connect("clicked", lambda _: self.choose_folder(field))
        else:
            # A list beside the field, because GTK has none that can be typed in.
            button = Gtk.MenuButton(label="Sites", popover=Gtk.Popover())
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            for login in logins:
                entry = Gtk.Button(label=login, has_frame=False)
                entry.connect("clicked", lambda _, login=login: (field.set_text(login), button.popdown()))
                box.append(entry)
            button.get_popover().set_child(box)
        row.append(button)
        return row

    def choose_folder(self, field):
        def chosen(dialog, result):
            try:
                path = dialog.select_folder_finish(result).get_path()
            except GLib.Error:
                # The dialog was closed without choosing anything.
                return
            field.set_text(common.short_path(path))

        dialog = Gtk.FileDialog(title="Choose the folder to watch", modal=True)
        dialog.set_initial_folder(Gio.File.new_for_path(common.key_folder(f"{field.get_text()}/")))
        dialog.select_folder(self, None, chosen)

    @property
    def values(self):
        return {name: self.choices[name][field.get_selected()] if name in self.choices else field.get_text()
                for name, field in self.fields.items()}

    def tell(self, text, good=False):
        (self.problem.remove_css_class if good else self.problem.add_css_class)("bbcp-problem")
        self.problem.set_text(text)

    def attempt(self, work):
        """Show problems here. Returns whether there were none."""
        try:
            work(self.values)
            return True
        except FieldError as error:
            self.fields[error.field].grab_focus()
            self.tell(str(error))
        except common.ERRORS as error:
            self.tell(str(error))
        return False


class WatchList(Table):
    def __init__(self, control, update):
        self.control = control
        super().__init__([(title, width, False) for title, width in common.WATCH_COLUMNS])
        self.choice.connect("selection-changed", lambda *_: update())

    def fill_cell(self, label, watch, at):
        text = self.control.cells(watch)[at]
        label.set_text(text)
        label.set_tooltip_text(text)


class WatchedFolders(Dialog):
    def __init__(self, window, control):
        super().__init__(window, "Watched Folders", 960, 540)
        self.main, self.control, self.error, self.busy = window, control, "", False
        self.summary = Gtk.Label(xalign=0, wrap=True, hexpand=True)
        self.power = Gtk.Button()
        self.power.connect("clicked", lambda _: self.switch())
        top = Gtk.Box(spacing=8)
        top.append(self.summary)
        top.append(self.power)
        self.list = WatchList(control, self.update_buttons)
        self.list.connect("activate", lambda *_: self.edit())
        row, self.buttons = Gtk.Box(spacing=6), {}
        for name, work in (("Add…", self.add), ("Edit…", self.edit), ("Pause", self.pause), ("Remove", self.remove),
                           ("Try Again", self.retry), ("Notifications…", self.notices)):
            button = self.buttons[name] = Gtk.Button(label=name)
            button.connect("clicked", lambda _, work=work: work())
            if name == "Notifications…":
                row.append(Gtk.Box(hexpand=True))
            row.append(button)
        self.recent = Gtk.TextView(editable=False, cursor_visible=False)
        for part in (top, scrolled(self.list), row, Gtk.Label(label="Recent:", xalign=0), scrolled(self.recent)):
            self.body.append(part)
        self.button("Close")
        self.fill()
        self.open()
        self.timer = GLib.timeout_add(1000, lambda: self.refresh() or True)
        self.connect("close-request", lambda _: GLib.source_remove(self.timer) and False)

    @property
    def current(self):
        return next(iter(self.list.chosen()), None)

    def fill(self, select=None):
        watches = self.control.watches
        self.list.store.splice(0, self.list.store.get_n_items(), [Item(watch) for watch in watches])
        if watches:
            self.list.select([next((at for at, watch in enumerate(watches) if watch is select), 0)])
        self.refresh()

    def refresh(self):
        control = self.control
        control.refresh()
        for at in range(self.list.store.get_n_items()):
            self.list.store.get_item(at).emit("updated")
        self.summary.set_text(self.error or control.summary)
        (self.summary.add_css_class if self.error or control.bad else self.summary.remove_css_class)("bbcp-problem")
        self.power.set_label("One moment…" if self.busy else "Turn Off" if control.running else "Turn On")
        self.power.set_sensitive(not self.busy)
        recent, buffer = "\n".join(control.recent()), self.recent.get_buffer()
        if recent != buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False):
            buffer.set_text(recent)
        self.update_buttons()

    def update_buttons(self):
        if "Pause" not in getattr(self, "buttons", {}):
            return
        watch = self.current
        for name in ("Edit…", "Pause", "Remove"):
            self.buttons[name].set_sensitive(watch is not None)
        self.buttons["Pause"].set_label("Resume" if watch and watch.paused else "Pause")
        self.buttons["Try Again"].set_sensitive(self.control.running)

    def attempt(self, work):
        self.error = ""
        try:
            return work()
        except common.ERRORS as error:
            self.error = str(error)
        finally:
            self.refresh()

    def switch(self):
        control, self.busy, self.error = self.control, True, ""

        def done(error=None):
            self.busy, self.error = False, str(error) if error else ""
            self.refresh()

        self.main.presenter.tasks.start(control.stop if control.running else control.start, lambda _: done(), done)
        self.refresh()

    def open_form(self, watch):
        Form(self, "Watched Folder", common.WATCH_FIELDS, self.control.form(watch),
             lambda values: self.fill(self.control.save(watch, values)), self.control.logins).open()

    def add(self):
        self.open_form(None)

    def edit(self):
        if self.current:
            self.open_form(self.current)

    def pause(self):
        watch = self.current
        self.fill(self.attempt(lambda: self.control.toggle(watch)))

    def remove(self):
        watch, dialog = self.current, Dialog(self, "Remove")

        def work():
            self.attempt(lambda: self.control.remove(watch))
            self.fill()

        dialog.body.append(Gtk.Label(label=f"Stop watching “{watch.name}”? This deletes no files.", xalign=0, wrap=True))
        dialog.button("Remove", lambda: dialog.answer(work))
        dialog.set_focus(dialog.button("Cancel"))
        dialog.open()

    def retry(self):
        self.attempt(self.control.retry)

    def notices(self):
        form = Form(self, "Notifications", common.NOTICE_FIELDS, self.control.notices(), self.control.save_notices)

        def finished(error=None):
            test.set_sensitive(True)
            form.tell(str(error) if error else "The test was sent.", not error)

        def send(values):
            work = self.control.test_notices(values)
            test.set_sensitive(False)
            form.tell("Sending…", True)
            self.main.presenter.tasks.start(work, lambda _: finished(), finished)

        test = form.button("Send Test", lambda: form.attempt(send))
        form.open()


class Pane(Gtk.Box):
    """One side: the path, the tree, the list, and a summary."""

    def __init__(self, window, side):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        self.main, self.side, self.visited = window, side, []
        self.path = Gtk.Entry(hexpand=True)
        self.path.connect("activate", lambda entry: window.presenter.type_path(side, entry.get_text()))
        self.history = Gtk.MenuButton(icon_name="pan-down-symbolic", tooltip_text="Recent folders")
        top = margins(Gtk.Box(spacing=6), 2)
        top.append(Gtk.Label(label="Local site:" if side == LOCAL else "Remote site:"))
        joined = Gtk.Box(hexpand=True)
        joined.add_css_class("linked")
        joined.append(self.path)
        joined.append(self.history)
        top.append(joined)
        self.tree, self.files = FolderTree(window, side), FileList(window, side)
        self.tree_frame = scrolled(self.tree)
        self.splitter = stacked(self.tree_frame, scrolled(self.files), position=140,
                                resize_start_child=False, shrink_end_child=False)
        self.summary = margins(Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END), 2)
        # Find as you type, like / in a web browser.
        self.find = Gtk.SearchEntry(placeholder_text=common.FIND_HINT, visible=False, margin_start=2, margin_end=2)
        if hasattr(self.find, "set_search_delay"):
            self.find.set_search_delay(0)
        self.find.connect("search-changed", lambda _entry: self.search(0))
        self.find.connect("stop-search", lambda _entry: self.close_find())
        on_key(self.find, self.find_key, with_state=True, capture=True)
        self.files.find = self.open_find
        for part in (top, self.splitter, self.find, self.summary):
            self.append(part)

    def open_find(self):
        self.find.set_visible(True)
        self.find.grab_focus()
        self.find.select_region(0, -1)

    def close_find(self):
        self.find.set_visible(False)
        self.files.grab_focus()

    def find_key(self, value, state):
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if value == Gdk.KEY_Escape:
            self.close_find()
        elif value in (Gdk.KEY_Return, Gdk.KEY_KP_Enter, Gdk.KEY_F3):
            self.search(-1 if shift else 1)
        elif value in (Gdk.KEY_Down, Gdk.KEY_Up):
            self.search(1 if value == Gdk.KEY_Down else -1)
        else:
            return False
        return True

    def search(self, step):
        """Go to the nearest name with what is in the find bar."""
        text = self.find.get_text()
        names = [entry.name for entry in self.files.values]
        at = common.find_name(text, names, self.files.current, step)
        # Red when nothing has it.
        (self.find.add_css_class if text and at is None else self.find.remove_css_class)("error")
        if at is not None:
            # The focus stays in the find bar.
            self.files.go_to(at, focus=False)

    def show_location(self):
        location = self.main.presenter.panels[self.side].location
        path = location.path if location else ""
        self.path.set_text(path)
        self.path.set_position(-1)
        self.path.set_sensitive(self.side == LOCAL or location is not None)
        self.files.set_sensitive(location is not None)
        if path:
            self.visited = [path, *(other for other in self.visited if other != path)][:15]
        menu = Gio.Menu()
        for other in self.visited:
            item = Gio.MenuItem.new(other.replace("_", "__"), None)
            item.set_action_and_target_value("win.open-path", GLib.Variant("(is)", (self.side, other)))
            menu.append_item(item)
        self.history.set_menu_model(menu)


class MainWindow(Gtk.ApplicationWindow):
    def __init__(self, application, queue, config, history, state):
        super().__init__(application=application, title=TITLE, icon_name="bbcptui")
        self.closing = False
        self.presenter = Presenter(self, queue, config, history, state)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS, -1)
        Gtk.StyleContext.add_provider_for_display(self.get_display(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.make_actions(application)
        self.quick = self.make_quickconnect()
        self.log = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR, left_margin=6)
        self.log_frame = scrolled(self.log)
        self.panes = [Pane(self, side) for side in (LOCAL, REMOTE)]
        self.files = [pane.files for pane in self.panes]
        self.middle = Gtk.Paned(start_child=self.panes[LOCAL], end_child=self.panes[REMOTE], vexpand=True,
                                shrink_start_child=False, shrink_end_child=False)
        self.queues = [QueueList(self, tab) for tab in range(3)]
        self.tabs = Gtk.Notebook(tab_pos=Gtk.PositionType.BOTTOM)
        self.tab_names = []
        for queue_list, name in zip(self.queues, QUEUE_NAMES):
            label = Gtk.Label(label=name)
            self.tab_names.append(label)
            self.tabs.append_page(scrolled(queue_list), label)
        self.lower = stacked(self.middle, self.tabs, resize_end_child=False, shrink_start_child=False)
        self.upper = stacked(self.log_frame, self.lower, resize_start_child=False, shrink_end_child=False)
        self.queue_state = margins(Gtk.Label(xalign=1), 3)
        page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for part in (self.make_menus(), self.make_toolbar(), self.quick, self.upper, self.queue_state):
            page.append(part)
        self.set_child(page)
        self.parts = {"show_quickconnect": self.quick, "show_log": self.log_frame, "show_queue": self.tabs,
                      "show_local_tree": self.panes[LOCAL].tree_frame, "show_remote_tree": self.panes[REMOTE].tree_frame}
        self.restore()
        self.connect("close-request", self.close_requested)
        self.update_actions()
        self.timer = GLib.timeout_add(common.TICK, self.tick)

    def tick(self):
        self.presenter.tick()
        return True

    # Building

    def make_actions(self, application):
        self.actions = {}
        for name, spec in ACTIONS.items():
            action = (Gio.SimpleAction.new_stateful(name, None, GLib.Variant("b", False)) if spec.toggle
                      else Gio.SimpleAction.new(name, None))
            action.connect("activate", lambda *_, name=name: self.run(name))
            self.add_action(action)
            self.actions[name] = action
            # The lists handle Delete, because text fields need it too.
            if spec.shortcut and name != "delete":
                application.set_accels_for_action(f"win.{name}", [accelerator(spec.shortcut)])
        presenter = self.presenter
        for name, kind, work in (
            ("open-bookmark", "i", lambda at: presenter.open_place(presenter.config.preferences.bookmarks[at])),
            ("open-site", "i", lambda at: presenter.open_place(presenter.config.preferences.servers[at])),
            ("open-recent", "i", lambda at: presenter.quickconnect(
                *(presenter.state.values["recent"][at][key] for key in ("host", "user", "port")))),
            ("open-path", "(is)", lambda where: presenter.type_path(*where)),
        ):
            action = Gio.SimpleAction.new(name, GLib.VariantType(kind))
            action.connect("activate", lambda _action, value, work=work: work(value.unpack()))
            self.add_action(action)

    def run(self, name):
        self.presenter.run(name)
        self.update_actions()

    def menu(self, names):
        menu, section = Gio.Menu(), Gio.Menu()
        for name in (*names, None):
            if name is None:
                menu.append_section(None, section)
                section = Gio.Menu()
                continue
            label = ACTIONS[name].label
            if name == "transfer":
                label = "Upload" if self.presenter.side == LOCAL else "Download"
            item = Gio.MenuItem.new(label, f"win.{name}")
            if name == "delete":
                item.set_attribute_value("accel", GLib.Variant("s", "Delete"))
            section.append_item(item)
        return menu

    def make_menus(self):
        bar = Gio.Menu()
        for title, names in common.MENUS:
            menu = self.menu(names)
            if title == "Bookmarks":
                self.bookmark_menu = Gio.Menu()
                menu.append_section(None, self.bookmark_menu)
            bar.append_submenu(title, menu)
        return Gtk.PopoverMenuBar.new_from_model(bar)

    def make_toolbar(self):
        bar = margins(Gtk.Box(spacing=2), 3)
        for name in common.TOOLBAR:
            if name is None:
                bar.append(margins(Gtk.Separator(orientation=Gtk.Orientation.VERTICAL), 4))
                continue
            spec = ACTIONS[name]
            button = Gtk.ToggleButton() if spec.toggle else Gtk.Button()
            button.set_child(image(spec.icon, 22) if texture(spec.icon, 44) else Gtk.Label(label=spec.label.rstrip("…")))
            hint = spec.label.rstrip("…")
            button.set_tooltip_text(f"{hint} ({spec.shortcut})" if spec.shortcut else hint)
            button.set_action_name(f"win.{name}")
            button.add_css_class("flat")
            button.add_css_class("bbcp-tool")
            bar.append(button)
            if name == "sites":
                # The saved sites, without opening the Site Manager.
                self.site_menu = Gio.Menu()
                more = Gtk.MenuButton(menu_model=self.site_menu, icon_name="pan-down-symbolic", tooltip_text="Saved sites")
                more.add_css_class("flat")
                bar.append(more)
        return bar

    def make_quickconnect(self):
        bar = margins(Gtk.Box(spacing=6), 3)
        self.quick_fields = []
        for label, width, hint in (("Host:", 22, ""), ("Username:", 12, ""), ("Port:", 5, "22")):
            field = Gtk.Entry(placeholder_text=hint, max_width_chars=width, width_chars=width)
            field.connect("activate", lambda _: self.quickconnect())
            bar.append(Gtk.Label(label=label))
            bar.append(field)
            self.quick_fields.append(field)
        button = Gtk.Button(label="Quickconnect")
        button.connect("clicked", lambda _: self.quickconnect())
        self.recent = Gtk.MenuButton(icon_name="pan-down-symbolic", tooltip_text="Recent servers")
        self.recent.set_create_popup_func(lambda _button: self.fill_recent())
        joined = Gtk.Box()
        joined.add_css_class("linked")
        joined.append(button)
        joined.append(self.recent)
        bar.append(joined)
        return bar

    def quickconnect(self):
        self.presenter.quickconnect(*(field.get_text() for field in self.quick_fields))

    def fill_recent(self):
        menu = Gio.Menu()
        for at, server in enumerate(self.presenter.state.values["recent"]):
            name = f"{server['user']}@{server['host']}" if server["user"] else server["host"]
            self.numbered(menu, name + (f":{server['port']}" if server["port"] else ""), "open-recent", at)
        self.recent.set_menu_model(menu)

    @staticmethod
    def numbered(menu, label, action, at):
        item = Gio.MenuItem.new(label.replace("_", "__"), None)
        item.set_action_and_target_value(f"win.{action}", GLib.Variant("i", at))
        menu.append_item(item)

    # What the presenter asks for

    def show_files(self, side):
        self.panes[side].files.refresh()
        self.panes[side].tree.follow()

    def show_location(self, side):
        self.panes[side].show_location()
        site, location = self.presenter.site, self.presenter.panels[REMOTE].location
        self.set_title(f"{site.name} - {site.address} - {TITLE}" if site and location else TITLE)

    def show_summary(self, side):
        self.panes[side].summary.set_text(self.presenter.summary(side))

    def show_messages(self, messages):
        buffer, dark = self.log.get_buffer(), is_dark(self.log)
        for moment, text, style in messages:
            label, *colors = LOG_STYLES[style]
            name = f"{style}-{dark}"
            tag = buffer.get_tag_table().lookup(name) or buffer.create_tag(name, foreground=colors[dark])
            start = "\n" if buffer.get_char_count() else ""
            buffer.insert_with_tags(buffer.get_end_iter(), f"{start}{moment}  {label}  {text}", tag)
        if buffer.get_line_count() > 2000:
            buffer.delete(buffer.get_start_iter(), buffer.get_iter_at_line(buffer.get_line_count() - 2000)[1])
        # The new lines have no height yet.
        GLib.idle_add(self.scroll_log)

    def scroll_log(self):
        buffer = self.log.get_buffer()
        buffer.place_cursor(buffer.get_end_iter())
        self.log.scroll_mark_onscreen(buffer.get_insert())

    def show_queue(self, tab, rows):
        self.queues[tab].show_rows(rows)
        self.tab_names[tab].set_text(f"{QUEUE_NAMES[tab]} ({len(rows)})" if rows else QUEUE_NAMES[tab])

    def show_status(self, text):
        self.queue_state.set_text(text)

    def show_bookmarks(self):
        preferences = self.presenter.config.preferences
        for menu, places, action in ((self.bookmark_menu, preferences.bookmarks, "open-bookmark"),
                                     (self.site_menu, preferences.servers, "open-site")):
            menu.remove_all()
            for at, place in enumerate(places):
                self.numbered(menu, place.name, action, at)

    def update_actions(self):
        for name, action in self.actions.items():
            action.set_enabled(self.presenter.enabled(name))
            if ACTIONS[name].toggle:
                action.set_state(GLib.Variant("b", self.presenter.checked(name)))
        for name, part in self.parts.items():
            part.set_visible(self.presenter.checked(name))

    def selected(self, side):
        return self.files[side].chosen() if hasattr(self, "files") else []

    def set_clipboard(self, text):
        self.get_clipboard().set(text)

    def open_file(self, path):
        # As `gio open` does. Gtk.FileLauncher goes through the desktop portal,
        # which needs GTK 4.10 and can wait on a question the user never sees.
        context = self.get_display().get_app_launch_context()
        uri = Gio.File.new_for_path(path).get_uri()

        def opened(_source, result):
            try:
                Gio.AppInfo.launch_default_for_uri_finish(result)
            except GLib.Error as error:
                self.presenter.fail(f"Could not open {path}: {error.message}")

        Gio.AppInfo.launch_default_for_uri_async(uri, context, None, opened)

    def ask(self, title, label, value, action, done, parent=None):
        dialog = Dialog(parent or self, title)
        field = Gtk.Entry(text=value, activates_default=True)
        dialog.body.append(Gtk.Label(label=label, xalign=0, wrap=True))
        dialog.body.append(field)
        dialog.button("Cancel")
        dialog.button(action, lambda: dialog.answer(done, field.get_text()), True)
        dialog.open()
        field.grab_focus()
        return dialog

    def choose(self, title, text, choices, done):
        dialog = Dialog(self, title)
        dialog.body.append(Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=60))
        for value, label in choices:
            dialog.button(label, functools.partial(dialog.answer, done, value))
        dialog.set_focus(dialog.button("Cancel"))
        dialog.open()
        return dialog

    def confirm(self, title, text, action, done):
        return self.choose(title, text, (("yes", action),), lambda _: done())

    def resolve(self, title, text, conflicts, done):
        dialog = Dialog(self, title, 760, 460)
        dialog.body.append(Gtk.Label(label=text, xalign=0, wrap=True, max_width_chars=80))
        grid = Gtk.Grid(row_spacing=2, column_spacing=18)
        for column, heading in enumerate(("File", "At destination", "At source")):
            label = Gtk.Label(label=heading, xalign=1 if column else 0)
            label.add_css_class("heading")
            grid.attach(label, column, 0, 1, 1)
        checks = []
        for row, conflict in enumerate(conflicts, 1):
            check = Gtk.CheckButton(label=conflict.path, active=conflict.replace, hexpand=True)
            label = check.get_last_child()
            if isinstance(label, Gtk.Label):
                label.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
            check.set_tooltip_text(conflict.path)
            checks.append(check)
            grid.attach(check, 0, row, 1, 1)
            for column, text in enumerate((format_size(conflict.existing), format_size(conflict.size), conflict.note), 1):
                label = Gtk.Label(label=text, xalign=1 if column < 3 else 0)
                if column == 3:
                    label.add_css_class("dim-label")
                grid.attach(label, column, row, 1, 1)
        view = scrolled(margins(grid, 4))
        view.set_vexpand(True)
        dialog.body.append(view)

        def finish(everything):
            for check, conflict in zip(checks, conflicts):
                conflict.replace = check.get_active() if everything is None else everything
            dialog.answer(done)

        dialog.button("Cancel")
        dialog.button("Overwrite All", lambda: finish(True))
        dialog.button("Keep All", lambda: finish(False))
        dialog.button("Copy", lambda: finish(None), True).set_tooltip_text("Overwrite the checked files, and keep the others")
        dialog.open()
        return dialog

    def show_text(self, title, text):
        dialog = Dialog(self, title, 720, 460)
        dialog.set_modal(False)
        view = Gtk.TextView(editable=False, monospace=True, left_margin=6, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        # GTK text cannot contain null characters.
        view.get_buffer().set_text(text.replace("\0", "�"))
        dialog.body.append(scrolled(view))
        dialog.button("Close")
        dialog.open()

    def open_sites(self, draft):
        SiteManager(self, draft)

    def open_settings(self):
        dialog = Dialog(self, "Settings", 620)
        grid = Gtk.Grid(row_spacing=8, column_spacing=10)
        boxes = {}
        for row, (name, values, label, names, details) in enumerate(TRANSFER_OPTIONS):
            texts = [str(names.get(value, value)) + (f" – {details[value]}" if value in details else "") for value in values]
            box = Gtk.DropDown.new_from_strings(texts)
            box.set_hexpand(True)
            box.set_selected(values.index(getattr(self.presenter.config.preferences, name)))
            grid.attach(Gtk.Label(label=f"{label}:", xalign=0), 0, row, 1, 1)
            grid.attach(box, 1, row, 1, 1)
            boxes[name] = box, values
        texts = {}
        for row, (name, label, hint, *_) in enumerate(TEXT_OPTIONS, len(TRANSFER_OPTIONS)):
            field = texts[name] = Gtk.Entry(text=self.presenter.settings_text(name), placeholder_text=hint,
                                            tooltip_text=hint, activates_default=True)
            grid.attach(Gtk.Label(label=f"{label}:", xalign=0), 0, row, 1, 1)
            grid.attach(field, 1, row, 1, 1)
        problem = Gtk.Label(xalign=0, wrap=True)
        problem.add_css_class("bbcp-problem")

        def save():
            try:
                self.presenter.save_settings(
                    {name: values[box.get_selected()] for name, (box, values) in boxes.items()},
                    {name: field.get_text() for name, field in texts.items()})
            except common.ERRORS as error:
                problem.set_text(str(error))
            else:
                dialog.close()

        dialog.body.append(grid)
        dialog.body.append(Gtk.Label(label="These apply to transfers that you add from now on.", xalign=0))
        dialog.body.append(problem)
        dialog.button("Cancel")
        dialog.button("OK", save, True)
        dialog.open()
        return dialog

    def open_watch(self, control):
        return WatchedFolders(self, control)

    def later(self, work):
        GLib.idle_add(lambda: work() and None)

    def close_window(self):
        self.close()

    # Sizes

    def splitters(self):
        """Those with a first part of a fixed size, which is kept in pixels."""
        return {"upper": self.upper, "local": self.panes[LOCAL].splitter, "remote": self.panes[REMOTE].splitter}

    def shared(self):
        """Splitters that depend on the size of the window, and their current sizes.

        They are kept as shares. A maximized window is closed with other sizes
        than it is opened with, so positions in pixels could be outside it.
        """
        return {"middle": (self.middle, self.middle.get_width()), "lower": (self.lower, self.lower.get_height())}

    def restore(self):
        saved = self.presenter.state.values.get("gtk")
        saved = saved if isinstance(saved, dict) else {}
        sizes = {"width": 1180, "height": 820, "upper": 90, "local": 140, "remote": 140}
        sizes.update({name: size for name, size in saved.items() if isinstance(size, int) and size > 0})
        self.set_default_size(sizes["width"], sizes["height"])
        if saved.get("maximized") is True:
            self.maximize()
        for name, splitter in self.splitters().items():
            splitter.set_position(sizes[name])
        shares = {"middle": 0.5, "lower": 0.7}
        kept = saved.get("shares")
        if isinstance(kept, dict):
            shares.update({name: share for name, share in kept.items() if isinstance(share, float) and 0 < share < 1})

        def place(*_):
            # The sizes are only known when the window is on the screen.
            if not all(size for _, size in self.shared().values()):
                return GLib.SOURCE_CONTINUE
            for name, (splitter, size) in self.shared().items():
                splitter.set_position(round(size * shares[name]))
            return GLib.SOURCE_REMOVE

        self.add_tick_callback(place)

    def close_requested(self, _window):
        question = None if self.closing else self.presenter.closing_question()
        if question:
            def close():
                self.closing = True
                self.close()

            self.confirm("Quit", question, "Quit", close)
            return True
        width, height = self.get_default_size()
        self.presenter.state.values["gtk"] = {
            "width": width, "height": height, "maximized": self.is_maximized(),
            "shares": {name: splitter.get_position() / size for name, (splitter, size) in self.shared().items() if size},
            **{name: splitter.get_position() for name, splitter in self.splitters().items()}}
        self.presenter.state.save()
        GLib.source_remove(self.timer)
        return False


def main(left, right, queue, config, history, state):
    if not Gtk.init_check():
        raise ImportError("GTK cannot open a window on this display")
    GLib.set_prgname("bbcptui")
    GLib.set_application_name(TITLE)
    application = Gtk.Application(application_id="io.github.krg3.bbcptui", flags=Gio.ApplicationFlags.NON_UNIQUE)

    def activate(application):
        window = MainWindow(application, queue, config, history, state)
        window.presenter.open_first(left, right)
        window.present()
        window.presenter.tick()

    application.connect("activate", activate)
    application.run([])
