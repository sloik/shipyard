"""Stateless Nightshift viewer presentation; core authority stays outside this package."""

from .presentation import HTML_TEMPLATE, render_static_shim

__all__ = ["HTML_TEMPLATE", "render_static_shim"]
