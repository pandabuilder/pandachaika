"""Notifications users set up on their profile: which events they receive, and where (Pushover, webhooks, email).

- ``events``: the event types, and who may receive them.
- ``payloads``: the message of each event type, built when it's sent.
- ``channels``: the services messages are sent to.
- ``dispatch``: queues notifications as ``NotificationDelivery`` rows, and sends them (``process_notifications``,
  run by the ``notification_dispatcher`` scheduler).
- ``receivers``: queue notifications from the signals of the rest of the app.
"""
