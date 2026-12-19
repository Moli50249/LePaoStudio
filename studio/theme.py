"""LePao Studio visual tokens."""

BG = "#08111E"
BG_DEEP = "#050C16"
SIDEBAR = "#0A1625"
SURFACE = "#0F1D2F"
SURFACE_2 = "#13253A"
SURFACE_3 = "#192E47"
BORDER = "#223A56"
BORDER_SOFT = "#162B42"
TEXT = "#EAF3FD"
TEXT_SOFT = "#C3D5E9"
MUTED = "#8299B5"
DIM = "#5C7591"
ACCENT = "#35E6A6"
ACCENT_HOVER = "#5BF1BA"
ACCENT_DARK = "#06271D"
ACCENT_SOFT = "#0D3A2F"
BLUE = "#6CB6FF"
BLUE_SOFT = "#11314F"
AMBER = "#FFB454"
AMBER_SOFT = "#3B2A16"
RED = "#FF6F7D"
RED_SOFT = "#3B1922"
PURPLE = "#B89CFF"

FONT = "Microsoft YaHei UI"
FONT_NUM = "Bahnschrift SemiBold"


def font(size=10, weight="normal", numeric=False):
    return (FONT_NUM if numeric else FONT, size, weight)
