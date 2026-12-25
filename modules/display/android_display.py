from .display_core import Display


class AndroidDisplay(Display):
    """Qt output on Android; the panel is managed by Android itself."""

    has_touch = True
    color = 1 << 24

    def __init__(self, config):
        super().__init__(config)
        config.G_DISPLAY_PARAM["USE_DRM"] = False
        self.size = config.board_preset.display.size or self.size

    def set_screen_size(self, width, height):
        self.size = (width, height)
