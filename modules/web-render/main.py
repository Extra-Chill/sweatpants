"""Sweatpants adapter for web-render: fetch or headless-render a public URL.

Runs from this host's own IP (no proxy pool). See README.md for the contract
and web_render_core.py for the SSRF guard and rate/concurrency caps.
"""
import sys
from pathlib import Path
from typing import Any, AsyncIterator

from sweatpants import Module

# The daemon loads entrypoints with spec_from_file_location, not as packages.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from web_render_core import WebRenderError, normalize_inputs, render  # noqa: E402


class WebRender(Module):
    """Return one result: status_code, final_url, html, mode, elapsed_ms."""

    @classmethod
    def validate_inputs(cls, inputs: dict[str, Any]) -> None:
        normalize_inputs(inputs)

    async def run(
        self, inputs: dict[str, Any], settings: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        request = normalize_inputs(inputs)
        await self.log(f"web-render {request.mode} {request.url} (timeout {request.timeout:g}s)")
        try:
            result = await render(request, log=self.log)
        except WebRenderError as exc:
            raise RuntimeError(
                f"web-render {request.mode} failed for {request.url}: {exc}"
            ) from None
        await self.log(
            f"web-render {result.mode} -> {result.status_code} {result.final_url} "
            f"({len(result.html)} chars, {result.elapsed_ms} ms)"
        )
        yield result.as_dict()
