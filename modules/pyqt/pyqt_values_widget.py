from .components.radar_panel import RadarPanel
from .pyqt_screen_widget import ScreenWidget

#################################
# values only widget
#################################


class ValuesWidget(ScreenWidget):
    """Keep rows flexible when the available viewport height changes."""

    def create_layout_widget(self, name):
        if name == "Radar":
            return RadarPanel(self.sensor.sensor_ant.get_radar_snapshot, self)
        return super().create_layout_widget(name)

    def set_font_size(self, length):
        super().set_font_size(length)
        if "Radar" in self.item_layout:
            # Leave room for the label and the value in each equal-height row.
            row_height = self.height() // (self.max_height + 1)
            self.font_size = min(self.font_size, max(1, int(row_height * 0.48)))
