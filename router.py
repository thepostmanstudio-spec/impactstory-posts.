#!/usr/bin/env python3
"""Root CLI entrypoint for the Gemini Function Calling AI Router (delegates to automation/router.py)."""
from automation.router import (  # noqa: F401
    ROUTER_TOOLS,
    RouterContext,
    animate_visual_clip,
    canva_autofill_and_export,
    main,
    poll_and_route,
    route_telegram_text,
    route_telegram_voice,
    run_ai_router,
    tool_design_overlay,
    tool_generate_visual,
    tool_generate_voiceover,
    tool_publish_to_instagram,
    tool_render_reel_video,
    tool_send_telegram_preview,
)

if __name__ == "__main__":
    main()
