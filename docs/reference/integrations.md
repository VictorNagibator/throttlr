# HTTP integrations

See the guides for [FastAPI and Starlette](../guide/fastapi.md) and
[Flask and Django](../guide/flask-django.md) for complete examples.

## FastAPI

::: throttlr.integrations.fastapi.RateLimit
    options:
      heading_level: 3

## Starlette and any ASGI app

::: throttlr.integrations.starlette.RateLimitMiddleware
    options:
      heading_level: 3

::: throttlr.integrations.starlette.by_ip
    options:
      heading_level: 3

::: throttlr.integrations.starlette.by_network
    options:
      heading_level: 3

::: throttlr.integrations.starlette.by_header
    options:
      heading_level: 3

## Flask

::: throttlr.integrations.flask.RateLimit
    options:
      heading_level: 3

::: throttlr.integrations.flask.RateLimitExtension
    options:
      heading_level: 3

::: throttlr.integrations.flask.by_ip
    options:
      heading_level: 3

::: throttlr.integrations.flask.by_network
    options:
      heading_level: 3

::: throttlr.integrations.flask.by_header
    options:
      heading_level: 3

## Django

::: throttlr.integrations.django.rate_limit
    options:
      heading_level: 3

::: throttlr.integrations.django.RateLimitMiddleware
    options:
      heading_level: 3

::: throttlr.integrations.django.by_ip
    options:
      heading_level: 3

::: throttlr.integrations.django.by_network
    options:
      heading_level: 3

::: throttlr.integrations.django.by_header
    options:
      heading_level: 3

## Headers

::: throttlr.headers
    options:
      show_root_heading: false
      members: false

::: throttlr.headers.rate_limit_headers
    options:
      heading_level: 3

::: throttlr.headers.HeaderStyle
    options:
      heading_level: 3
