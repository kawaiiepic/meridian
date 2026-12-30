"""Meridian: a Safari-styled browser built on GTK 4 and WebKitGTK."""
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gsk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("WebKit", "6.0")
gi.require_version("Soup", "3.0")

APP_ID = "app.meridian.Browser"
APP_NAME = "Meridian"
