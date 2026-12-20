"""Odcisk glosu (0.1.34, 2026-12-20, Narcyzowa 87) - rozpoznawanie mowcy w rozmowie ciaglej.

Model CAM++ (wespeaker, VoxCeleb) przez sherpa-onnx, ok. 20 ms na 1,5 s mowy (CPU).
Wzorzec sesji = pierwsza wypowiedz po slowie wybudzenia; kolejne fragmenty porownywane cosinusem.
Bez modelu (brak pliku/biblioteki) wszystko jest przepuszczane - rozmowa dziala jak przed 0.1.34.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger("krzeslaw.odcisk")

MODEL = os.environ.get("KRZ_ODCISK_MODEL", "/app/campp.onnx")


class Odcisk:
    def __init__(self):
        self.ex = None
        try:
            import numpy as np  # noqa: F401
            import sherpa_onnx

            cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=MODEL, num_threads=2)
            if not cfg.validate():
                raise RuntimeError("zla konfiguracja modelu")
            self.ex = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
            log.info("odcisk: model %s gotowy (wymiar %d)", os.path.basename(MODEL), self.ex.dim)
        except Exception as e:  # noqa: BLE001
            log.warning("odcisk: wylaczony (%r) - wszystko przepuszczam", e)

    @property
    def dziala(self) -> bool:
        return self.ex is not None

    def wektor(self, pcm: bytes, rate: int = 16000):
        """PCM16 mono -> znormalizowany wektor albo None (za krotko / brak modelu)."""
        if self.ex is None or len(pcm) < rate * 2 * 0.6:
            return None
        import numpy as np

        a = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0
        s = self.ex.create_stream()
        s.accept_waveform(rate, a)
        s.input_finished()
        if not self.ex.is_ready(s):
            return None
        v = np.array(self.ex.compute(s), dtype=np.float32)
        n = float(np.linalg.norm(v))
        return v / n if n > 0 else None

    @staticmethod
    def podobne(a, b) -> float:
        return float((a * b).sum())

    @staticmethod
    def dolicz(ref, v, waga: float = 0.2):
        import numpy as np

        r = ref * (1 - waga) + v * waga
        return r / float(np.linalg.norm(r))
