"""D-ZAK-01 (radecki07, 2026-12-13): ElevenLabs TTS output for OpenAI Realtime.

Applied at image build time to a pinned upstream checkout. Every edit asserts
its marker occurs exactly once, so an upstream change fails the build instead
of producing a half-patched add-on.

TTS_PROVIDER=elevenlabs:
  * the Realtime session answers with output_modalities=["text"] (no OpenAI audio),
  * pipecat's streaming ElevenLabsTTSService (WebSocket, PCM 24 kHz) speaks it,
  * text deltas stamp the turn timeline like audio deltas did,
  * a text-only response is not treated as a silent (declined) turn.
"""
import pathlib
import sys

APP = pathlib.Path(sys.argv[1])
RUN_SH = pathlib.Path(sys.argv[2])


def patch(path, old, new):
    p = APP / path
    s = p.read_text(encoding="utf-8")
    n = s.count(old)
    if n != 1:
        raise SystemExit(f"jadzia_patch: marker found {n}x in {path}: {old[:70]!r}")
    p.write_text(s.replace(old, new), encoding="utf-8")


# --- main.py: session in text modality --------------------------------------
patch(
    "main.py",
    "        session_properties = SessionProperties(\n",
    "        _jadzia_el = os.environ.get(\"TTS_PROVIDER\", \"openai\") == \"elevenlabs\"\n"
    "        session_properties = SessionProperties(\n"
    "            output_modalities=([\"text\"] if _jadzia_el else None),\n",
)
patch(
    "main.py",
    "                output=AudioOutput(voice=self.voice, speed=self.openai_speed)\n",
    "                output=(None if _jadzia_el else AudioOutput(voice=self.voice, speed=self.openai_speed))\n",
)
# text-only response is a real reply, not a declined wake
patch(
    "main.py",
    "                if getattr(part, \"type\", None) in (\"output_audio\", \"audio\"):\n",
    "                if getattr(part, \"type\", None) in (\"output_audio\", \"audio\", \"output_text\", \"text\"):\n",
)
# text deltas stamp the timeline / response observers like audio deltas
patch(
    "main.py",
    "    def _observe_server_event(self, event_type: str, _message) -> None:\n",
    "    async def _handle_evt_text_delta(self, evt):  # type: ignore[override]\n"
    "        responses = getattr(self, \"_responses_with_audio\", None)\n"
    "        if responses is None:\n"
    "            responses = self._responses_with_audio = set()\n"
    "        response_id = getattr(evt, \"response_id\", None)\n"
    "        if response_id not in responses:\n"
    "            responses.add(response_id)\n"
    "            if len(responses) > 64:\n"
    "                responses.clear()\n"
    "                responses.add(response_id)\n"
    "            timeline = self._timeline()\n"
    "            if timeline is not None:\n"
    "                timeline.mark(\"first_model_audio\")\n"
    "            callback = getattr(self, \"on_response_audio\", None)\n"
    "            if callback is not None:\n"
    "                try:\n"
    "                    callback()\n"
    "                except Exception as e:\n"
    "                    logger.debug(f\"response-text observer failed: {e!r}\")\n"
    "        await super()._handle_evt_text_delta(evt)\n"
    "\n"
    "    def _observe_server_event(self, event_type: str, _message) -> None:\n",
)

# --- websocket_handler.py: ElevenLabs TTS right after the LLM ---------------
patch(
    "websocket_handler.py",
    "        connection.records_audio = self._claim_recording(client_id)\n",
    "        connection.records_audio = self._claim_recording(client_id)\n"
    "        _jadzia_tts = _jadzia_make_tts()\n",
)
s = (APP / "websocket_handler.py").read_text(encoding="utf-8")
old = "                openai_service,\n"
n = s.count(old)
if n != 2:
    raise SystemExit(f"jadzia_patch: openai_service marker found {n}x (expected 2)")
s = s.replace(old, "                openai_service,\n                *([_jadzia_tts] if _jadzia_tts else []),\n")
s += '''

def _jadzia_make_tts():
    """ElevenLabs streaming TTS for the text-modality Realtime session (D-ZAK-01)."""
    import os as _os
    if _os.environ.get("TTS_PROVIDER", "openai") != "elevenlabs":
        return None
    from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
    from pipecat.transcriptions.language import Language
    key = _os.environ.get("ELEVENLABS_API_KEY", "")
    if not key:
        logger.error("TTS_PROVIDER=elevenlabs but elevenlabs_api_key is empty - no speech output")
    lang = (_os.environ.get("ELEVENLABS_LANGUAGE") or "pl").strip()
    try:
        language = Language(lang)
    except ValueError:
        language = Language.PL
    model = (_os.environ.get("ELEVENLABS_MODEL") or "eleven_flash_v2_5").strip()
    voice = (_os.environ.get("ELEVENLABS_VOICE_ID") or "").strip()
    logger.info(f"🇵🇱 ElevenLabs TTS: model={model} voice={voice} lang={lang} (24 kHz PCM, streaming)")
    return ElevenLabsTTSService(
        api_key=key,
        voice_id=voice,
        model=model,
        sample_rate=24000,
        params=ElevenLabsTTSService.InputParams(language=language),
    )
'''
(APP / "websocket_handler.py").write_text(s, encoding="utf-8")
r = RUN_SH.read_text(encoding="utf-8")
marker = "# Start the application\n"
if r.count(marker) != 1:
    raise SystemExit("jadzia_patch: run.sh marker")
r = r.replace(marker, (
    "# --- ElevenLabs TTS (fork radecki07, D-ZAK-01) ---\n"
    "TTS_PROVIDER=$(bashio::config 'tts_provider')\n"
    "ELEVENLABS_API_KEY=$(bashio::config 'elevenlabs_api_key')\n"
    "ELEVENLABS_VOICE_ID=$(bashio::config 'elevenlabs_voice_id')\n"
    "ELEVENLABS_MODEL=$(bashio::config 'elevenlabs_model')\n"
    "ELEVENLABS_LANGUAGE=$(bashio::config 'elevenlabs_language')\n"
    "export TTS_PROVIDER ELEVENLABS_API_KEY ELEVENLABS_VOICE_ID ELEVENLABS_MODEL ELEVENLABS_LANGUAGE\n\n"
) + marker)
RUN_SH.write_text(r, encoding="utf-8")
print("jadzia_patch: OK")
