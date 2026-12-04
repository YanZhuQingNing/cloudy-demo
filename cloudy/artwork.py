"""Small original pixel illustrations rendered by Tk at the window's scale."""
import tkinter as tk


CLOUD = (
    "    rrrr     ",
    "   rr  rr    ",
    "  rr    rry  ",
    " bbb     yy  ",
    "bb        yy ",
    "bb        yy ",
    " bbbbbbbbbby ",
)


def pixel_cloud(canvas, x, y, size, ink=None):
    colors = {"r": "#de8278", "b": "#4a94ad", "y": "#dfaa4f"}
    for row, line in enumerate(CLOUD):
        for column, char in enumerate(line):
            if char != " ":
                left, top = x + column * size, y + row * size
                canvas.create_rectangle(left, top, left + size, top + size, outline="", fill=ink or colors[char])


def blend(left, right, ratio):
    a, b = bytes.fromhex(left[1:]), bytes.fromhex(right[1:])
    return "#" + bytes(round(x + (y - x) * ratio) for x, y in zip(a, b)).hex()


class PageHeader(tk.Canvas):
    def __init__(self, parent, colors, title_font, meta_font):
        super().__init__(parent, bg=colors.paper, highlightthickness=0, height=96)
        self.colors, self.title_font, self.meta_font = colors, title_font, meta_font
        self.page, self.detail = "", ""
        self.bind("<Configure>", self.paint)

    def show(self, page, detail):
        if (page, detail) != (self.page, self.detail):
            self.page, self.detail = page, detail
            self.paint()

    def paint(self, _event=None):
        c, width, height = self.colors, self.winfo_width(), self.winfo_height()
        self.delete("all")
        grid = blend(c.paper, c.ink, .09)
        for x in range(max(width // 2, 340), width - 4, 16):
            for y in range(9, height - 4, 16):
                self.create_rectangle(x, y, x+1, y+1, fill=grid, outline="")
        self.create_text(6, height / 2 - 10, text=self.page, font=self.title_font, fill=c.ink, anchor="w")
        self.create_text(8, height / 2 + 22, text=self.detail, font=self.meta_font, fill=c.muted, anchor="w")
        if width > 650:
            # A sheet, transfer path and cloud mirror the archive workflow.
            x, y = width - (326 if self.page == "归档任务" else 213), height // 2 - 16
            self.create_polygon(x + 4, y, x + 26, y, x + 34, y + 8, x + 34, y + 38,
                                x + 4, y + 38, fill=c.surface, outline=c.muted, width=2)
            self.create_line(x + 25, y + 1, x + 25, y + 9, x + 33, y + 9, fill=c.muted, width=2)
            for offset in (17, 23, 29):
                self.create_line(x + 10, y + offset, x + 24, y + offset, fill=c.muted)
            self.create_line(x + 46, y + 20, x + 99, y + 20, fill=c.muted, dash=(2, 4), arrow="last")
            pixel_cloud(self, x + 112, y, 5)
