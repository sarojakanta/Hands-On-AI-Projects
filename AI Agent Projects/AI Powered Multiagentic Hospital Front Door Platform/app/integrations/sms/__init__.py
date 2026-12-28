"""SMS providers. Each exposes ``send(to, body) -> provider message id``.

To use another gateway (for example an Indian DLT-registered provider), add a class with the same
``send`` method and select it in ``app.integrations.messaging.build_gateway``.
"""
