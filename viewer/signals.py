from django.dispatch import Signal


# Sent by the parser after a gallery matching wanted galleries was processed by a downloader.
# Arguments: gallery, archive (None if the downloader didn't create one), wanted_gallery_list.
# The archive download may still be going on (torrents, queued downloads): see viewer.notifications.dispatch.
wanted_gallery_found = Signal()

# Sent when a worker task (TaskQueue) is marked failed: it raised, timed out, or crashed its worker too many times.
# Arguments: task.
task_failed = Signal()

# Sent when a provider starts banning the server (a new ban, not one already known). Arguments: provider, seconds, url.
provider_banned = Signal()

# Sent when a run of a background scheduler fails. Arguments: name (the scheduler's thread name), error.
scheduler_error = Signal()

# Sent when an archive file check finished checking all its archives. Arguments: check.
archive_file_check_finished = Signal()

# Sent after galleries were submitted to the submit queue.
# Arguments: submit_group, reason, submitted_by (username, "" for anonymous), extra (the non-URL lines), and urls:
# one dict per URL, {"url", "status", "link" (the existing gallery), "reason" (the existing gallery's)}, status being
# "new", "in_queue", "in_queue_no_archive", "deleted", "denied", "present_public" or "present_private".
galleries_submitted = Signal()
