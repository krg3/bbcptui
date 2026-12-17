"""The watched folders in the terminal version."""

import curses

from .preferences import FieldError
from .tasks import ERRORS
from .ui import DELETE, ENTER, ESC, LineEdit, first_row, fit
from .watch.control import NOTICE_FIELDS, WATCH_FIELDS, Control

LABELS = 28


def fill_in(ui, title, fields, values, save, extra=()):
    """Ask for the fields of a form. `save(values)` may raise ValueError.

    `extra` has buttons as a key, a name, and work that gets the values and
    returns a message.
    """
    edits = {name: LineEdit(values[name]) for name, *_ in fields}
    state = {"field": 0, "offset": 0, "message": "", "style": "popup dim"}

    def current():
        return {name: edit.value for name, edit in edits.items()}

    def draw():
        y, x, height, width = ui.popup(min(len(fields) + 7, ui.size[1] - 2), min(100, ui.size[0] - 4), title)
        room = max(1, height - 4)
        state["offset"] = first_row(state["field"], state["offset"], room, len(fields))
        for line, (name, label, _, choices) in enumerate(fields[state["offset"]:state["offset"] + room]):
            at, row = line + state["offset"], y + line
            active = at == state["field"]
            ui.draw(row, x, f"{label:<{LABELS}}", "popup heading" if active else "popup")
            if choices:
                text = f" ‹ {dict(choices)[edits[name].value]} ›"
                ui.draw(row, x + LABELS, fit(text, width - LABELS), "field active" if active else "field")
            else:
                field = edits[name]
                if name == "password":
                    field = LineEdit("•" * len(field.value))
                    field.cursor = edits[name].cursor
                ui.field(row, x + LABELS, width - LABELS, field, active)
            ui.mouse.bind(row, x, width, ("field", at))
        ui.scrollbar(y, x + width + 1, room, state["offset"], len(fields), "popup heading")
        ui.draw(y + height - 3, x, state["message"] or fields[state["field"]][2],
                state["style"] if state["message"] else "popup dim", width)
        ui.popup_buttons(y + height - 1, x, (("Enter", "Save", "\n"), ("Tab", "Next", "\t"), ("←→", "Change", curses.KEY_RIGHT),
                                             *((label, name, key) for key, label, name, _ in extra), ("Esc", "Cancel", ESC)), width)

    def handle(key):
        name, _, _, choices = fields[state["field"]]
        if isinstance(key, tuple):
            state["field"] = key[1]
            return None
        state["message"] = ""
        if key == ESC:
            return (False,)
        try:
            for letter, _, _, work in extra:
                if key == letter:
                    state["message"], state["style"] = work(current()), "popup heading"
                    return None
            if key in ENTER:
                save(current())
                return (True,)
        except FieldError as error:
            state["field"] = next(at for at, field in enumerate(fields) if field[0] == error.field)
            state["message"], state["style"] = str(error), "popup bad"
        except ERRORS as error:
            state["message"], state["style"] = str(error), "popup bad"
        if key in ("\t", curses.KEY_DOWN):
            state["field"] = (state["field"] + 1) % len(fields)
        elif key in (curses.KEY_BTAB, curses.KEY_UP):
            state["field"] = (state["field"] - 1) % len(fields)
        elif choices:
            if key in (" ", curses.KEY_LEFT, curses.KEY_RIGHT):
                options = [value for value, _ in choices]
                step = -1 if key == curses.KEY_LEFT else 1
                edits[name].value = options[(options.index(edits[name].value) + step) % len(options)]
        else:
            edits[name].key(key)
        return None

    return ui.dialog(draw, handle)


def show(ui, servers):
    control, index, message = Control(servers), 0, ""
    while True:
        control.refresh()
        items = [("Watcher", "On. It also works while this program is closed." if control.running else "Off. Press S to start it.")]
        items += [(f"{watch.name}  ({'move' if watch.move else 'copy'})", control.status(watch)) for watch in control.watches]
        problem = message or (control.summary if control.bad else "")
        if problem:
            items.append(("Problem", problem))
        key, index = ui.choose(
            "Watched folders", items, index,
            (("A", "Add", "a"), ("Enter", "Edit", "\n"), ("P", "Pause", "p"), ("S", "Start, stop", "s"), ("N", "Notify", "n"),
             ("L", "Recent", "l"), ("T", "Try again", "t"), ("Del", "Remove", curses.KEY_DC), ("R", "Refresh", "r")),
            ("a", "p", "s", "n", "l", "t", "r", "e", *DELETE), "", 110,
        )
        message = ""
        watch = control.watches[index - 1] if 0 < index <= len(control.watches) else None
        try:
            if key == ESC:
                return
            if key == "a" or key in ("\n", "e") and watch:
                chosen = None if key == "a" else watch
                fill_in(ui, "Watched folder", WATCH_FIELDS, control.form(chosen), lambda form, chosen=chosen: control.save(chosen, form))
            elif key == "s" or key == "\n" and index == 0:
                control.stop() if control.running else control.start()
            elif key == "n":
                def test(form):
                    control.test_notices(form)()
                    return "The test was sent."

                fill_in(ui, "Notifications", NOTICE_FIELDS, control.notices(), control.save_notices, (("\x14", "^T", "Test", test),))
            elif key == "l":
                ui.show_text("Recent", "\n".join(control.recent()) or "Nothing was sent yet.")
            elif key == "t":
                control.retry()
            elif key == "p" and watch:
                control.toggle(watch)
            elif key in DELETE and watch:
                if ui.confirm("Remove", f"Stop watching “{watch.name}”? This deletes no files.", "Remove"):
                    control.remove(watch)
        except ERRORS as error:
            message = str(error)
