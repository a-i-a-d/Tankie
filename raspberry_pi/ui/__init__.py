"""Tankie Pi UI (issue #197, skeleton).

A FastAPI app served by uvicorn, run as ``python3 -m ui`` from
``raspberry_pi/`` (or as the installed ``tankie-ui.service``). Everything is
behind HTTP Basic auth (single user, decision D19: no HTTPS, sessions or
roles).

Layout:
    config.py        ``/etc/tankie/ui.yaml`` loader + credential writer
    auth.py          scrypt password hashing + the Basic-auth ASGI middleware
    bridge_client.py async one-shot client for the serial bridge socket
    app.py           the FastAPI app factory and its routes
    __main__.py      ``python3 -m ui`` (serve) and ``set-password``
    static/          the single page (Control / Config tabs), plain JS/CSS
"""

__version__ = "0.1.0"
