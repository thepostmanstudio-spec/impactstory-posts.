# Royalty-Free Audio Assets (`assets/audio/`)

Drop-in background music (BGM) and sound effects (SFX) used automatically by `automation/router.py` (`tool_render_reel_video`) during Reel audio mixing and ducking.

## Folder Structure

- `assets/audio/bgm/`
  - `heritage_tanpura_ambient.wav` — default warm royal Indian drone & soft ambient bed for `@culturegatha`
  - `impact_uplifting_ambient.wav` — default warm uplifting ambient bed for `@theimpactstory`
  - Drop any custom `.mp3` / `.wav` / `.m4a` tracks here (prefix with `heritage_` / `gatha_` for `@culturegatha` or `impact_` for `@theimpactstory`).
- `assets/audio/sfx/`
  - `whoosh.wav` — 0.65s cinematic scene-transition whoosh
  - `riser.wav` — 1.6s dramatic tension riser for hooks & reveals
  - Optional: when `ELEVENLABS_API_KEY` has `sound_generation` permission, `generate_elevenlabs_sfx(...)` can also synthesize custom SFX on the fly and fall back cleanly to these local files.

All bundled tracks are procedurally synthesized royalty-free originals with zero copyright claims.
