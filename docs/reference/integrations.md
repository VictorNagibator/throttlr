# HTTP integrations

See the [guide](../guide/fastapi.md) for complete examples.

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
