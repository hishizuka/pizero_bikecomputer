"""Boot launcher shown before pizero_bikecomputer on Raspberry Pi MIP boards.

Keep this package initializer empty: the boot entry point must stay cheap so
that resuming an unfinished ride does not load Pillow, gpiod or numpy.
"""
