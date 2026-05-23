def classFactory(iface):
    from .segment_replacer_plugin import SegmentReplacerPlugin
    return SegmentReplacerPlugin(iface)
