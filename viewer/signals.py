from django.dispatch import Signal


# Sent by the parser after a gallery matching wanted galleries was processed by a downloader.
# Arguments: gallery, archive (None if the downloader didn't create one), wanted_gallery_list.
# The archive download may still be going on (torrents, queued downloads): see viewer.notifications.dispatch.
wanted_gallery_found = Signal()
