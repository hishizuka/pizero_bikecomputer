import struct
from datetime import datetime
from time import monotonic

from . import ant_device


class ANT_Device_Temperature(ant_device.ANT_Device):
    ant_config = {
        "interval": (65535, 65535, 65535),  # 8192 for 4Hz, 65535 for 0.5Hz
        "type": 0x19,
        "transmission_type": 0x00,
        "channel_type": 0x00,  # Channel.Type.BIDIRECTIONAL_RECEIVE,
    }
    elements = ("temperature",)
    battery_page = 0x52
    pickle_key = "ant+_temperature_values"

    def add_struct_pattern(self):
        # (page), x, (evt_count), (2byte), (Low Temp: 1.5Byte), (High Temp: 1.5Byte),  Current Temp(2byte)
        self.structPattern[self.name] = struct.Struct("<xxxxxxh")

    def on_data(self, data):
        if data[0] == 0x01:
            self.values["temperature"] = round(
                self.structPattern[self.name].unpack(data[0:8])[0] / 100, 1
            )
            self.values["timestamp"] = datetime.now()
            self.values["timestamp_monotonic"] = monotonic()
        # Common Data Page 82 (0x52): Battery Status
        elif data[0] == 0x52:
            self.set_battery_page(data, self.values)
