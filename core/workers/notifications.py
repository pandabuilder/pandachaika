import logging

import django.utils.timezone as django_tz
from django.db import close_old_connections

from core.workers.schedulers import BaseScheduler

logger = logging.getLogger(__name__)


class NotificationDispatcher(BaseScheduler):
    """Sends the queued notifications (see viewer.notifications.dispatch), and retries the failed ones."""

    thread_name = "notification_dispatcher"

    @staticmethod
    def timer_to_seconds(timer: float) -> float:
        """The timer is in seconds (``notifications.dispatch_interval_seconds``)."""
        return timer

    def job(self) -> None:
        while not self.stop.is_set():
            seconds_to_wait = self.wait_until_next_run()
            if self.stop.wait(timeout=seconds_to_wait):
                return

            try:
                close_old_connections()
                from viewer.notifications.dispatch import process_notifications

                result = process_notifications(self.settings)
                if result:
                    logger.info(
                        "Notifications: %s sent, %s released, %s retrying, %s failed, %s cancelled, %s pruned.",
                        result.sent,
                        result.released,
                        result.retried,
                        result.failed,
                        result.cancelled,
                        result.pruned,
                    )
            except Exception as e:
                logger.critical("Error while sending notifications: %s", e)
                self.report_error(e)
            finally:
                # Always record the run, so a failing run doesn't make the scheduler spin.
                self.update_last_run(django_tz.now())
                close_old_connections()
