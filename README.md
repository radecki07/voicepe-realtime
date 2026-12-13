# voicepe-realtime — fork radecki07 (Jadzia)

Fork of [TristanBrotherton/voicepe-realtime](https://github.com/TristanBrotherton/voicepe-realtime) (MIT, see LICENSE).

Add-on `jadzia_realtime` = upstream add-on pinned at `051eab4ac872a65b2a5e9e7129cbe1fb930df6e6`, patched at build time by
`jadzia_realtime/jadzia_patch.py`: with `tts_provider: elevenlabs` the OpenAI Realtime session
answers in text and pipecat's streaming `ElevenLabsTTSService` (WebSocket, PCM 24 kHz,
`eleven_flash_v2_5`) speaks it — for a natural Polish voice. `tts_provider: openai` = upstream behaviour.

No keys in this repo. Keys are add-on options set in Home Assistant.
