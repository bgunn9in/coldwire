"""One tooltip at a time, accessible by pointer or keyboard focus."""

import tkinter as tk
from tkinter import ttk


class Tooltips:
    def __init__(self, root):
        self.root = root
        self.widget = self.pending = self.popup = None

    def attach(self, widget, text):
        for event in ('<Enter>', '<FocusIn>'):
            widget.bind(event, lambda event: self.schedule(widget, text, event), add='+')
        for event in ('<Leave>', '<FocusOut>', '<ButtonPress>', '<KeyPress>', '<Unmap>', '<Destroy>'):
            widget.bind(event, lambda _: self.hide(widget), add='+')

    def schedule(self, widget, text, event=None):
        self.hide()
        self.widget = widget
        pointer = (event.x_root, event.y_root) if event and event.type == tk.EventType.Enter else None
        self.pending = self.root.after(500, self.show, text, pointer)

    def hide(self, widget=None):
        if widget is not None and widget is not self.widget:
            return
        if self.pending is not None:
            self.root.after_cancel(self.pending)
            self.pending = None
        self.widget = None
        popup, self.popup = self.popup, None
        if popup is not None and popup.winfo_exists():
            popup.destroy()

    def show(self, text, pointer):
        self.pending = None
        widget = self.widget
        if widget is None or not widget.winfo_ismapped():
            return
        owner = widget.winfo_toplevel()
        popup = tk.Toplevel(owner)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.transient(owner)
        popup.configure(bg=ttk.Style(owner).lookup('Tooltip.TLabel', 'bordercolor'))
        ttk.Label(popup, text=text, style='Tooltip.TLabel', wraplength=320,
                  justify='left', padding=(10, 7)).pack(padx=1, pady=1)
        popup.update_idletasks()
        if pointer:
            x, anchor = pointer
            x += 12
            y = anchor + 18
        else:
            x, anchor = widget.winfo_rootx(), widget.winfo_rooty()
            y = anchor + widget.winfo_height() + 6
        left, top = owner.winfo_rootx(), owner.winfo_rooty()
        right, bottom = left + owner.winfo_width(), top + owner.winfo_height()
        width, height = popup.winfo_reqwidth(), popup.winfo_reqheight()
        x = max(left, min(x, right - width))
        if y + height > bottom:
            y = anchor - height - 6
        y = max(top, y)
        # Negative virtual desktop coordinates require a signed absolute offset.
        popup.geometry(f'+{x}+{y}')
        self.popup = popup
        popup.deiconify()
        popup.lift(owner)
