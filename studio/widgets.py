"""Small custom widgets used to give Tkinter a coherent dark desktop look."""
from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont

from . import theme as T


def rounded_rect(canvas, x1, y1, x2, y2, r, **kwargs):
    r = max(0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, splinesteps=12, **kwargs)


class RoundedButton(tk.Canvas):
    """Flat pill button with hover state and reliable disabled handling."""

    STYLES = {
        "primary": (T.ACCENT, T.ACCENT_DARK, T.ACCENT_HOVER, ""),
        "secondary": (T.SURFACE_2, T.TEXT, T.SURFACE_3, T.BORDER),
        "ghost": (T.SURFACE, T.TEXT_SOFT, T.SURFACE_2, T.BORDER_SOFT),
        "danger": (T.RED_SOFT, T.RED, "#4A2029", "#5B2833"),
        "blue": (T.BLUE_SOFT, T.BLUE, "#173E63", "#24547F"),
        "amber": (T.AMBER_SOFT, T.AMBER, "#4A341A", "#60441F"),
        "chip": (T.SURFACE_2, T.TEXT_SOFT, T.SURFACE_3, T.BORDER_SOFT),
    }

    def __init__(self, master, text="", command=None, width=120, height=40,
                 style="secondary", font=None, radius=10, padx=14, **kwargs):
        bg = kwargs.pop("bg", master.cget("bg"))
        super().__init__(master, width=width, height=height, bg=bg, highlightthickness=0,
                         bd=0, cursor="hand2", **kwargs)
        self._text = text
        self._command = command
        self._width, self._height = width, height
        self._style = style
        self._radius = radius
        self._font = font or T.font(10, "bold")
        self._padx = padx
        self._enabled = True
        self._hover = False
        self._active = False
        self._custom_colors = None
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self._draw()

    def _draw(self):
        self.delete("all")
        if self._custom_colors:
            fill, fg, hover, border = self._custom_colors
        else:
            fill, fg, hover, border = self.STYLES.get(self._style, self.STYLES["secondary"])
        if not self._enabled:
            fill, fg, hover, border = T.SURFACE, T.DIM, T.SURFACE, T.BORDER_SOFT
        elif self._hover:
            fill = hover
        w, h = self._width, self._height
        if border:
            rounded_rect(self, 0, 0, w, h, self._radius, fill=border, outline="")
            rounded_rect(self, 1, 1, w - 1, h - 1, max(0, self._radius - 1), fill=fill, outline="")
        else:
            rounded_rect(self, 0, 0, w, h, self._radius, fill=fill, outline="")
        if self._active:
            rounded_rect(self, 2, 2, w - 2, h - 2, max(0, self._radius - 2), fill="", outline=T.ACCENT, width=1)
        self.create_text(w / 2, h / 2 - 1, text=self._text, fill=fg, font=self._font)

    def _on_enter(self, _):
        if self._enabled:
            self._hover = True
            self._draw()

    def _on_leave(self, _):
        self._hover = False
        self._draw()

    def _on_press(self, _):
        if self._enabled:
            self._active = True
            self._draw()

    def _on_release(self, event):
        was = self._active
        self._active = False
        self._draw()
        if self._enabled and was and self._command:
            try:
                if 0 <= event.x <= self._width and 0 <= event.y <= self._height:
                    self._command()
            except Exception:
                raise

    def set_text(self, text):
        if text != self._text:
            self._text = text
            self._draw()

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)
        self._hover = False
        self.configure(cursor="hand2" if self._enabled else "arrow")
        self._draw()

    def set_active(self, active):
        self._active = bool(active)
        self._draw()

    def set_style(self, style, colors=None):
        self._style = style
        self._custom_colors = colors
        self._draw()

    def configure_size(self, width, height):
        self._width, self._height = width, height
        self.configure(width=width, height=height)
        self._draw()


class Card(tk.Frame):
    def __init__(self, master, bg=None, border=None, radius=14, padx=0, pady=0, **kwargs):
        bg = bg or T.SURFACE
        border = border or T.BORDER_SOFT
        super().__init__(master, bg=bg, highlightbackground=border, highlightcolor=border,
                         highlightthickness=1, bd=0, **kwargs)
        self.body_bg = bg


class Segmented(tk.Frame):
    def __init__(self, master, options, value=None, command=None, bg=None, height=36, min_width=84):
        bg = bg or master.cget("bg")
        super().__init__(master, bg=bg)
        self.options = options
        self.value = value if value is not None else options[0][1]
        self.command = command
        self.buttons = {}
        for label, val in options:
            b = RoundedButton(self, text=label, width=min_width, height=height, style="ghost",
                              radius=9, font=T.font(9, "bold"), padx=8,
                              command=lambda v=val: self.select(v))
            b.pack(side="left", padx=(0, 6))
            self.buttons[val] = b
        self._refresh()

    def _refresh(self):
        for val, b in self.buttons.items():
            if val == self.value:
                b.set_style("custom", (T.ACCENT_SOFT, T.ACCENT, "#124B3B", T.ACCENT))
            else:
                b.set_style("ghost")

    def select(self, val, notify=True):
        if val not in self.buttons:
            return
        self.value = val
        self._refresh()
        if notify and self.command:
            self.command(val)

    def set_value(self, val, notify=False):
        if val in self.buttons:
            self.select(val, notify=notify)

    def set_enabled(self, enabled):
        for b in self.buttons.values():
            b.set_enabled(enabled)


class ProgressBar(tk.Canvas):
    def __init__(self, master, height=10, bg=None, track=None, fill=None, **kwargs):
        self._parent_bg = bg or master.cget("bg")
        super().__init__(master, height=height, bg=self._parent_bg, highlightthickness=0, bd=0, **kwargs)
        self._h = height
        self._track = track or T.SURFACE_3
        self._fill = fill or T.ACCENT
        self._value = 0.0
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", lambda e: self._draw())

    def set(self, value):
        self._value = max(0.0, min(1.0, float(value)))
        self._draw()

    def _draw(self):
        self.delete("all")
        w = max(2, self.winfo_width())
        h = self._h
        r = h / 2.0
        rounded_rect(self, 0, 0, w, h, r, fill=self._track, outline="")
        if self._value > 0.005:
            fw = max(h, w * self._value)
            rounded_rect(self, 0, 0, fw, h, r, fill=self._fill, outline="")


class ScrollFrame(tk.Frame):
    """Vertically scrollable container that keeps its scrollbar subtle."""

    def __init__(self, master, bg=None, **kwargs):
        bg = bg or master.cget("bg")
        super().__init__(master, bg=bg, **kwargs)
        self.canvas = tk.Canvas(self, bg=bg, highlightthickness=0, bd=0)
        self.scroll = tk.Scrollbar(self, orient="vertical", command=self.canvas.yview,
                                   width=8, relief="flat", bd=0, highlightthickness=0,
                                   troughcolor=bg, bg=T.SURFACE_3, activebackground=T.ACCENT)
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, bg=bg)
        self._win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", self._on_configure)
        self.canvas.bind("<Configure>", self._on_canvas)
        self.canvas.bind("<Enter>", lambda e: self.canvas.bind_all("<MouseWheel>", self._on_wheel))
        self.canvas.bind("<Leave>", lambda e: self.canvas.unbind_all("<MouseWheel>"))

    def _on_configure(self, _):
        self.canvas.configure(scrollregion=self.canvas.bbox("all"))

    def _on_canvas(self, event):
        self.canvas.itemconfigure(self._win, width=event.width)

    def _on_wheel(self, event):
        if self.inner.winfo_reqheight() > self.canvas.winfo_height():
            self.canvas.yview_scroll(int(-event.delta / 120), "units")


class StatTile(tk.Frame):
    def __init__(self, master, label, value="0.00", unit="", accent=None, bg=None, width=None):
        bg = bg or T.SURFACE_2
        super().__init__(master, bg=bg, highlightbackground=T.BORDER_SOFT, highlightthickness=1, bd=0)
        if width:
            self.configure(width=width)
            self.pack_propagate(False)
        self._accent = accent or T.ACCENT
        top = tk.Frame(self, bg=bg)
        top.pack(fill="x", padx=12, pady=(10, 0))
        tk.Frame(top, bg=self._accent, width=3, height=12).pack(side="left", padx=(0, 6))
        tk.Label(top, text=label, bg=bg, fg=T.MUTED, font=T.font(9)).pack(side="left")
        self.val_row = tk.Frame(self, bg=bg)
        self.val_row.pack(fill="x", padx=12, pady=(2, 10))
        self.value = tk.Label(self.val_row, text=value, bg=bg, fg=T.TEXT, font=T.font(20, "bold", numeric=True))
        self.value.pack(side="left", anchor="s")
        self.unit = tk.Label(self.val_row, text=unit, bg=bg, fg=T.MUTED, font=T.font(9))
        self.unit.pack(side="left", anchor="s", padx=(4, 0), pady=(0, 4))

    def set(self, value, unit=None, color=None):
        self.value.configure(text=value, fg=color or T.TEXT)
        if unit is not None:
            self.unit.configure(text=unit)


class Field(tk.Frame):
    """Label + dark Entry with optional suffix / hint."""

    def __init__(self, master, label, value="", width=12, suffix="", hint="", bg=None, numeric=False, **kwargs):
        bg = bg or master.cget("bg")
        super().__init__(master, bg=bg)
        self.bg = bg
        tk.Label(self, text=label, bg=bg, fg=T.MUTED, font=T.font(9), anchor="w").pack(fill="x")
        self.row = tk.Frame(self, bg=T.BG_DEEP, highlightbackground=T.BORDER, highlightthickness=1, bd=0)
        self.row.pack(fill="x", pady=(4, 0))
        self.var = tk.StringVar(value=str(value))
        self.entry = tk.Entry(self.row, textvariable=self.var, width=width, bg=T.BG_DEEP, fg=T.TEXT,
                              insertbackground=T.ACCENT, relief="flat", bd=0,
                              disabledbackground=T.BG_DEEP, disabledforeground=T.MUTED,
                              readonlybackground=T.BG_DEEP,
                              font=T.font(11, "bold", numeric=numeric) if numeric else T.font(10),
                              highlightthickness=0, **kwargs)
        self.entry.pack(side="left", fill="x", expand=True, padx=(10, 2), pady=7)
        if suffix:
            tk.Label(self.row, text=suffix, bg=T.BG_DEEP, fg=T.DIM, font=T.font(8)).pack(side="left", padx=(0, 8))
        self.entry.bind("<FocusIn>", lambda e: self.row.configure(highlightbackground=T.ACCENT))
        self.entry.bind("<FocusOut>", lambda e: self.row.configure(highlightbackground=T.BORDER))
        self.entry.bind("<Return>", lambda e: self._on_return())
        self._return_cb = None
        if hint:
            tk.Label(self, text=hint, bg=bg, fg=T.DIM, font=T.font(8), anchor="w").pack(fill="x", pady=(3, 0))

    def _on_return(self):
        if self._return_cb:
            self._return_cb()

    def on_return(self, cb):
        self._return_cb = cb

    def get(self):
        return self.var.get().strip()

    def set(self, value):
        self.var.set(str(value))

    def set_enabled(self, enabled):
        state = "normal" if enabled else "disabled"
        self.entry.configure(state=state)


def divider(master, bg=None, pady=8):
    f = tk.Frame(master, bg=bg or master.cget("bg"))
    f.pack(fill="x", pady=pady)
    tk.Frame(f, bg=T.BORDER_SOFT, height=1).pack(fill="x")
    return f


def badge(master, text, fg=T.ACCENT, bg=T.ACCENT_SOFT, border="", font=None, padx=9, pady=3):
    f = tk.Frame(master, bg=bg, highlightbackground=border or bg, highlightthickness=1 if border else 0, bd=0)
    tk.Label(f, text=text, bg=bg, fg=fg, font=font or T.font(8, "bold")).pack(padx=padx, pady=pady)
    return f
