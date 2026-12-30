"""Pulling a tab out of the sidebar: into a window of its own, or into another window's sidebar."""
from gi.repository import Gdk, GObject, Graphene, Gtk


class Loose(GObject.Object):
    """The tab being dragged. Only Meridian itself understands this type."""
    __gtype_name__ = "MeridianLooseTab"
    tab = None
    taken = False


def start(tab, gesture):
    surface, device = tab.win.get_surface(), gesture.get_device()
    if not surface or not device or tab.closed:
        return
    gesture.set_state(Gtk.EventSequenceState.DENIED)
    gesture.reset()
    loose = Loose()
    loose.tab = tab
    look = Gtk.WidgetPaintable.new(tab.button).get_current_image()
    drag = Gdk.Drag.begin(surface, device, Gdk.ContentProvider.new_for_value(loose), Gdk.DragAction.MOVE, 0, 0)
    if not drag:
        return
    icon = Gtk.DragIcon.get_for_drag(drag)
    icon.set_child(Gtk.Picture(paintable=look, can_shrink=False, css_classes=["loosetab"]))
    drag.set_hotspot(20, 17)
    tab.button.add_css_class("loose")

    def over(drag, *_):
        if getattr(tab, "_drag", None) is not drag:
            return
        tab._drag = None
        tab.button.remove_css_class("loose")
        drag.drop_done(True)

    def cancelled(drag, _reason):
        # Dropped where nothing takes tabs. Escape looks the same on Wayland.
        over(drag)
        if not loose.taken and not tab.closed:
            tab.win.tear_off(tab)
    tab._drag = drag        # keeps it alive
    drag.connect("dnd-finished", over)
    drag.connect("cancel", cancelled)


def accept(win, area):
    """Lets the list of tabs in `win` take tabs, also from itself."""
    target = Gtk.DropTarget.new(Loose, Gdk.DragAction.MOVE)

    def fits(tab):
        return not tab.closed and tab.win.is_private == win.is_private

    def dropped(_target, loose, _x, y):
        if not fits(loose.tab):
            return False
        loose.taken = True
        ok, p = area.compute_point(win.tab_list, Graphene.Point().init(0, y))
        win.take(loose.tab, win.row_at(p.y if ok else 0))
        return True
    target.connect("drop", dropped)
    area.add_controller(target)
