from typing import NamedTuple


class Palette(NamedTuple):
    label: str
    paper: str
    surface: str
    ink: str
    muted: str
    accent: str
    nav: str
    nav_active: str
    soft: str
    selection: str


THEMES = {
    "paper": Palette("暖纸方格", "#f8f5ee", "#fffdf8", "#302c26", "#6d6358", "#963f2b",
                     "#342d26", "#684f40", "#f0eade", "#f5dfcc"),
    "forest": Palette("松林绿", "#f6f7f3", "#ffffff", "#20342f", "#51675f", "#155444",
                      "#17352f", "#295347", "#e1e9e2", "#c9e7db"),
    "ocean": Palette("海湾蓝", "#eff5fa", "#ffffff", "#18314b", "#4d657b", "#22578b",
                     "#152f50", "#284d74", "#dce9f4", "#c1ddf5"),
    "night": Palette("石墨夜色", "#202429", "#292e34", "#edf1f4", "#c0c8cf", "#52668c",
                     "#14181d", "#374456", "#38424e", "#455775"),
}

DEFAULT_THEME = "paper"
