"""Krzeslaw - ciagla rozmowa (D-VOI-CIAGLA, 2026-12-20, Narcyzowa 87).

Serwer dla firmware cienkiego klienta (va_client, protokol voicepe-realtime):
  urzadzenie -> serwer: tekst start/wake/flush/interrupt/utt_ack, binarnie mikrofon PCM16 16 kHz mono
  serwer -> urzadzenie: hello, {"type":"phase","value":...}, binarnie PCM16 24 kHz mono, interrupt_ack

Tor: ElevenLabs Scribe realtime (STT strumieniowe, VAD po stronie ElevenLabs)
     -> agent rozmowy Home Assistanta (ten sam Krzeslaw: prompt, narzedzia, skrypty, conversation_id)
     -> ElevenLabs TTS strumieniowo (glos Krzeslawa) -> urzadzenie.
Wejscie w slowo: mikrofon zostaje otwarty w czasie odpowiedzi (firmware barge_in: true, AEC XVF3800);
gdy STT zobaczy mowe w trakcie odpowiedzi, odpowiedz jest przerywana, urzadzenie dostaje
phase=listening (firmware czysci wtedy kolejke audio) i nowa wypowiedz idzie do agenta.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import uuid

import aiohttp
from aiohttp import web

from godziny import zamien
from lekki import UWAGA_ZALEGLE, Lekki
from odcisk import Odcisk

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("krzeslaw")


def _opcje() -> dict:
    try:
        with open("/data/options.json", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return json.loads(os.environ.get("KRZ_OPCJE", "{}"))


O = _opcje()
EL_KEY = (O.get("elevenlabs_api_key", "") or "").strip()
VOICE = O.get("voice_id", "hIssydxXZ1WuDorjx6Ic")
TTS_MODEL = O.get("tts_model", "eleven_v4_turbo")
STT_MODEL = O.get("stt_model", "scribe_v2_realtime")
# 0.1.43 (pomiar 21.12 na nagraniach z kuchni): scribe_v3_live daje tekst co ~0,3 s (v2 co ~1 s), przy kazdym
# kawalku prawdopodobienstwo konca tury (koniec 0,6-0,8; pauza w srodku mysli 0,0-0,27) i lepszy tekst, gdy mowia
# dwie osoby naraz. Przelaczenie bez wdrozenia: krzeslaw_config.json -> rozmowa_stt_model.
STT_MODEL_V3 = O.get("stt_model_v3", "scribe_v3_live")
STT_WCZESNY_P = float(O.get("stt_wczesny_p", 0.3))  # od tego prawdopodobienstwa zaczynamy liczyc odpowiedz
P_KONIEC = float(O.get("p_koniec", 0.5))  # brama: powyzej - skonczyl (krotka cisza)
P_URWANE = float(O.get("p_urwane", 0.15))  # brama: ponizej - urwal (dluga cisza)
ZAMKNIJ = {"koniec", "koniec rozmowy", "to wszystko", "dziękuję to wszystko", "dzięki to wszystko",
           "to wszystko dziękuję", "to wszystko dzięki", "wystarczy dziękuję", "koniec dziękuję", "dziękuję koniec"}
CISZE_MAX = int(O.get("cisze_max", 2))  # po tylu "nie do mnie" z rzedu rozmowa sie zamyka


def stt_model() -> str:
    try:
        with open(KRZ_CFG) as f:
            m = json.load(f).get("rozmowa_stt_model")
        if isinstance(m, str) and m.startswith("scribe_"):
            return m
    except Exception:  # noqa: BLE001
        pass
    return STT_MODEL_V3
STT_SILENCE = float(O.get("stt_silence_s", 0.6))
PARTIAL_DOMKNIJ_S = float(O.get("partial_domknij_s", 1.4))
AUDIO_LEAD_S = float(O.get("audio_lead_s", 0.3))
# 2026-12-20: firmware va_client (ReSpeaker) daje realnie 8 kHz (co druga probka) przy etykiecie 16 kHz -
# zmierzone: F0 ~258 Hz, Scribe na 16k: "[przyspieszone rozmowy]", na 8k: poprawny tekst.
MIC_RATE = int(O.get("mic_sample_rate", 16000))  # 0.1.21: firmware krz-ciagla-0.2 daje pelne 16 kHz
AGENT = O.get("agent_id", "conversation.claude_conversation")
PORT = int(O.get("websocket_port", 8090))
TOKEN = O.get("device_token", "")
FOLLOW_MS = int(O.get("follow_up_ms", 8000))
# 0.1.46 (Radek 21.12): w trybie zakupow mikrofon czeka dlugo - Krzeslaw pyta, domownik zaglada do lodowki
ZAKUPY_FOLLOW_MS = int(O.get("zakupy_follow_ms", 45000))
GAIN_DB = float(O.get("gain_db", 0.0))
BARGE_MIN_CHARS = int(O.get("barge_in_min_chars", 6))
# 0.1.16: tury bez slowa wybudzenia (okno kontynuacji) - agent ocenia, czy to do niego
# 0.1.18: domyslnie odpowiada; [cisza] tylko przy wyraznej rozmowie z kims innym (0.1.16 byl za ostry)
PREFIKS_DALEJ = (
    "(Ciagla rozmowa w kuchni, zdanie bez slowa wybudzenia. Domyslnie jest do Ciebie - odpowiedz normalnie. "
    "Do Ciebie jest zawsze: polecenie lub pytanie w drugiej osobie (powiedz, poczekaj, sluchaj, zrob, mow), "
    "dalszy ciag tematu Twojej poprzedniej odpowiedzi, zwrot po imieniu lub cos podobnego do imienia Krzeslaw "
    "(rozpoznawanie mowy myli je np. z Krzysztof). Odpowiedz wylacznie: [cisza] TYLKO gdy wyraznie widac, ze "
    "ktos mowi do kogos innego - domownicy miedzy soba, rozmowa telefoniczna, telewizor, inny asystent glosowy - "
    "albo to samo potakniecie typu dobrze, ok, mhm. W razie watpliwosci odpowiadaj. W tym kanale nie pytasz \"Czy to do mnie?\" i nie odpowiadasz \"Mhm.\" - zamiast tego [cisza].) "
)
# 0.1.22: transkrypcja na zywo bywa krzywa - agent ma odczytac sens po podobnym brzmieniu (bez dodatkowego modelu)
PREFIKS_STT = (
    "(Tekst z automatycznego rozpoznawania mowy - bywa przekrecony. Gdy cos brzmi bez sensu, odczytaj to, co "
    "rozmowca najpewniej powiedzial, po podobnym brzmieniu i kontekscie; slowa domowe: Krzeslaw (bywa Krzysztof), "
    "Krystyna, Erwan, Jadzia, Radek, Irmina, Leo/Leonard, Teo/Teodor, choinka, brama, podlewanie, nawilzacz, "
    "wentylacja, pompa ciepla, fotowoltaika, Sobieszewo. Gdy sensu nie da sie odczytac, popros krotko o powtorzenie. Nigdy nie mow na glos, co i jak poprawiles w rozpoznanym tekscie - po prostu dzialaj. Glos ma zyc: dynamike i emocje dobieraj do tresci tagami audio z persony, smielej niz w komunikatach - takze w krotkich odpowiedziach.) "
)
# 0.1.13: koniec tury jak w trybie rozmowy Claude - po zakonczonym zdaniu krotko, po urwanym dluzej
KONIEC_PELNY_S = float(O.get("koniec_pelny_s", 0.05))  # 0.1.42: start liczenia odpowiedzi (mowa czeka na brame)
KONIEC_NIEPELNY_S = float(O.get("koniec_niepelny_s", 1.0))
# 0.1.42: brama mowy - odpowiedz liczy sie od razu, ale glos (i akcje) rusza dopiero po ciszy uzytkownika;
# dlugosc ciszy z oceny sensu (model: T skonczyl / N urwal). Dopowiedzenie przed glosem = odpowiedz do kosza.
BRAMA_PEWNY_S = float(O.get("brama_pewny_s", 0.3))
BRAMA_DOMYSLNA_S = float(O.get("brama_domyslna_s", 0.8))
BRAMA_URWANY_S = float(O.get("brama_urwany_s", 1.6))
BRAMA_MAX_S = float(O.get("brama_max_s", 4.0))  # najdluzej czekamy na cisze (np. dzieci gadaja w tle)
NIEDOKONCZONE = set(
    "i a oraz ale że ze bo czy yy yyy eee ee em mmm no to w we na do z od dla po przy o u za "
    "który która które którego jak gdzie kiedy czyli albo lub potem jeszcze też mi mnie "
    "sprawdź powiedz zrób włącz wyłącz ustaw jest są może żeby aby niż jaki jaka jakie".split()
)
WYPELNIACZE = set("yy yyy eee ee em mmm hmm mhm yhm uhm no aha".split())
# 0.1.17: przyciszanie jak w trybie rozmowy Claude - glos uzytkownika w trakcie mowy Krzeslawa
# sciasza go o DUCK_DB; wraca do pelnej glosnosci po DUCK_HOLD_S ciszy, pelne wejscie w slowo = stop
# 0.1.45 (Radek 21.12): przyciszanie domyslnie wylaczone (duck_db 0) - przy glosniejszym glosniku (kuchnia + halas)
# echo Krzeslawa mialo odcisk 0.41-0.43 (< prog 0.45) i Krzeslaw przyciszal sam siebie. Wejscie w slowo dziala dalej (stop po tresci STT).
DUCK_DB = float(O.get("duck_db", 0.0))
DUCK_HOLD_S = float(O.get("duck_hold_s", 1.5))
DUCK_POWROT_S = float(O.get("duck_powrot_s", 0.5))  # 0.1.20: plynny powrot do pelnej glosnosci
# 0.1.19: bramka glosnosci - echo Krzeslawa w mikrofonie ma ok. -28..-40 dBFS, glos przy urzadzeniu -18..-26
# (pomiar 20.12, bloki 0,25 s). Realtime STT przekreca echo tak, ze filtr slow go nie lapie.
# 0.1.30: pomiar 20.12 na torze 16 kHz: echo Krzeslawa -26..-41 dBFS (zwykle -30..-38), glos przy urzadzeniu -11..-17
BARGE_DB = float(O.get("barge_db", -22.0))
# 0.1.32: osobny, nizszy prog "czlowiek, nie echo" dla przyjecia wypowiedzi - przy -22 dB odrzucalo Radka mowiacego
# z dalszej czesci kuchni (log 18:39-18:40). Echo odsiewa dodatkowo porownanie tekstu (to_echo).
GATE_DB = float(O.get("gate_db", -30.0))
# 0.1.34: odcisk glosu - wzorzec z pierwszej wypowiedzi po wybudzeniu; obcy glos (dziecko, tlo) jest pomijany,
# glos wywolujacego scisza/przerywa Krzeslawa nawet z dalszej czesci kuchni. Progi: cosinus CAM++.
PARTIALE_LOG = bool(O.get("partiale_log", True))  # 0.1.39: kazdy partial STT w logu
ODCISK_ODRZUC = float(O.get("odcisk_odrzuc", 0.25))  # 0.1.38: dziecko po mowie dalo 0,20, Radek 0,41-0,65  # ponizej - inny mowca (przy >= 1,2 s mowy i >= 3 slowach)
ODCISK_TEN_SAM = float(O.get("odcisk_ten_sam", 0.33))
ODCISK_KRZ = float(O.get("odcisk_krz", 0.45))
# 0.1.35: wzorzec Krzeslawa uczony z echa w mikrofonie ReSpeakera (czysty glos zachet nie pasowal: 0,24-0,28);
# pomiar 19:09: echo Krzeslawa 0,35-0,53, Radek 0,20 (do wzorca echa), Radek-Radek 0,41
# 0.1.45: /homeassistant jest zamontowany ro (zapis padal OSError 30) - wzorzec uczony z echa zapisujemy w /share;
# odczyt: najpierw /share, potem stary plik z /homeassistant (ziarno z 20.12).
PLIK_KRZ = "/share/krzeslaw_rozmowa/odcisk_krz.json"
PLIK_KRZ_ZIARNO = "/homeassistant/scripts_python/krzeslaw_odcisk_krz.json"
ODCISK_KRZ_PEWNY = float(O.get("odcisk_krz_pewny", 0.45))  # po mowie: pomijamy segment tylko przy pewnym echu
ODCISK_WZORZEC_MAX_KRZ = 0.45
# 0.1.36 (pomiar 21.12 15:40): echo po AEC zalezy od glosnosci (wzorzec z 0,2 dawal echu przy 0,75 tylko 0,08-0,46,
# a Radkowi 0,20-0,34) - progi Krzeslawa podniesione do 0,45; wzorzec wywolujacego tylko z glosu przy urzadzeniu
ODCISK_WZORZEC_MIN_DB = float(O.get("odcisk_wzorzec_min_db", -30.0))  # cichy daleki dzwiek (-41 dB) to nie wywolujacy
ODCISK_OBCY_MOWA = float(O.get("odcisk_obcy_mowa", 0.2))
# 0.1.38: werdykt dla calej wypowiedzi z pomiarow partiali (okna 1,2 s): dlugie okno miesza echo, a echo
# Krzeslawa daje do wzorca Radka ok. 0,3 - pytanie dziecka przechodzilo (21.12 15:56: 3 przerwania)
ODCISK_OBCY_SEG = float(O.get("odcisk_obcy_seg", 0.25))  # max z partiali wypowiedzi ponizej - to nie wywolujacy  # w trakcie mowy: ponizej - nie wywolujacy (dzieci 0,0-0,17)  # wzorca wywolujacego nie bierzemy z fragmentu podobnego do Krzeslawa  # podobienstwo do glosu Krzeslawa (zachety) - echo  # powyzej - na pewno wywolujacy (sciszanie / przerwanie)
STOPY = set("stop czekaj poczekaj zaczekaj cisza przestań dość wystarczy krzesław".split())
# 0.1.50 (21.12, rozmowa 21:08): glos wywolujacego nie ginie jako echo
ODCISK_SWOJ = float(O.get("odcisk_swoj", 0.35))  # po mowie: od tylu to wywolujacy (Radek 0,39-0,91; echo i inni <= 0,2)
POTAK = set("tak okej ok dobrze dobra jasne no mhm aha super pewnie".split())  # samo potakniecie
ODP_KROTKIE = set("tak nie okej ok dobrze dobra jasne pewnie oba obie obydwa obydwie żadne żaden koniec".split())
ODP_OGON_S = 1.2  # krotka odpowiedz liczy sie od ostatnich 1,2 s pytania Krzeslawa
# 0.1.52 (22.12): przerwana odpowiedz - Krzeslaw wie, co wybrzmialo, a co nie (wczesniej historia miala calosc)
PRZERWANIE_TTL_S = float(O.get("przerwanie_ttl_s", 120))  # jak dlugo niewypowiedziana reszta jest przypominana
PRZERWANIE_TUR = 2  # w ilu kolejnych turach
ZNAKI_NA_S = 15.0  # tempo mowy, gdy nie ma jeszcze zdania skonczonego w tej odpowiedzi
OGON_S = 0.7  # tyle przed koncem zdania przerwanie liczy sie jako "powiedzial do konca"


def wyglada_na_koniec(tekst: str) -> bool:
    t = tekst.rstrip()
    if t.endswith((",", "-", "…", "...")):
        return False
    if t.endswith(("?", "!")):  # 0.1.33: pytanie/wykrzyknik konczy wypowiedz ("czy slyszysz mnie?" czekalo 1,6 s)
        return True
    slowa = _norm(t).split()
    return not slowa or slowa[-1] not in NIEDOKONCZONE


def same_wypelniacze(tekst: str) -> bool:
    slowa = _norm(tekst).split()
    return all(w in WYPELNIACZE for w in slowa)
CONV_TTL_S = int(O.get("conversation_ttl_s", 300))
HA_WS = os.environ.get("HA_WS", "ws://supervisor/core/websocket")
def _token_supervisora() -> str:
    t = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HASSIO_TOKEN")
    if t:
        return t
    for f in ("/run/s6/container_environment/SUPERVISOR_TOKEN", "/run/s6/container_environment/HASSIO_TOKEN",
              "/var/run/s6/container_environment/SUPERVISOR_TOKEN"):
        try:
            with open(f) as h:
                t = h.read().strip()
            if t:
                return t
        except OSError:
            pass
    return O.get("ha_token", "")


HA_TOKEN = _token_supervisora()

FRAME = 4800  # max bajtow PCM na ramke (protokol)
KLIPY_GLOB = O.get("wake_clips_glob", "/homeassistant/esphome/sounds/krz_wake_*.flac")
KLIPY: list[bytes] = []  # PCM16 24 kHz mono, zachety Krzeslawa po wybudzeniu
STT_BLOKADA_S = 30.0
_ZNACZNIKI = re.compile(r"\[[a-zA-Z _-]{2,30}\]")


def oczysc(tekst: str) -> str:
    """Tekst odpowiedzi agenta -> tekst do syntezy (znaczniki konca, godziny slownie)."""
    t = (tekst or "").strip()
    while t.endswith(";"):
        t = t[:-1].rstrip()
    if TTS_MODEL.startswith("eleven_multilingual") or TTS_MODEL.startswith("eleven_flash"):
        t = _ZNACZNIKI.sub("", t)  # znaczniki emocji tylko dla modeli, ktore je rozumieja
    return zamien(t).strip()


KRZ_CFG = O.get("krzeslaw_config", "/homeassistant/scripts_python/krzeslaw_config.json")
KLIP_BAZA_DB = float(O.get("klipy_baza_db", 9.5))  # klipy zachety nagrane juz z tym wzmocnieniem
_LIM = 0.891  # -1 dBFS, jak alimiter w krzeslaw_tts/glosnosc.py


def sciszaj(pcm: bytes, g0: float, g1: float, rampa: int = 480) -> bytes:
    """Mnozy probki przez wzmocnienie, z rampa 20 ms od g0 do g1 (bez trzaskow)."""
    import array

    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    r = min(len(a), rampa) or 1
    for i, v in enumerate(a):
        g = g0 + (g1 - g0) * i / r if i < r else g1
        a[i] = int(v * g)
    return a.tobytes()


GLOS_DOMYSLNY = {"stability": 0.5, "similarity_boost": 0.75, "style": 0.9, "use_speaker_boost": True, "speed": 1.0}


def ustawienia_glosu() -> dict:
    try:
        with open(KRZ_CFG) as f:
            return {**GLOS_DOMYSLNY, **(json.load(f).get("rozmowa_voice_settings") or {})}
    except Exception:  # noqa: BLE001
        return dict(GLOS_DOMYSLNY)


TRYB_AGENTA = O.get("tryb_agenta", "stary")
LEKKI_MODEL = O.get("lekki_model", "")


def tryb_agenta() -> str:
    """0.1.24: stary = pelny Krzeslaw (agent rozmowy HA), nowy = lekki router + specjalisci.
    Przelaczenie bez wdrozenia: krzeslaw_config.json -> rozmowa_tryb."""
    try:
        with open(KRZ_CFG) as f:
            t = json.load(f).get("rozmowa_tryb")
        if t in ("stary", "nowy"):
            return t
    except Exception:  # noqa: BLE001
        pass
    return TRYB_AGENTA


def zapowiedzi_wl() -> bool:
    """0.1.24: zapowiedzi specjalistow (debug), wylaczenie: krzeslaw_config.json -> rozmowa_zapowiedzi: false."""
    try:
        with open(KRZ_CFG) as f:
            return bool(json.load(f).get("rozmowa_zapowiedzi", True))
    except Exception:  # noqa: BLE001
        return True


def wzmocnienie_db() -> float:
    """To samo wzmocnienie co natywny Krzeslaw (rozmowa_wzmocnienie_db), odczyt przy kazdej odpowiedzi."""
    try:
        with open(KRZ_CFG) as f:
            return float(json.load(f).get("rozmowa_wzmocnienie_db", GAIN_DB) or 0)
    except Exception:  # noqa: BLE001
        return GAIN_DB


def wzmocnij(pcm: bytes, db: float) -> bytes:
    """Wzmocnienie + miekki limiter -1 dBFS (bez twardego obcinania)."""
    if abs(db) < 0.05 or len(pcm) < 2:
        return pcm
    import array
    import math

    k = 10 ** (db / 20) / 32768.0
    t = _LIM
    r = 1.0 - t
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    for i, v in enumerate(a):
        x = v * k
        ax = x if x >= 0 else -x
        if ax > t:
            ax = t + r * math.tanh((ax - t) / r)
            x = ax if x >= 0 else -ax
        a[i] = int(x * 32767)
    return a.tobytes()


class HA:
    """Trwale polaczenie websocket z Home Assistantem (conversation/process)."""

    def __init__(self, sesja: aiohttp.ClientSession):
        self.s = sesja
        self.ws = None
        self.n = 0
        self.oczekujace: dict[int, asyncio.Future] = {}
        self.lock = asyncio.Lock()

    async def _polacz(self):
        self.ws = await self.s.ws_connect(HA_WS, heartbeat=30)
        msg = await self.ws.receive_json()
        if msg.get("type") == "auth_required":
            await self.ws.send_json({"type": "auth", "access_token": HA_TOKEN})
            msg = await self.ws.receive_json()
        if msg.get("type") != "auth_ok":
            raise RuntimeError(f"HA auth (token {len(HA_TOKEN)} zn.): {msg}")
        asyncio.create_task(self._czytaj(self.ws))
        log.info("HA: polaczono")

    async def _czytaj(self, ws):
        async for m in ws:
            if m.type != aiohttp.WSMsgType.TEXT:
                continue
            d = json.loads(m.data)
            f = self.oczekujace.pop(d.get("id"), None)
            if f and not f.done():
                f.set_result(d)
        for f in self.oczekujace.values():
            if not f.done():
                f.set_exception(ConnectionError("HA ws zamkniete"))
        self.oczekujace.clear()

    async def komenda(self, dane: dict, timeout: float = 60) -> dict:
        async with self.lock:
            if self.ws is None or self.ws.closed:
                await self._polacz()
            self.n += 1
            dane = {"id": self.n, **dane}
            f = asyncio.get_running_loop().create_future()
            self.oczekujace[self.n] = f
            await self.ws.send_json(dane)
        d = await asyncio.wait_for(f, timeout)
        if d.get("type") == "result" and not d.get("success", False):
            raise RuntimeError(f"HA: {d.get('error')}")
        return d.get("result") or {}

    async def rozmowa(self, tekst: str, conv_id: str | None, device_id: str | None) -> dict:
        dane = {"type": "conversation/process", "text": tekst, "agent_id": AGENT, "language": "pl"}
        if conv_id:
            dane["conversation_id"] = conv_id
        if device_id:
            dane["device_id"] = device_id
        return await self.komenda(dane)


def _ton_zamkniecia() -> bytes:
    """0.1.32: krotki, cichy dzwiek zamkniecia mikrofonu (dwa opadajace tony), PCM16 24 kHz mono."""
    import array
    import math

    a = array.array("h")
    for f, ms in ((880, 120), (660, 170)):
        n = 24000 * ms // 1000
        for i in range(n):
            obw = min(1.0, i / 240, (n - i) / 480)
            a.append(int(0.6 * 32767 * obw * math.sin(2 * math.pi * f * i / 24000)))  # 0.1.33: glosniej (bylo 0.22)
    return a.tobytes()


TON_ZAMKNIECIA = _ton_zamkniecia()


def dzwiek_zamkniecia_wl() -> bool:
    try:
        with open(KRZ_CFG) as f:
            return bool(json.load(f).get("rozmowa_dzwiek_zamkniecia", True))
    except Exception:  # noqa: BLE001
        return True


class Mowca:
    """0.1.31: mowa strumieniowa - pelne zdania z modelu ida do syntezy, zanim model skonczy (jedna kolejka,
    zapowiedzi specjalistow tez tu, wiec dzwiek nigdy sie nie przeplata)."""

    ZDANIE = re.compile(r"[.!?\u2026](?=\s)")

    def __init__(self, u):
        self.u, self.bufor, self.cos, self.t1 = u, "", False, time.monotonic()
        self.q: asyncio.Queue = asyncio.Queue()
        # 0.1.52: plan = wszystkie zdania tej odpowiedzi (po oczyszczeniu), poszlo = ile trafilo juz do syntezy,
        # zamkniety = model skonczyl pisac; z tego przy przerwaniu wiadomo, co nie wybrzmialo
        self.plan: list[str] = []
        self.poszlo = 0
        self.zamkniety = False
        self.task = asyncio.create_task(self._praca())

    def _wstaw(self, z: str):
        if oczysc(z).strip():
            self.plan.append(oczysc(z).strip())
        self.q.put_nowait(z)

    def dodaj(self, delta: str):
        self.bufor += delta
        while True:
            k = next((m.end() for m in self.ZDANIE.finditer(self.bufor) if m.end() >= 12), None)
            if k is None:
                return
            self._wstaw(self.bufor[:k])
            self.bufor = self.bufor[k:].lstrip()

    async def zdanie(self, z: str):
        self._wstaw(z)

    async def koniec(self):
        if self.bufor.strip():
            self._wstaw(self.bufor)
        self.bufor = ""
        self.zamkniety = True
        self.q.put_nowait(None)
        await self.task

    def anuluj(self):
        if not self.task.done():
            self.task.cancel()

    async def _praca(self):
        while True:
            z = await self.q.get()
            if z is None:
                return
            t = oczysc(z).strip()
            if not t:
                continue
            if not self.cos:
                await self.u.brama()  # 0.1.42: pierwsze zdanie dopiero po ciszy uzytkownika
                self.cos = True
                self.u.krz_tekst = ""
            self.u.krz_tekst = f"{self.u.krz_tekst} {t}".strip()[-600:]
            self.poszlo += 1  # 0.1.52: od tej chwili zdanie jest w dzienniku mowy (synteza wpisuje je od razu)
            try:
                await self.u.synteza(t, self.t1)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: synteza zdania: %r", self.u.nazwa, e)


class Urzadzenie:
    def __init__(self, ws: web.WebSocketResponse, app: web.Application, nazwa: str):
        self.ws = ws
        self.app = app
        self.nazwa = nazwa
        self.stt = None
        self.stt_task = None
        self.odp_task: asyncio.Task | None = None
        self.faza = "idle"
        self.conv_id = None
        self.conv_ts = 0.0
        self.lekki_hist: list = []  # 0.1.24: historia rozmowy lekkiego Krzeslawa
        self.mowi = False  # odpowiedz gra (dla wejscia w slowo)
        self.slucha_od = 0.0
        self.wyslij_lock = asyncio.Lock()
        self.bufor: list[bytes] = []  # mikrofon w czasie otwierania STT (zeby nie zgubic pierwszych slow)
        self.otwiera = False
        self.stt_blokada_do = 0.0
        self.ignoruj_mic_do = 0.0
        self.ostatni_klip = -1
        self.gra_do = 0.0  # kiedy urzadzenie skonczy grac to, co juz dostalo
        # diagnostyka sesji STT
        self.d_ramki = 0
        self.d_suma2 = 0.0
        self.d_probki = 0
        self.d_partiale = 0
        self.d_ostatni = ""
        self.nagranie = bytearray()  # mikrofon sesji STT do diagnostyki (/share/krzeslaw_rozmowa)
        # domkniecie wypowiedzi po stabilnym partialu (VAD nie zamyka przy halasie tla)
        self.partial_txt = ""
        self.partial_task = None
        # 0.1.12: biezaca tura - zeby nie przerywac samego siebie powtorzonym partialem/commitem
        # i zeby dopowiedzenie (zanim Krzeslaw zaczal mowic) laczylo sie z poprzednim zdaniem
        self.segment = ""  # ostatni zamkniety segment STT (do wykrywania powtorek/rozszerzen)
        self.segment_ts = 0.0
        self.zebrane = ""  # zamkniete segmenty czekajace na koniec tury
        self.zebrane_od: float | None = None  # 0.1.36: poczatek zebranych segmentow (odcisk przy pytaniu w trakcie mowy)
        self.odpal_task = None  # odliczanie konca tury
        self.kolejka = ""  # dopowiedzenia zebrane, gdy agent juz mysli
        self.kolejka_ts = 0.0  # 0.1.50: kiedy doszlo ostatnie dopowiedzenie
        self.seg_sim = None  # 0.1.50: podobienstwo ostatniego segmentu do wzorca wywolujacego (None = brak pomiaru)
        self.wtracenie_ts = 0.0  # 0.1.50: ostatnie wejscie w slowo (to, co po nim, mowi czlowiek)
        # 0.1.52: przerwana odpowiedz
        self.mowa_log: list[list] = []  # zdania biezacej odpowiedzi: [tekst, gra_od | None, gra_do | None]
        self.mowca = None  # Mowca biezacej odpowiedzi (plan zdan)
        self.hist_znak = None  # ostatni wpis historii sprzed biezacej tury
        self.tura_uz = ""  # slowa uzytkownika biezacej tury
        self.przerwane = None  # {"pow", "reszta", "niepelna", "ts", "razy", "uz"} - do adnotacji kolejnych tur
        self.nota_w_turze = False
        self.odp_dzwiek_ts = None  # 0.1.50: pierwszy dzwiek biezacej odpowiedzi
        self.odp_gotowa = False  # 0.1.50: agent skonczyl - cala odpowiedz jest juz w kolejce do glosnika
        self.ost_uz = ""  # 0.1.50: wypowiedz, na ktora teraz odpowiadamy
        self.mowa_ts = 0.0  # ostatni nowy partial (uzytkownik mowi)
        self.w_toku = ""  # 0.1.42: tekst, na ktory szykuje sie odpowiedz (jeszcze nie slychac)
        self.koniec_ocena: str | None = None  # 0.1.42: T/N z oceny sensu dla w_toku
        # 0.1.15: filtr echa - mikrofon lapie wlasny glos Krzeslawa
        self.krz_tekst = ""
        self.echo_do = 0.0
        self.koniec_ts = 0.0
        self.po_wybudzeniu = False  # pierwsza tura po slowie wybudzenia nie jest filtrowana
        self.blok_s2 = 0.0  # 0.1.19: energia mikrofonu w blokach 0,25 s
        self.blok_n = 0
        self.glosne: list[float] = []  # czasy blokow glosniejszych niz BARGE_DB
        self.slabe: list[float] = []  # 0.1.32: czasy blokow glosniejszych niz GATE_DB
        self.mic_ring = bytearray()  # 0.1.34: ostatnie 20 s mikrofonu (do odcisku glosu)
        self.mic_ring_t = 0.0  # czas konca bufora
        self.seg_od: float | None = None  # poczatek biezacego segmentu mowy
        self.odcisk_ref = None  # wzorzec glosu wywolujacego (sesja)
        self.sim_ost = (0.0, None)
        self.d_log_ost = ""
        self.p_tury: float | None = None  # 0.1.43: prawdopodobienstwo konca tury z STT (v3)
        self.p_tury_ts = 0.0
        self.stt_v3_blad = False  # v3 odrzucony - do konca sesji dodatku v2
        self.stt_jest_v3 = False
        self.cisze = 0  # ile razy z rzedu model uznal, ze to nie do niego
        self.zakupy: dict = {}  # 0.1.46: stan trybu zakupow lekkiego Krzeslawa (aktywny, ts, kontekst, dodane)
        self.seg_sims: list[tuple[float, float]] = []  # 0.1.38: (czas, podobienstwo) partiali w trakcie mowy
        self.sk_ost = None  # 0.1.35: podobienstwo ostatniego okna do glosu Krzeslawa
        self.duck_task = None
        self.duck_log = 0.0  # (czas, podobienstwo) ostatniego pomiaru w trakcie mowy Krzeslawa
        self.cichy_log = 0.0
        self.przycisz_do = 0.0  # 0.1.17: do kiedy Krzeslaw gra przyciszony
        self.g_akt = 1.0
        self.po_klipie = False  # wycinanie tekstu zachety tylko w pierwszej wypowiedzi po wybudzeniu

    def ten_sam(self, tekst: str) -> bool:
        """STT powtorzyl (calosc lub poczatek) segmentu, ktory juz zamknelismy."""
        if time.monotonic() - self.segment_ts > 6:
            return False
        n, b = _norm(tekst), _norm(self.segment)
        if not b:
            return False
        if n == b or b.startswith(n):
            return True
        # 0.1.43: v3 poprawia tekst na biezaco ("jest-- mojej" -> "jest o mojej") - to ta sama wypowiedz, nie nowa mowa
        nw, bw = n.split(), b.split()
        if len(nw) <= len(bw) and _podobne(nw, bw[: len(nw)]) >= 0.8:
            return True
        ok, nowe = _dopasuj(tekst, self.segment)
        return ok and not nowe

    def reszta(self, tekst: str) -> str:
        """Jesli STT rozszerzyl juz zamkniety segment, zwraca tylko nowa czesc."""
        b = _norm(self.segment)
        if b and time.monotonic() - self.segment_ts < 10:
            if _norm(tekst).startswith(b + " "):
                return " ".join(tekst.split()[len(self.segment.split()):]).lstrip(" ,.!?-")
            ok, nowe = _dopasuj(tekst, self.segment)  # 0.1.43: poczatek lekko poprawiony przez STT
            if ok:
                return nowe
        return tekst

    def uzytkownik_mowi(self) -> bool:
        aktywne = lambda t: t is not None and not t.done()  # noqa: E731
        cisza = time.monotonic() - self.mowa_ts > 0.8
        return aktywne(self.partial_task) or aktywne(self.odpal_task) or bool(self.zebrane) or not cisza

    def anuluj_odpal(self):
        if self.odpal_task and not self.odpal_task.done():
            self.odpal_task.cancel()
        self.odpal_task = None

    def okno_mic(self, od: float, do: float) -> bytes:
        """Mikrofon z przedzialu czasu (monotonic) z bufora ostatnich 20 s."""
        bps = MIC_RATE * 2
        n = len(self.mic_ring)
        a = n - int(max(0.0, self.mic_ring_t - od) * bps)
        b = n - int(max(0.0, self.mic_ring_t - do) * bps)
        a, b = max(0, a) // 2 * 2, max(0, min(n, b)) // 2 * 2
        return bytes(self.mic_ring[a:b])

    def odcisk_ocen(self, pcm: bytes):
        """(podobienstwo do wzorca albo None, wektor) - liczy ok. 20 ms. Glos Krzeslawa (echo) daje -1."""
        od = self.app.get("odcisk")
        if od is None or not od.dziala:
            return None, None
        v = od.wektor(pcm, MIC_RATE)
        if v is None:
            return None, None
        krz = self.app.get("odcisk_krz")
        sim = od.podobne(self.odcisk_ref, v) if self.odcisk_ref is not None else None
        self.sk_ost = None
        if krz is not None:
            sk = od.podobne(krz, v)
            self.sk_ost = sk
            if sk >= ODCISK_KRZ and (sim is None or sk > sim + 0.1):
                return -1.0, None  # 0.1.34: to Krzeslaw (echo) - nigdy nie wzorzec, nigdy nie przerywa
        return sim, v

    def _energia(self, pcm: bytes):
        import array
        import math

        a = array.array("h")
        a.frombytes(pcm[: len(pcm) // 2 * 2])
        self.blok_s2 += sum(v * v for v in a)
        self.blok_n += len(a)
        if self.blok_n >= MIC_RATE // 4:
            rms = (self.blok_s2 / self.blok_n) ** 0.5
            self.blok_s2, self.blok_n = 0.0, 0
            db = 20 * math.log10(rms / 32768) if rms > 0 else -120.0
            if db > GATE_DB:
                t0 = time.monotonic()
                self.slabe = [x for x in self.slabe if t0 - x < 15] + [t0]
            if db > BARGE_DB:
                t = time.monotonic()
                self.glosne = [x for x in self.glosne if t - x < 15] + [t]
                # 0.1.20: sciszanie od samego glosu (jak tryb rozmowy Claude), bez czekania na tekst STT:
                # dwa glosne bloki pod rzad albo jeden wyraznie glosny
                if self.mowi and (db > BARGE_DB + 3 or self.glos_blisko(t - 0.6, 2)):
                    if self.app.get("odcisk_krz") is not None and getattr(self.app.get("odcisk"), "dziala", False):
                        # 0.1.35: echo Krzeslawa dochodzi do -9 dB (19:09) - najpierw odcisk, potem sciszanie
                        if self.duck_task is None or self.duck_task.done():
                            self.duck_task = asyncio.create_task(self._duck_spr(db))
                    else:
                        if t >= self.przycisz_do:
                            log.info("%s: glos przy urzadzeniu (%.0f dB) - przyciszam", self.nazwa, db)
                        self.przycisz_do = t + DUCK_HOLD_S

    async def _duck_spr(self, db: float):
        """0.1.35: glosny dzwiek w trakcie mowy - przyciszyc tylko, gdy to nie echo samego Krzeslawa."""
        t = time.monotonic()
        try:
            sim, _ = await asyncio.to_thread(self.odcisk_ocen, self.okno_mic(t - 1.0, t))
        except Exception:  # noqa: BLE001
            sim = None
        teraz = time.monotonic()
        if sim == -1.0:
            if teraz - self.duck_log > 3:
                self.duck_log = teraz
                log.info("%s: glosno (%.0f dB), ale to echo Krzeslawa (odcisk %.2f) - nie przyciszam",
                         self.nazwa, db, self.sk_ost or 0.0)
            return
        if self.odcisk_ref is not None and sim is not None and sim < ODCISK_OBCY_MOWA:
            if teraz - self.duck_log > 3:
                self.duck_log = teraz
                log.info("%s: glosno (%.0f dB), ale inny glos niz wywolujacy (odcisk %.2f) - nie przyciszam",
                         self.nazwa, db, sim)
            return  # 0.1.37: dziecko przy urzadzeniu nie scisza Krzeslawa (tylko wywolujacy albo "stop")
        if teraz >= self.przycisz_do:
            log.info("%s: glos przy urzadzeniu (%.0f dB, Krzeslaw %s) - przyciszam", self.nazwa, db,
                     "-" if self.sk_ost is None else f"{self.sk_ost:.2f}")
        self.przycisz_do = teraz + DUCK_HOLD_S

    def _ucz_krz(self, seg_od: float | None, teraz: float):
        """0.1.35: segment uznany za echo po tekscie - dolicz jego dzwiek do wzorca glosu Krzeslawa (z mikrofonu)."""
        od, krz = self.app.get("odcisk"), self.app.get("odcisk_krz")
        if od is None or not od.dziala or krz is None:
            return
        pcm = self.okno_mic(max(seg_od if seg_od is not None else teraz - 3.0, teraz - 4.0), teraz)
        if len(pcm) < MIC_RATE * 2 * 0.8:
            return

        def licz():
            v = od.wektor(pcm, MIC_RATE)
            if v is None:
                return
            sk = od.podobne(krz, v)
            if sk < 0.15:
                return  # pewnie ktos mowil razem z echem - nie psujemy wzorca
            if self.odcisk_ref is not None and od.podobne(self.odcisk_ref, v) >= 0.30:
                log.info("%s: to glos wywolujacego, nie echo - wzorca Krzeslawa nie ruszam", self.nazwa)
                return  # 0.1.50: 21:13 "Nie, nie, nie. Koniec zakupow." Radka doliczylo sie do wzorca Krzeslawa
            self.app["odcisk_krz"] = od.dolicz(self.app["odcisk_krz"], v, 0.1)
            self.app["odcisk_krz_n"] = self.app.get("odcisk_krz_n", 0) + 1
            log.info("%s: wzorzec Krzeslawa doliczony z echa (%.2f, %d)", self.nazwa, sk, self.app["odcisk_krz_n"])
            if self.app["odcisk_krz_n"] % 3 == 0:
                zapisz_odcisk_krz(self.app["odcisk_krz"])

        asyncio.create_task(asyncio.to_thread(licz))

    def glos_blisko(self, od: float, ile: int = 2, slabe: bool = False) -> bool:
        """Czy od chwili od mikrofon mial co najmniej ile glosnych blokow (czlowiek przy urzadzeniu, nie echo)."""
        return sum(1 for x in (self.slabe if slabe else self.glosne) if x >= od) >= ile

    def to_echo(self, tekst: str) -> bool:
        if not self.krz_tekst or not (self.mowi or time.monotonic() < self.echo_do):
            return False
        slowa = list(dict.fromkeys(_norm(tekst).split()))  # 0.1.50: "nie, nie, nie. Koniec zakupow." to nie echo
        if not slowa:
            return False
        ref = set(_norm(self.krz_tekst).split())

        def jest(w: str, ostatnie: bool) -> bool:
            # 0.1.18: ostatnie slowo partiala bywa urwane ("Sł" z "Słyszę") - poczatek slowa tez jest echem
            return w in ref or (ostatnie and len(w) >= 2 and any(x.startswith(w) for x in ref))

        trafione = [jest(w, i == len(slowa) - 1) for i, w in enumerate(slowa)]
        if len(slowa) <= 2:
            return all(trafione) and not any(w in STOPY for w in slowa)
        return sum(trafione) / len(slowa) >= 0.5

    def koniec_segmentu(self, tekst: str, zrodlo: str):
        teraz = time.monotonic()
        seg_od, self.seg_od = self.seg_od, None
        if self._obcy_glos(tekst, seg_od, teraz):
            self.segment, self.segment_ts = tekst, teraz
            self.partial_txt = ""
            return
        # 0.1.50: trzy wyjatki od filtrow echa - glos wywolujacego (odcisk po mowie), wypowiedz po wejsciu w slowo
        # (Krzeslaw juz milczy) i krotka odpowiedz na jego pytanie ("Tak." 21:10 zginelo jako echo)
        swoj = (self.seg_sim is not None and self.seg_sim >= ODCISK_SWOJ
                and (self.sk_ost is None or self.sk_ost < self.seg_sim))
        po_wtr = teraz - self.wtracenie_ts < 6.0
        odp = self._odp_na_pytanie(self.reszta(tekst), teraz)
        czlowiek = swoj or po_wtr or odp
        if czlowiek and (self.mowi or teraz < self.echo_do):
            log.info("%s: nie echo (%s) - przyjmuje: %s", self.nazwa,
                     "odcisk wywolujacego" if swoj else "po wejsciu w slowo" if po_wtr else "odpowiedz na pytanie", tekst[:80])
        if (not czlowiek and (self.mowi or teraz < self.echo_do)
                and not self.glos_blisko(max(self.segment_ts, teraz - 8), slabe=True)):
            log.info("%s: cichy glos w trakcie/tuz po mowie (echo) - pomijam: %s", self.nazwa, tekst[:80])
            self.segment, self.segment_ts = tekst, teraz
            self.partial_txt = ""
            return
        if not czlowiek and self.to_echo(self.reszta(tekst)):
            log.info("%s: echo wlasnego glosu - pomijam: %s", self.nazwa, tekst[:80])
            self._ucz_krz(seg_od, teraz)
            self.segment, self.segment_ts = tekst, time.monotonic()
            self.partial_txt = ""
            return
        nowe = self.reszta(tekst)
        self.segment, self.segment_ts = tekst, time.monotonic()
        self.partial_txt = ""
        if not nowe.strip(" .,!?-") or same_wypelniacze(nowe):
            if not self.zebrane:
                return
        else:
            if not self.zebrane:
                self.zebrane_od = seg_od if seg_od is not None else teraz - 2.0
            self.zebrane = f"{self.zebrane} {nowe}".strip()
        czekaj = KONIEC_PELNY_S if wyglada_na_koniec(self.zebrane) else KONIEC_NIEPELNY_S
        log.info("%s: segment (%s, czekam %.2f s): %s", self.nazwa, zrodlo, czekaj, self.zebrane[:120])
        self.anuluj_odpal()
        self.odpal_task = asyncio.create_task(self._odpal_po(czekaj))

    def _odp_na_pytanie(self, tekst: str, teraz: float) -> bool:
        """0.1.50: krotka odpowiedz (tak/nie/obie...) na pytanie, ktore Krzeslaw wlasnie konczy albo skonczyl."""
        n = _norm(tekst).split()
        if not n or len(n) > 2 or not all(w in ODP_KROTKIE for w in n):
            return False
        if not self.odp_gotowa or not self.krz_tekst.rstrip().endswith("?") or self.gra_do - teraz > ODP_OGON_S:
            return False
        if self.seg_sim is not None and self.seg_sim < ODCISK_OBCY_MOWA:
            return False  # ktos inny (dziecko) albo powtorka bez glosu
        ost = _norm(re.split(r"(?<=[.!?])\s+", self.krz_tekst.strip())[-1]).split()
        return not any(w in ost for w in n)  # slowo z samego pytania to echo

    def _wez_kolejke(self) -> str:
        """0.1.50: dopowiedzenia z kolejki do nastepnej tury (same potakniecia przepadaja)."""
        k, self.kolejka = self.kolejka, ""
        if k and all(w in POTAK or w in WYPELNIACZE for w in _norm(k).split()):
            log.info("%s: zalegle potakniecie - pomijam: %s", self.nazwa, k[:60])
            return ""
        return k

    def _zbedne_dopowiedzenie(self, tekst: str) -> bool:
        """0.1.50: krotkie dopowiedzenie w trakcie myslenia, ktore nie jest nowa trescia (21:08 "Okej." z konca
        wlasnej wypowiedzi Radka wrocilo jako zgoda na kapsulki)."""
        n = _norm(tekst).split()
        if not n or len(n) > 2:
            return False
        b = _norm(self.ost_uz).split()
        if b[-len(n):] == n:
            log.info("%s: powtorka konca wypowiedzi - pomijam: %s", self.nazwa, tekst[:60])
            return True
        if self.seg_sim is not None and self.seg_sim < ODCISK_ODRZUC:
            log.info("%s: krotkie dopowiedzenie innym glosem (odcisk %.2f) - pomijam: %s", self.nazwa, self.seg_sim, tekst[:60])
            return True
        return False

    def _obcy_glos(self, tekst: str, seg_od: float | None, teraz: float) -> bool:
        """0.1.34: True = wypowiedz innej osoby niz wywolujacy (pominac). Pierwsza po wybudzeniu ustawia wzorzec."""
        self.seg_sim = None
        od = self.app.get("odcisk")
        if od is None or not od.dziala:
            return False
        # bez wlasnego glosu Krzeslawa (zacheta po wybudzeniu, koncowka odpowiedzi): od konca grania + 0,3 s
        od_t = max(seg_od if seg_od is not None else teraz - 2.0, self.echo_do - 1.7)
        pcm = self.okno_mic(od_t, teraz)
        sek = len(pcm) / (MIC_RATE * 2)
        sim, v = self.odcisk_ocen(pcm)
        if sim == -1.0:
            # 0.1.35: po mowie odrzucamy tylko pewne echo - segment bywa mieszany (19:09: "Hej, Krzysztof" Radka
            # + zacheta "Jestem." dalo 0,35); niepewne rozstrzyga filtr tekstu, a wzorca z niego nie bierzemy
            if (self.sk_ost or 0.0) >= ODCISK_KRZ_PEWNY:
                log.info("%s: glos Krzeslawa (echo, odcisk %.2f) - pomijam: %s", self.nazwa, self.sk_ost, tekst[:80])
                return True
            log.info("%s: odcisk podobny do Krzeslawa (%.2f) - nie ustawiam wzorca: %s", self.nazwa,
                     self.sk_ost or 0.0, tekst[:60])
            return False
        if v is None:
            return False
        slowa = _norm(tekst).split()
        if self.odcisk_ref is None:
            # 0.1.35: 19:09 wzorzec dwa razy wzial sie z zachety Krzeslawa ("Słucham?", "Jestem.") -
            # okno od konca grania + 0,8 s (strumien mikrofonu bywa opozniony) i nic podobnego do Krzeslawa
            pcm2 = self.okno_mic(max(od_t, self.gra_do + 0.8), teraz)
            sek2 = len(pcm2) / (MIC_RATE * 2)
            if sek2 >= 1.0 and not self.mowi:
                sim2, v2 = self.odcisk_ocen(pcm2)
                if v2 is None:
                    return False
                db2 = _najglosniej_db(pcm2, 1.2)
                if db2 < ODCISK_WZORZEC_MIN_DB:
                    log.info("%s: za cicho na wzorzec (%.0f dB) - nie ustawiam: %s", self.nazwa, db2, tekst[:60])
                    return False
                if self.sk_ost is not None and self.sk_ost >= ODCISK_WZORZEC_MAX_KRZ:
                    log.info("%s: fragment podobny do Krzeslawa (%.2f) - nie ustawiam wzorca: %s",
                             self.nazwa, self.sk_ost, tekst[:60])
                    return False
                self.odcisk_ref = v2
                log.info("%s: odcisk glosu ustawiony (%.1f s, %.0f dB, Krzeslaw %s): %s", self.nazwa, sek2, db2,
                         "-" if self.sk_ost is None else f"{self.sk_ost:.2f}", tekst[:60])
            return False
        stop = any(w in STOPY for w in slowa)
        self.seg_sim = sim
        log.info("%s: odcisk %.2f, Krzeslaw %s (%.1f s): %s", self.nazwa, sim,
                 "-" if self.sk_ost is None else f"{self.sk_ost:.2f}", sek, tekst[:60])
        if sim < ODCISK_ODRZUC and sek >= 1.2 and len(slowa) >= 3 and not stop:
            log.info("%s: inny glos (odcisk %.2f) - pomijam: %s", self.nazwa, sim, tekst[:80])
            return True
        if sim >= 0.45 and not self.mowi:
            self.odcisk_ref = od.dolicz(self.odcisk_ref, v)
        return False

    def _seg_obcy(self, od_t: float):
        """0.1.38: True/False z pomiarow partiali od od_t (max < ODCISK_OBCY_SEG = nie wywolujacy), None bez pomiarow."""
        if self.odcisk_ref is None:
            return None
        s = [x[1] for x in self.seg_sims if x[0] >= od_t - 0.5]
        if not s:
            return None
        return max(s) < ODCISK_OBCY_SEG

    async def _obcy_w_mowie(self, tekst: str, od_t: float | None) -> bool:
        """0.1.36: wypowiedz w trakcie mowy Krzeslawa od kogos innego niz wywolujacy (21.12: dzieci przerywaly)."""
        if self.odcisk_ref is None or any(w in STOPY for w in _norm(tekst).split()):
            return False
        teraz = time.monotonic()
        werdykt = self._seg_obcy(od_t if od_t is not None else teraz - 6.0)
        if werdykt is not None:
            s = [x[1] for x in self.seg_sims if x[0] >= (od_t if od_t is not None else teraz - 6.0) - 0.5]
            if werdykt:
                log.info("%s: inny glos w trakcie mowy (partiale max %.2f) - nie przerywam: %s", self.nazwa, max(s), tekst[:60])
            return werdykt
        try:
            sim, _ = await asyncio.to_thread(self.odcisk_ocen, self.okno_mic(max(od_t or teraz - 3.0, teraz - 6.0), teraz))
        except Exception:  # noqa: BLE001
            return False
        if sim is not None and sim != -1.0 and sim < ODCISK_OBCY_MOWA:
            log.info("%s: inny glos w trakcie mowy (odcisk %.2f) - nie przerywam: %s", self.nazwa, sim, tekst[:60])
            return True
        return False

    async def _odpal_po(self, czekaj: float):
        try:
            await asyncio.sleep(czekaj)
        except asyncio.CancelledError:
            return
        tekst, self.zebrane = self.zebrane, ""
        zebrane_od, self.zebrane_od = self.zebrane_od, None
        if not tekst:
            return
        if self.odp_task and not self.odp_task.done():
            if not self.mowi:
                if self._zbedne_dopowiedzenie(tekst):
                    return
                self.kolejka = f"{self.kolejka} {tekst}".strip()
                self.kolejka_ts = time.monotonic()
                log.info("%s: dopowiedzenie do kolejki: %s", self.nazwa, tekst[:120])
            elif self._odp_na_pytanie(tekst, time.monotonic()):
                # 0.1.50: odpowiedz padla na koncowce pytania - pojdzie jako nastepna tura, gdy Krzeslaw skonczy
                self.kolejka = f"{self.kolejka} {tekst}".strip()
                self.kolejka_ts = time.monotonic()
                log.info("%s: odpowiedz na koncowce pytania - do kolejki: %s", self.nazwa, tekst[:60])
            elif len(_norm(tekst).split()) >= 2 and not same_wypelniacze(tekst):
                if await self._obcy_w_mowie(tekst, zebrane_od):
                    return
                # 0.1.20: krotkie pytanie w trakcie mowy (nie przerwalo od razu) - po jego koncu odpowiadamy na nie
                log.info("%s: pytanie w trakcie mowy - przerywam i odpowiadam: %s", self.nazwa, tekst[:60])
                k = self._wez_kolejke()
                await self._przerwij_mowe()
                self.odp_task = asyncio.create_task(self.odpowiedz(f"{k} {tekst}".strip()))
            else:
                log.info("%s: krotki wtret w trakcie mowy - pomijam: %s", self.nazwa, tekst[:60])
            return
        log.info("%s: uslyszane: %s", self.nazwa, tekst)
        self.w_toku = tekst
        self.odp_task = asyncio.create_task(self.odpowiedz(tekst))

    async def tekst(self, d: dict):
        async with self.wyslij_lock:
            if not self.ws.closed:
                # 0.1.14: zwarty JSON - firmware va_client szuka ciagow typu "value":"idle" bez spacji;
                # json.dumps() domyslnie daje '"value": "idle"' i urzadzenie ignorowalo fazy, ack i hello
                # (stad m.in. watchdog no_speech ucinajacy mikrofon po 12 s od wybudzenia)
                await self.ws.send_str(json.dumps(d, separators=(",", ":"), ensure_ascii=False))

    async def faza_(self, wartosc: str, **extra):
        self.faza = wartosc
        await self.tekst({"type": "phase", "value": wartosc, **extra})

    async def audio(self, pcm: bytes):
        # PCM16 24 kHz mono = 48000 B/s. Wysylamy najwyzej AUDIO_LEAD_S przed tym, co glosnik gra:
        # firmware nie czysci bufora przy wejsciu w slowo, wiec przerwanie = przestajemy dosylac.
        for i in range(0, len(pcm), FRAME):
            if self.ws.closed:
                return
            ramka = pcm[i : i + FRAME]
            teraz = time.monotonic()
            zapas = self.gra_do - teraz
            if zapas > AUDIO_LEAD_S:
                await asyncio.sleep(zapas - AUDIO_LEAD_S)
                teraz = time.monotonic()
            self.gra_do = max(self.gra_do, teraz) + len(ramka) / 48000
            self.echo_do = self.gra_do + 2.0
            cel = 10 ** (DUCK_DB / 20) if teraz < self.przycisz_do else 1.0
            rampa = 480
            if cel > self.g_akt:  # powrot plynny przez DUCK_POWROT_S, nie skokiem
                krok = (1.0 - 10 ** (DUCK_DB / 20)) * (len(ramka) / 48000) / max(DUCK_POWROT_S, 0.05)
                cel = min(cel, self.g_akt + krok)
                rampa = len(ramka) // 2
            if cel != 1.0 or self.g_akt != 1.0:
                ramka = sciszaj(ramka, self.g_akt, cel, rampa)
            self.g_akt = cel
            async with self.wyslij_lock:
                if self.ws.closed:
                    return
                await self.ws.send_bytes(ramka)

    # --- STT ---
    async def stt_otworz(self):
        if (self.stt is not None and not self.stt.closed) or self.otwiera:
            return
        if time.monotonic() < self.stt_blokada_do:
            return
        self.otwiera = True
        model = STT_MODEL if self.stt_v3_blad else stt_model()
        self.stt_jest_v3 = model.startswith("scribe_v3")
        self.p_tury = None
        url = (
            "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
            f"?model_id={model}&audio_format=pcm_{MIC_RATE}&language_code=pl"
            f"&vad_silence_threshold_secs={STT_SILENCE}"
            + (f"&commit_strategy=turn_prediction&eager_end_of_turn_threshold={STT_WCZESNY_P}"
               if self.stt_jest_v3 else "&commit_strategy=vad")
        )
        self.stt_od = time.monotonic()
        try:
            self.stt = await self.app["http"].ws_connect(url, headers={"xi-api-key": EL_KEY}, heartbeat=20)
            self.stt_task = asyncio.create_task(self.stt_czytaj(self.stt))
            log.info("%s: STT otwarte (%d ramek z bufora)%s", self.nazwa, len(self.bufor),
                     "" if self.stt_jest_v3 else f" [{model}]")
        finally:
            self.otwiera = False
        bufor, self.bufor = self.bufor, []
        for pcm in bufor:
            await self.stt_wyslij(pcm)

    async def stt_zamknij(self):
        if self.stt is not None and not self.stt.closed:
            await self.stt.close()
        self.stt = None

    async def stt_wyslij(self, pcm: bytes):
        self._energia(pcm)
        self.mic_ring += pcm
        self.mic_ring_t = time.monotonic()
        if len(self.mic_ring) > MIC_RATE * 2 * 20:
            del self.mic_ring[: len(self.mic_ring) - MIC_RATE * 2 * 20]
        if time.monotonic() < self.ignoruj_mic_do:
            return  # gra klip wybudzenia - nie karm STT wlasnym glosem
        if self.otwiera or self.stt is None or self.stt.closed:
            if len(self.bufor) < 400:  # ok. 8 s przy ramkach 20 ms
                self.bufor.append(pcm)
            if not self.otwiera and self.stt is not None and self.stt.closed:
                asyncio.create_task(self.stt_otworz())  # STT zamkniete przez ElevenLabs - otworz ponownie
            return
        self.d_ramki += 1
        # 0.1.29: zapis calej sesji w kawalkach po 60 s (diagnostyka echa), nazwa pliku = poczatek kawalka
        if not self.nagranie:
            self.nagranie_od = time.time()
        self.nagranie += pcm
        if len(self.nagranie) >= MIC_RATE * 2 * 60:
            zapisz_nagranie(bytes(self.nagranie), "", self.nagranie_od)
            self.nagranie = bytearray()
        if self.d_ramki % 5 == 0:  # co 5. ramka do RMS, zeby nie mielic CPU
            import array

            a = array.array("h")
            a.frombytes(pcm[: len(pcm) // 2 * 2])
            self.d_suma2 += sum(v * v for v in a)
            self.d_probki += len(a)
        try:
            await self.stt.send_json(
                {
                    "message_type": "input_audio_chunk",
                    "audio_base_64": base64.b64encode(pcm).decode(),
                    "commit": False,
                    "sample_rate": MIC_RATE,
                }
            )
        except Exception as e:  # noqa: BLE001
            log.warning("%s: STT wysylka: %r", self.nazwa, e)

    async def stt_czytaj(self, ws):
        try:
            async for m in ws:
                if m.type != aiohttp.WSMsgType.TEXT:
                    continue
                d = json.loads(m.data)
                typ = d.get("message_type", "")
                tekst = (d.get("text") or "").strip()
                if "turn_probability" in d:
                    try:
                        self.p_tury, self.p_tury_ts = float(d["turn_probability"]), time.monotonic()
                    except (TypeError, ValueError):
                        pass
                if typ == "eager_end_of_turn" and tekst:
                    # 0.1.43: STT ocenia, ze to raczej koniec tury - zamykamy segment od razu (odpowiedz zaczyna
                    # sie liczyc), glos i tak czeka na brame; gdy padna kolejne slowa, odpowiedz idzie do kosza
                    if self.ten_sam(tekst):
                        continue
                    self.anuluj_pilnowanie()
                    self.koniec_segmentu(tekst, f"wczesny koniec p={self.p_tury if self.p_tury is not None else -1:.2f}")
                    continue
                if typ == "partial_transcript" and tekst:
                    self.d_partiale += 1
                    self.d_ostatni = tekst
                    if PARTIALE_LOG and tekst != self.d_log_ost:
                        self.d_log_ost = tekst  # 0.1.39: podglad tego, co rozumie STT (test Radka 21.12)
                        log.info("%s: STT> %s", self.nazwa, tekst[-120:])
                    if self.ten_sam(tekst):
                        continue  # powtorka zamknietego segmentu
                    self.mowa_ts = time.monotonic()
                    if self.seg_od is None:
                        self.seg_od = self.mowa_ts - 0.8  # 0.1.34: partial przychodzi z opoznieniem
                    await self.mowa_wykryta(tekst)
                    self.pilnuj_partiala(tekst)
                elif typ.startswith("committed_transcript") and tekst and typ == "committed_transcript":
                    self.anuluj_pilnowanie()
                    if self.ten_sam(tekst):
                        continue
                    await self.mowa_wykryta(tekst, wymus=True)
                    self.koniec_segmentu(tekst, "cisza")
                elif typ in ("error", "auth_error", "quota_exceeded", "input_error", "invalid_request") \
                        or typ.endswith("_error"):
                    log.warning("%s: STT %s", self.nazwa, d)
                    if self.stt_jest_v3 and not self.d_partiale and "auth" not in typ and typ != "quota_exceeded":
                        self.stt_v3_blad = True  # 0.1.43: v3 nie przyjety - nastepne otwarcie na v2
                        log.warning("%s: STT v3 odrzucony - wracam do %s", self.nazwa, STT_MODEL)
                    if typ in ("auth_error", "quota_exceeded") or "auth" in typ:
                        self.stt_blokada_do = time.monotonic() + STT_BLOKADA_S
                        await self.tekst({"type": "error", "audible": True, "message": f"STT {typ}"})
        except Exception as e:  # noqa: BLE001
            log.warning("%s: STT czytanie: %r", self.nazwa, e)
        finally:
            rms = (self.d_suma2 / self.d_probki) ** 0.5 if self.d_probki else 0.0
            import math

            dbfs = 20 * math.log10(rms / 32768) if rms > 0 else -120.0
            log.info(
                "%s: STT zamkniete (ramek %d, mikrofon %.1f dBFS, partiali %d, ostatni: %s)",
                self.nazwa, self.d_ramki, dbfs, self.d_partiale, self.d_ostatni[:60],
            )
            zapisz_nagranie(bytes(self.nagranie), self.d_ostatni, getattr(self, "nagranie_od", time.time()))
            self.nagranie = bytearray()
            self.d_ramki = self.d_partiale = self.d_probki = 0
            self.d_suma2 = 0.0
            self.d_ostatni = ""

    def anuluj_pilnowanie(self):
        if self.partial_task and not self.partial_task.done():
            self.partial_task.cancel()
        self.partial_task = None

    def pilnuj_partiala(self, tekst: str):
        self.anuluj_odpal()  # uzytkownik dalej mowi - koniec tury odsuwa sie
        if tekst == self.partial_txt and self.partial_task and not self.partial_task.done():
            return
        self.partial_txt = tekst
        self.anuluj_pilnowanie()
        self.partial_task = asyncio.create_task(self._domknij_po(tekst))

    async def _domknij_po(self, tekst: str):
        try:
            await asyncio.sleep(PARTIAL_DOMKNIJ_S)
        except asyncio.CancelledError:
            return
        self.koniec_segmentu(tekst, "bez ciszy")

    def _stan_mowy(self, teraz: float) -> tuple[str, str, bool]:
        """0.1.52: (co wybrzmialo, co nie, czy model jeszcze pisal) dla biezacej odpowiedzi w chwili `teraz`."""
        gotowe = [(len(t), do - od) for t, od, do in self.mowa_log if od is not None and do is not None and do > od]
        czas = sum(d for _, d in gotowe)
        tempo = sum(n for n, _ in gotowe) / czas if czas >= 1.0 else ZNAKI_NA_S
        pow_, reszta = [], []
        for t, od, do in self.mowa_log:
            if od is None or od >= teraz:
                reszta.append(t)  # synteza jeszcze nie dala dzwieku albo dzwiek czeka w kolejce
            elif do is not None and do - teraz <= OGON_S:
                pow_.append(t)
            else:
                n = int((teraz - od) * tempo)
                if len(t) - n <= 10:
                    pow_.append(t)  # zostala koncowka slowa - liczymy jako powiedziane
                    continue
                k = t.rfind(" ", 0, max(n, 0) + 1)
                if k > 0:
                    pow_.append(t[:k].rstrip(" ,;:-"))
                    reszta.append(t[k:].strip())
                else:
                    reszta.append(t)
        m = self.mowca
        niepelna = False
        if m is not None:
            reszta += m.plan[m.poszlo:]
            if m.bufor.strip():
                reszta.append(oczysc(m.bufor).strip())
            niepelna = not m.zamkniety
        return " ".join(pow_).strip(), " ".join(x for x in reszta if x).strip(), niepelna

    def _notuj_przerwanie(self, porzucona: bool = False):
        try:  # dopisek do przerwania mowy nie moze go nigdy zablokowac
            self._notuj_przerwanie_(porzucona)
        except Exception as e:  # noqa: BLE001
            log.exception("%s: notowanie przerwania: %r", self.nazwa, e)
            self.mowa_log, self.mowca = [], None

    def _notuj_przerwanie_(self, porzucona: bool = False):
        """0.1.52: wolane tuz po anulowaniu odpowiedzi. Zapisuje, co wybrzmialo, i poprawia historie rozmowy
        (lekki dopisuje do niej cala odpowiedz, gdy model skonczy pisac - zwykle dlugo przed koncem mowienia)."""
        h = self.lekki_hist
        swoj = (len(h) >= 2 and h[-1] is not self.hist_znak and h[-1].get("role") == "assistant"
                and h[-2].get("role") == "user")
        log_, self.mowa_log = self.mowa_log, []
        m, self.mowca = self.mowca, None
        try:
            if porzucona:
                # odpowiedz wyrzucona przed pierwszym dzwiekiem, pytanie wroci sklejone z dopowiedzeniem
                if swoj:
                    del h[-2:]
                    log.info("%s: porzucona odpowiedz usunieta z historii", self.nazwa)
                if self.nota_w_turze and self.przerwane:
                    self.przerwane["razy"] = max(0, self.przerwane["razy"] - 1)
                return
            self.mowa_log, self.mowca = log_, m
            teraz = time.monotonic()
            zaczal = any(od is not None and od < teraz for _, od, _ in log_)
            pow_, reszta, niepelna = self._stan_mowy(teraz)
            self.mowa_log, self.mowca = [], None
            if not zaczal:
                if swoj:  # odpowiedz gotowa, ale nie padlo ani slowo (np. nowe wybudzenie w trakcie czekania)
                    h[-1] = {"role": "assistant", "content": "…"}
                    log.info("%s: odpowiedz przerwana przed pierwszym slowem - historia poprawiona", self.nazwa)
                return
            if not reszta and not niepelna:
                return  # zdazyl powiedziec wszystko
            self.przerwane = {"pow": pow_, "reszta": reszta, "niepelna": niepelna, "ts": teraz, "razy": 0,
                              "uz": self.tura_uz}
            tresc = (pow_ + "…") if pow_ else "…"
            if swoj:
                h[-1] = {"role": "assistant", "content": tresc}
            elif self.tura_uz:
                h.append({"role": "user", "content": self.tura_uz})
                h.append({"role": "assistant", "content": tresc})
            log.info("%s: przerwano po «%s» - nie wybrzmialo%s: «%s»", self.nazwa, pow_[-80:],
                     " (model jeszcze pisal)" if niepelna else "", reszta[:120])
        finally:
            self.hist_znak = h[-1] if h else None  # drugie wywolanie dla tej samej tury niczego nie ruszy

    def _nota_przerwania(self) -> str:
        """0.1.52: adnotacja do kolejnych tur po przerwaniu (najwyzej PRZERWANIE_TUR razy, do PRZERWANIE_TTL_S)."""
        p = self.przerwane
        if not p:
            return ""
        if time.monotonic() - p["ts"] > PRZERWANIE_TTL_S or p["razy"] >= PRZERWANIE_TUR:
            self.przerwane = None
            return ""
        p["razy"] += 1
        reszta = p["reszta"][:500]
        if p["razy"] == 1:
            return ("(Przerwałem ci w pół wypowiedzi. "
                    + (f"Zdążyłeś powiedzieć mniej więcej: «{p['pow'][-300:]}». " if p["pow"] else "Nie zdążyłeś nic powiedzieć. ")
                    + (f"Nie wybrzmiało: «{reszta}». " if reszta else "")
                    + ("Dalszego ciągu jeszcze nie ułożyłeś. " if p["niepelna"] else "")
                    + "Najpierw odpowiedz na to, co mówię teraz. Do niewypowiedzianej części wróć tylko wtedy, gdy o to "
                    "proszę albo gdy nadal jest potrzebna i moje słowa jej nie zastępują - krótko, bez powtarzania tego, "
                    "co już padło. Samego przerwania nie komentuj.) ")
        if not reszta:
            return ""
        return (f"(Wcześniej przerwałem ci i nie wybrzmiało: «{reszta}». Jeśli od tamtej pory już to powiedziałeś "
                "albo temat się zmienił, pomiń to.) ")

    async def _przerwij_mowe(self):
        if self.odp_task and not self.odp_task.done():
            self.odp_task.cancel()
            self._notuj_przerwanie()  # 0.1.52
        self.odp_task = None
        self.mowi = False
        self.gra_do = 0.0
        self.przycisz_do = 0.0
        self.kolejka = ""
        await self.faza_("listening")  # firmware na 'listening' czysci bufor glosnika

    async def mowa_wykryta(self, tekst: str, wymus: bool = False):
        if self.mowi:
            # Krzeslaw mowi - prawdziwe wejscie w slowo: milknie od razu, wypowiedz idzie jako nowa tura
            nowe = self.reszta(tekst)
            stop = any(w in STOPY for w in _norm(nowe).split())
            # 0.1.34: odcisk glosu - ostatnie 1,2 s mikrofonu porownane ze wzorcem wywolujacego (co 0,3 s)
            teraz = time.monotonic()
            sim = None
            if (self.odcisk_ref is not None or self.app.get("odcisk_krz") is not None) and nowe.strip(" .,!?-"):
                if teraz - self.sim_ost[0] > 0.3:
                    sim, _ = await asyncio.to_thread(self.odcisk_ocen, self.okno_mic(teraz - 1.2, teraz))
                    self.sim_ost = (teraz, sim)
                else:
                    sim = self.sim_ost[1]
            if sim is not None and sim != -1.0 and teraz - self.sim_ost[0] < 0.05:
                self.seg_sims = [x for x in self.seg_sims if teraz - x[0] < 30] + [(teraz, sim)]
            werdykt = self._seg_obcy(self.seg_od if self.seg_od is not None else teraz - 3.0)
            if werdykt and sim is not None and sim != -1.0:
                sim = min(sim, ODCISK_OBCY_MOWA - 0.01)  # 0.1.38: wypowiedz dziecka - nie sciszac w ogole
            if sim == -1.0 and not stop:
                return  # 0.1.34: w mikrofonie slychac samego Krzeslawa (echo) - nie sciszac, nie przerywac
            ten_sam = sim is not None and sim >= ODCISK_TEN_SAM
            if self.odcisk_ref is not None and sim is not None and sim < ODCISK_OBCY_MOWA and not stop:
                if time.monotonic() - self.cichy_log > 3:
                    self.cichy_log = time.monotonic()
                    log.info("%s: inny glos w trakcie mowy (odcisk %.2f) - nie sciszam: %s", self.nazwa, sim, nowe[:40])
                return  # 0.1.36: dzieci / ktos obok - Krzeslaw mowi dalej do wywolujacego
            # 0.1.33: sciszanie juz przy glosie ponad GATE_DB (Radek z dalszej czesci kuchni nie przekraczal -22 dB
            # i Krzeslaw sie nie sciszal, log 18:51); samo przerwanie mowy dalej wymaga mocnego glosu (BARGE_DB)
            if ten_sam or (nowe.strip(" .,!?-") and not self.to_echo(nowe)
                           and self.glos_blisko(time.monotonic() - 1.25, 2, slabe=True)):
                if ten_sam and time.monotonic() >= self.przycisz_do:
                    log.info("%s: odcisk %.2f - wywolujacy mowi, przyciszam (%s)", self.nazwa, sim, nowe[:40])
                elif time.monotonic() >= self.przycisz_do:
                    log.info("%s: ktos mowi - przyciszam (%s)", self.nazwa, nowe[:40])
                self.przycisz_do = time.monotonic() + DUCK_HOLD_S
            if not ten_sam and not self.glos_blisko(time.monotonic() - 1.25, 1 if stop else 2):
                if time.monotonic() - self.cichy_log > 3:
                    self.cichy_log = time.monotonic()
                    log.info("%s: cichy glos w trakcie mowy (echo) - nie przerywam: %s", self.nazwa, nowe[:40])
                return
            if nowe.strip(" .,!?-") and not self.to_echo(nowe):
                if time.monotonic() >= self.przycisz_do:
                    log.info("%s: ktos mowi - przyciszam (%s)", self.nazwa, nowe[:40])
                self.przycisz_do = time.monotonic() + DUCK_HOLD_S
            if len(nowe) < BARGE_MIN_CHARS and not wymus:
                return
            slowa = len(_norm(nowe).split())
            # 0.1.20: jak Claude - krotkie wtracenie tylko scisza; milknie przy stop/czekaj, przy 4+ slowach
            # albo gdy mowa trwa ponad sekunde (4 glosne bloki po 0,25 s w ostatnich 1,5 s)
            if (self.to_echo(nowe) and not ten_sam) or not (stop or slowa >= 4 or (ten_sam and slowa >= 2)
                                                           or (slowa >= 2 and self.glos_blisko(time.monotonic() - 1.5, 4))):
                return
            log.info("%s: wejscie w slowo (%s)", self.nazwa, nowe[:40])
            self.wtracenie_ts = time.monotonic()  # 0.1.50: segment po przerwaniu nie jest echem
            k = self._wez_kolejke()
            await self._przerwij_mowe()
            if k:  # 0.1.50: 21:12 "ser rozsypkowy" z kolejki przepadl przy przerwaniu
                self.zebrane = f"{k} {self.zebrane}".strip()
                log.info("%s: dopowiedzenie z kolejki dolaczone do nastepnej tury: %s", self.nazwa, k[:80])
            return
        if self.odp_task and not self.odp_task.done():
            if self.w_toku and not self.mowi and await self._dopowiada(tekst):
                # 0.1.42: mowisz dalej, zanim Krzeslaw sie odezwal - szykowana odpowiedz do kosza, calosc od nowa
                log.info("%s: dopowiadasz - porzucam szykowana odpowiedz: %s", self.nazwa, self.w_toku[:80])
                poprz, self.w_toku = self.w_toku, ""
                self.odp_task.cancel()
                self._notuj_przerwanie(porzucona=True)  # 0.1.52: gotowa, niewypowiedziana odpowiedz znika z historii
                self.odp_task = None
                self.zebrane = f"{poprz} {self.zebrane}".strip()
            return  # agent mysli - dopowiedzenie zbiera sie w segmentach i trafi do kolejki
        if self.faza != "listening":
            await self.faza_("listening")

    async def _dopowiada(self, tekst: str) -> bool:
        """0.1.42: nowy partial od wywolujacego (nie powtorka, nie obcy glos), gdy odpowiedz jeszcze nie gra."""
        nowe = self.reszta(tekst)
        if len(nowe.strip(" .,!?-")) < 2 or same_wypelniacze(nowe):
            return False
        if self.odcisk_ref is not None:
            teraz = time.monotonic()
            try:
                sim, _ = await asyncio.to_thread(self.odcisk_ocen, self.okno_mic(teraz - 1.2, teraz))
            except Exception:  # noqa: BLE001
                sim = None
            if sim is not None and sim != -1.0 and sim < ODCISK_OBCY_MOWA:
                return False
        return not self.mowi

    async def _ocen_koniec(self, tekst: str):
        """0.1.42: szybka ocena sensu - czy wywolujacy skonczyl mysl (T), czy urwal i zaraz doda (N)."""
        lk = self.app.get("lekki")
        if lk is None or not getattr(lk, "klucz", ""):
            return
        t0 = time.monotonic()
        try:
            d = await asyncio.wait_for(lk._api(
                "Oceniasz transkrypcje mowy na zywo. Odpowiadasz jedna litera: T jesli mowiacy skonczyl mysl "
                "i czeka na odpowiedz, N jesli wypowiedz jest urwana albo to dopiero wstep i zaraz doda reszte.",
                [{"role": "user", "content": f"Ostatnio powiedziales: «{self.krz_tekst[-200:]}»\nWypowiedz: «{tekst}»"}],
                None, 2), timeout=2.0)
            o = "".join(b.get("text", "") for b in d.get("content", []) if b.get("type") == "text").strip().upper()[:1]
        except Exception as e:  # noqa: BLE001
            log.info("%s: ocena konca nieudana: %r", self.nazwa, e)
            return
        if self.w_toku == tekst and o in ("T", "N"):
            self.koniec_ocena = o
            log.info("%s: koniec wypowiedzi: %s (%.2f s)", self.nazwa, "skonczyl" if o == "T" else "urwal", time.monotonic() - t0)

    async def brama(self):
        """0.1.42: czekaj z glosem (i akcjami) na cisze uzytkownika; jej dlugosc z oceny sensu."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < BRAMA_MAX_S:
            p = self.p_tury if (self.p_tury is not None and time.monotonic() - self.p_tury_ts < 8) else None
            if p is not None:  # 0.1.43: ocena konca tury prosto z STT (v3)
                potrzeba = BRAMA_PEWNY_S if p >= P_KONIEC else BRAMA_URWANY_S if p < P_URWANE else BRAMA_DOMYSLNA_S
            else:
                potrzeba = {"T": BRAMA_PEWNY_S, "N": BRAMA_URWANY_S}.get(self.koniec_ocena or "", BRAMA_DOMYSLNA_S)
            if time.monotonic() - self.mowa_ts >= potrzeba:
                break
            await asyncio.sleep(0.05)
        if self.w_toku:
            log.info("%s: brama: p=%s, cisza %.2f s, czekalem %.2f s", self.nazwa,
                     "-" if self.p_tury is None else f"{self.p_tury:.2f}", time.monotonic() - self.mowa_ts,
                     time.monotonic() - t0)
        self.w_toku = ""  # od teraz odpowiedz jest juz "wypowiedziana" - dopowiedzenie idzie zwyklym torem

    # --- odpowiedz ---
    async def odpowiedz(self, tekst: str, zalegle: bool = False):
        t0 = time.monotonic()
        surowy = tekst
        self.odp_gotowa, self.odp_dzwiek_ts, self.ost_uz = False, None, tekst  # 0.1.50
        self.w_toku, self.koniec_ocena = tekst, None  # 0.1.42
        if self.p_tury is None:  # 0.1.43: przy STT v3 ocene konca daje samo STT
            asyncio.create_task(self._ocen_koniec(tekst))
        if self.po_klipie:
            self.po_klipie = False
            tekst = usun_klip(tekst)
            if tekst != surowy:
                log.info("%s: wyciety tekst zachety: %r -> %r", self.nazwa, surowy[:60], tekst[:60])
        if len(tekst.strip(" .,!?-")) < 2:
            log.info("%s: po wycieciu zachety nic nie zostalo - slucham dalej", self.nazwa)
            return
        if _norm(tekst) in ZAMKNIJ and not self.zakupy.get("aktywny"):
            # 0.1.44: "koniec" / "to wszystko" zamyka mikrofon od razu, bez czekania na koniec okna rozmowy
            await self.brama()  # gdyby jednak mowil dalej, tura zostanie porzucona jak kazda inna
            log.info("%s: koniec rozmowy na zyczenie (%s) - zamykam mikrofon", self.nazwa, tekst[:40])
            self.przerwane = None  # 0.1.52: rozmowa zamknieta - do przerwanego watku nie wracamy
            await self.faza_("idle", followup=False)
            asyncio.create_task(self.dzwiek_zamkniecia())
            return
        pierwsza, self.po_wybudzeniu = self.po_wybudzeniu, False
        uz = tekst  # surowe slowa uzytkownika (bramki 'wprost' lekkiego Krzeslawa)
        if zalegle:  # 0.1.50: powiedziane, zanim Krzeslaw sie odezwal - nie jest odpowiedzia na jego ostatnie pytanie
            tekst = UWAGA_ZALEGLE + tekst
        try:
            nota = self._nota_przerwania()  # 0.1.52
        except Exception as e:  # noqa: BLE001
            log.exception("%s: nota przerwania: %r", self.nazwa, e)
            nota, self.przerwane = "", None
        self.nota_w_turze = bool(nota)
        self.zakupy.pop("uwaga", None)
        if nota:
            if self.zakupy.get("aktywny"):
                self.zakupy["uwaga"] = nota  # tryb zakupow sklada tekst sam
            else:
                tekst = nota + tekst
        if not pierwsza:
            tekst = PREFIKS_DALEJ + tekst
        try:
            await self.faza_("thinking")
            if time.monotonic() - self.conv_ts > CONV_TTL_S:
                self.conv_id = None
                self.lekki_hist = []
                if self.przerwane and not nota:
                    self.przerwane = None  # nowa rozmowa po dlugiej przerwie
            # 0.1.52: znaczniki tury - po nich przerwanie rozpozna wpis tej tury w historii
            self.mowa_log, self.mowca, self.tura_uz = [], None, uz
            self.hist_znak = self.lekki_hist[-1] if self.lekki_hist else None
            ponowne = 0
            while True:
                wynik = await self.agent(PREFIKS_STT + tekst, uz)
                self.conv_id = wynik.get("conversation_id") or self.conv_id
                self.conv_ts = time.monotonic()
                # kolejka: jesli uzytkownik cos dolozyl, ta odpowiedz nie jest czytana -
                # dopowiedzenie idzie jako kolejna tura tej samej rozmowy, agent odpowiada lacznie
                tw = time.monotonic()
                while self.uzytkownik_mowi() and time.monotonic() - tw < 10:
                    await asyncio.sleep(0.1)
                # 0.1.31: najwyzej jedno ponowne pytanie; gdy odpowiedz juz poszla glosem - dopowiedzenie
                # bedzie nastepna tura (po tej odpowiedzi), zamiast wyrzucac gotowa odpowiedz w kolko
                if not self.kolejka or ponowne >= 1 or wynik.get("powiedziane"):
                    break
                ponowne += 1
                dop, self.kolejka = self.kolejka, ""
                uz = dop
                log.info("%s: agent odpowiedzial, ale jest dopowiedzenie - pytam ponownie: %s", self.nazwa, dop[:120])
                tekst = (
                    "(Dopowiedzenie do mojej poprzedniej wypowiedzi. Twojej poprzedniej odpowiedzi nie "
                    "uslyszalem - odpowiedz jeszcze raz, lacznie na calosc. Nie wykonuj ponownie akcji, "
                    f"ktore juz wykonales.) {'' if pierwsza else PREFIKS_DALEJ}{dop}"
                )
            self.odp_gotowa = True  # 0.1.50
            mowa = (((wynik.get("response") or {}).get("speech") or {}).get("plain") or {}).get("speech", "")
            dalej = bool(wynik.get("continue_conversation"))
            t1 = time.monotonic()
            log.info("%s: agent %.2f s: %s", self.nazwa, t1 - t0, mowa)
            if "[cisza]" in mowa.lower() or _norm(mowa) in ("", "cisza"):
                self.cisze += 1
                if self.cisze < CISZE_MAX or self.zakupy.get("aktywny"):
                    # 0.1.43: jedno "nie do mnie" nie zamyka rozmowy (21.12: zle rozpoznane zdanie Radka ja zamknelo)
                    log.info("%s: nie do mnie - milcze, slucham dalej", self.nazwa)
                    await self.faza_("idle", followup=True)
                    return
                log.info("%s: nie do mnie - milcze i koncze rozmowe", self.nazwa)
                self.cisze = 0
                await self.faza_("idle", followup=False)
                asyncio.create_task(self.dzwiek_zamkniecia())
                return
            self.cisze = 0
            do_syntezy = "" if wynik.get("powiedziane") else oczysc(mowa)
            if do_syntezy:
                await self.brama()
                self.krz_tekst = do_syntezy
                await self.synteza(do_syntezy, t1)
            if True:
                zostalo = self.gra_do - time.monotonic()
                if zostalo > 0:
                    await asyncio.sleep(zostalo + 0.15)
            # rozmowa ciagla: po kazdej odpowiedzi mikrofon zostaje otwarty (okno follow_up_ms)
            if self.zakupy.pop("zamknij", False):  # 0.1.46: koniec trybu zakupow - podsumowanie powiedziane, zamykamy
                log.info("%s: koniec trybu zakupow - zamykam mikrofon", self.nazwa)
                await self.faza_("idle", followup=False)
                asyncio.create_task(self.dzwiek_zamkniecia())
                return
            await self.faza_("idle", followup=True)
            if not dalej:
                self.conv_ts = time.monotonic()  # kontekst zostaje na nastepne wybudzenie
            if self.kolejka:  # 0.1.31: dopowiedzenie zebrane w trakcie - nastepna tura
                # 0.1.50: zebrane przed pierwszym dzwiekiem tej odpowiedzi = zalegle; samo potakniecie przepada
                # (21:08 "Okej." dopisalo kapsulki), tresc idzie z adnotacja, ze nie dotyczy ostatniego pytania
                stare = self.odp_dzwiek_ts is not None and self.kolejka_ts < self.odp_dzwiek_ts
                if stare:
                    dop = self._wez_kolejke()
                else:
                    dop, self.kolejka = self.kolejka, ""
                if dop:
                    log.info("%s: dopowiedzenie jako nastepna tura%s: %s", self.nazwa, " (zalegle)" if stare else "", dop[:120])
                    self.mowi = False
                    self.odp_task = asyncio.create_task(self.odpowiedz(dop, zalegle=stare))
        except asyncio.CancelledError:
            log.info("%s: odpowiedz przerwana", self.nazwa)
            raise
        except Exception as e:  # noqa: BLE001
            log.exception("%s: blad odpowiedzi: %r", self.nazwa, e)
            await self.tekst({"type": "error", "audible": True, "message": str(e)[:200]})
        finally:
            self.mowi = False
            self.koniec_ts = time.monotonic()

    async def agent(self, tekst: str, uz: str) -> dict:
        if tryb_agenta() == "nowy" and "lekki" in self.app:
            # 0.1.31: odpowiedz mowiona w trakcie myslenia (zdanie po zdaniu), zapowiedzi w tej samej kolejce
            mowca = Mowca(self)
            self.mowca = mowca  # 0.1.52
            try:
                mowa = await self.app["lekki"].tura(tekst, uz, self.lekki_hist,
                                                    mowca.zdanie if zapowiedzi_wl() else None, strumien=mowca.dodaj,
                                                    brama=self.brama, zakupy=self.zakupy)
                await mowca.koniec()
                if self.zakupy.pop("zmiana", False):  # 0.1.46: okno mikrofonu po odpowiedzi - dlugie w trybie zakupow
                    ms = ZAKUPY_FOLLOW_MS if self.zakupy.get("aktywny") else FOLLOW_MS
                    await self.tekst({"type": "hello", "follow_up_ms": ms})
                    log.info("%s: tryb zakupow %s - okno mikrofonu %d ms", self.nazwa,
                             "wlaczony" if self.zakupy.get("aktywny") else "wylaczony", ms)
            except BaseException:
                mowca.anuluj()
                raise
            return {"response": {"speech": {"plain": {"speech": mowa}}}, "continue_conversation": True,
                    "powiedziane": mowca.cos}
        return await self.app["ha"].rozmowa(tekst, self.conv_id, None)

    async def dzwiek_zamkniecia(self):
        """0.1.32: slyszalny znak, ze mikrofon sie zamknal (koniec okna rozmowy albo [cisza])."""
        if self.mowi or not dzwiek_zamkniecia_wl():
            return
        try:
            await self.audio(TON_ZAMKNIECIA)
            log.info("%s: dzwiek zamkniecia mikrofonu", self.nazwa)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: dzwiek zamkniecia: %r", self.nazwa, e)

    async def zapowiedz(self, tekst: str):
        """0.1.24 debug: krotkie slowo, gdy lekki Krzeslaw uruchamia specjaliste."""
        try:
            self.krz_tekst = tekst
            await self.synteza(tekst, time.monotonic())
        except Exception as e:  # noqa: BLE001
            log.warning("%s: zapowiedz: %r", self.nazwa, e)

    async def synteza(self, tekst: str, t1: float):
        url = f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE}/stream?output_format=pcm_24000"
        # 0.1.23: te same ustawienia glosu co odprawy (tts_elevenlabs.py) - wczesniej szly domyslne glosu,
        # stad monotonnie; nadpisanie bez wdrozenia: krzeslaw_config.json -> rozmowa_voice_settings
        body = {"text": tekst, "model_id": TTS_MODEL, "language_code": "pl", "voice_settings": ustawienia_glosu()}
        pierwszy = True
        db = wzmocnienie_db()
        reszta = b""
        wpis = [tekst, None, None]  # 0.1.52
        self.mowa_log.append(wpis)
        async with self.app["http"].post(url, json=body, headers={"xi-api-key": EL_KEY}) as r:
            if r.status != 200:
                raise RuntimeError(f"TTS {r.status}: {(await r.text())[:200]}")
            async for kawalek in r.content.iter_chunked(4800):
                dane = reszta + kawalek
                n = len(dane) // 2 * 2
                reszta = dane[n:]
                if not n:
                    continue
                if pierwszy:
                    pierwszy = False
                    if self.odp_dzwiek_ts is None:
                        self.odp_dzwiek_ts = time.monotonic()  # 0.1.50
                    wpis[1] = max(self.gra_do, time.monotonic())  # 0.1.52: kiedy to zdanie zacznie grac
                    self.mowi = True
                    self.przycisz_do, self.g_akt = 0.0, 1.0
                    await self.faza_("replying")
                    log.info("%s: pierwszy dzwiek po %.2f s od agenta", self.nazwa, time.monotonic() - t1)
                await self.audio(wzmocnij(dane[:n], db))
        if wpis[1] is not None:
            wpis[2] = self.gra_do  # 0.1.52: kiedy skonczy grac
        log.info("%s: mowie do +%.1f s: %s", self.nazwa, max(0.0, self.gra_do - time.monotonic()), tekst)

    async def klip_wybudzenia(self):
        if not KLIPY:
            return
        import random

        k = random.randrange(len(KLIPY))
        if k == self.ostatni_klip and len(KLIPY) > 1:
            k = (k + 1) % len(KLIPY)
        self.ostatni_klip = k
        self.po_klipie = True
        pcm = wzmocnij(KLIPY[k], wzmocnienie_db() - KLIP_BAZA_DB)
        # 2026-12-20: mikrofon NIE jest wycinany w trakcie klipu (ludzie mowia od razu po slowie
        # wybudzenia); echo klipu tlumi AEC XVF3800, a tekst klipu wycina usun_klip().
        await self.audio(pcm)

    async def przerwij(self, seq=None, nowa_sesja: bool = False):
        # 0.1.11: przerwanie z urzadzenia (wejscie w slowo) NIE kasuje pilnowania partiala -
        # to wlasnie wypowiedz uzytkownika, na ktora trzeba odpowiedziec. Kasujemy tylko przy
        # nowym wybudzeniu / rozlaczeniu.
        if nowa_sesja:
            self.anuluj_pilnowanie()
            self.anuluj_odpal()
            self.segment = self.zebrane = self.kolejka = ""
            self.segment_ts = 0.0
            self.po_klipie = False
        if self.odp_task and not self.odp_task.done():
            self.odp_task.cancel()
            self._notuj_przerwanie()  # 0.1.52 (przed wyzerowaniem gra_do)
        self.gra_do = 0.0
        if seq is not None:
            await self.tekst({"type": "interrupt_ack", "seq": seq})


async def ws_urzadzenia(request: web.Request):
    if TOKEN and request.query.get("token") != TOKEN and request.headers.get("Authorization") != f"Bearer {TOKEN}":
        raise web.HTTPUnauthorized()
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=0)
    await ws.prepare(request)
    nazwa = request.remote or "urzadzenie"
    u = Urzadzenie(ws, request.app, nazwa)
    log.info("%s: polaczono", nazwa)
    try:
        async for m in ws:
            if m.type == aiohttp.WSMsgType.BINARY:
                await u.stt_wyslij(m.data)
                continue
            if m.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                d = json.loads(m.data)
            except ValueError:
                continue
            typ = d.get("type")
            if typ == "start":
                await u.tekst(
                    {
                        "type": "hello",
                        "follow_up_ms": FOLLOW_MS,
                        "follow_up_open_delay_ms": 300,
                        "wake_open_delay_ms": 0,
                        "playback_prebuffer_ms": 150,
                    }
                )
            elif typ == "wake":
                await u.przerwij(nowa_sesja=True)
                u.po_wybudzeniu = True
                u.odcisk_ref, u.seg_od = None, None  # 0.1.34: nowy wywolujacy - nowy wzorzec glosu
                u.cisze = 0
                if u.stt is None or u.stt.closed:
                    u.bufor = []
                asyncio.create_task(u.stt_otworz())
                asyncio.create_task(u.klip_wybudzenia())
                await u.tekst({"type": "ack"})
            elif typ == "interrupt":
                log.info("%s: urzadzenie: interrupt (%s)", nazwa, d.get("reason", "?"))
                await u.przerwij(d.get("seq"))
            elif typ == "flush":
                log.info("%s: urzadzenie: flush", nazwa)
                asyncio.create_task(u.dzwiek_zamkniecia())
    finally:
        await u.przerwij(nowa_sesja=True)
        await u.stt_zamknij()
        log.info("%s: rozlaczono", nazwa)
    return ws


def _najglosniej_db(pcm: bytes, okno_s: float) -> float:
    """0.1.36: RMS najglosniejszego okna (dBFS) - glos przy urzadzeniu vs daleki/cichy dzwiek."""
    import numpy as np

    a = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32)
    n = int(MIC_RATE * okno_s)
    if a.size == 0:
        return -120.0
    if a.size <= n:
        e = float(np.mean(a * a))
    else:
        c = np.concatenate(([0.0], np.cumsum(a.astype(np.float64) ** 2)))
        e = float(np.max(c[n:] - c[:-n]) / n)
    return 10 * np.log10(e / 32768.0**2) if e > 0 else -120.0


def wczytaj_odcisk_krz():
    """0.1.35: wzorzec glosu Krzeslawa nauczony z echa w mikrofonie (plik przezywa restart)."""
    try:
        import numpy as np

        sciezka = PLIK_KRZ if os.path.exists(PLIK_KRZ) else PLIK_KRZ_ZIARNO
        with open(sciezka, encoding="utf-8") as f:
            v = np.array(json.load(f)["wektor"], dtype=np.float32)
        n = float(np.linalg.norm(v))
        return v / n if v.size == 512 and n > 0 else None
    except (OSError, ValueError, KeyError):
        return None


def zapisz_odcisk_krz(v):
    try:
        os.makedirs(os.path.dirname(PLIK_KRZ), exist_ok=True)
        tmp = PLIK_KRZ + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"zrodlo": "echo z mikrofonu ReSpeakera (uczone na biezaco)",
                       "zapis": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "wektor": [round(float(x), 5) for x in v]}, f)
        os.replace(tmp, PLIK_KRZ)
    except OSError as e:
        log.warning("Zapis wzorca Krzeslawa: %r", e)


def odcisk_krzeslawa(od):
    """0.1.34: wzorzec glosu Krzeslawa z zachet wybudzenia (PCM 24 kHz -> 16 kHz), do odsiewania echa."""
    import numpy as np

    a = np.frombuffer(b"".join(KLIPY[:12]), dtype=np.int16).astype(np.float32)
    x = np.interp(np.arange(0, len(a), 1.5), np.arange(len(a)), a).astype(np.int16)
    return od.wektor(x.tobytes(), 16000)


async def zaladuj_klipy():
    import glob

    pliki = sorted(glob.glob(KLIPY_GLOB))
    for f in pliki:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-i", f, "-ac", "1", "-ar", "24000", "-f", "s16le", "-",
            stdout=asyncio.subprocess.PIPE,
        )
        pcm, _ = await proc.communicate()
        if pcm:
            KLIPY.append(pcm)
            KLIPY_PLIKI.append(f)
    log.info("Klipy wybudzenia: %d z %d plikow (%s)", len(KLIPY), len(pliki), KLIPY_GLOB)


NAGRANIA_DIR = "/share/krzeslaw_rozmowa"


def zapisz_nagranie(pcm: bytes, tekst: str, od: float | None = None):
    if len(pcm) < 16000:
        return
    try:
        import glob
        import wave

        os.makedirs(NAGRANIA_DIR, exist_ok=True)
        nazwa = time.strftime("%Y%m%d_%H%M%S", time.localtime(od or time.time()))
        with wave.open(f"{NAGRANIA_DIR}/{nazwa}.wav", "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(MIC_RATE)
            w.writeframes(pcm)
        with open(f"{NAGRANIA_DIR}/{nazwa}.txt", "w") as f:
            f.write(tekst)
        stare = sorted(glob.glob(f"{NAGRANIA_DIR}/*.wav"))[:-60]
        for x in stare:
            for e in (x, x[:-4] + ".txt"):
                try:
                    os.remove(e)
                except OSError:
                    pass
    except Exception as e:  # noqa: BLE001
        log.warning("Zapis nagrania: %r", e)


KLIPY_PLIKI: list[str] = []
KLIPY_TEKSTY: list[str] = []  # znormalizowane teksty zachet (do wyciecia z transkrypcji)
KLIPY_CACHE = "/data/klipy_teksty.json"


def _dopasuj(tekst: str, segment: str):
    """0.1.43: (to ten sam segment, ew. poprawiony przez STT; nowe slowa dopowiedziane na koncu)."""
    import difflib

    nw, bw = _norm(tekst).split(), _norm(segment).split()
    if not nw or not bw:
        return False, ""
    bl = [m for m in difflib.SequenceMatcher(None, nw, bw, autojunk=False).get_matching_blocks() if m.size]
    if not bl or sum(m.size for m in bl) / len(bw) < 0.75:
        return False, ""
    o = bl[-1]
    ile = (len(nw) - (o.a + o.size)) - (len(bw) - (o.b + o.size))
    if ile <= 0:
        return True, ""
    slowa = [t for t in tekst.split() if _norm(t)]
    return True, " ".join(slowa[-ile:]).lstrip(" ,.!?-")


def _podobne(a: list, b: list) -> float:
    import difflib

    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b else 0.0


def _norm(t: str) -> str:
    t = t.lower()
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def usun_klip(tekst: str) -> str:
    n = _norm(tekst)
    for k in sorted(KLIPY_TEKSTY, key=len, reverse=True):
        if k and (n == k or n.startswith(k + " ")):
            # usun z oryginalu tyle slow, ile ma zacheta
            slowa = len(k.split())
            czesci = tekst.split()
            return " ".join(czesci[slowa:]).lstrip(" ,.!?-")
    return tekst


async def transkrybuj_klipy(app: web.Application):
    global KLIPY_TEKSTY
    cache = {}
    try:
        with open(KLIPY_CACHE) as f:
            cache = json.load(f)
    except Exception:  # noqa: BLE001
        pass
    zmiana = False
    for plik in KLIPY_PLIKI:
        if plik in cache:
            continue
        try:
            dane = aiohttp.FormData()
            dane.add_field("model_id", "scribe_v1")
            dane.add_field("language_code", "pl")
            with open(plik, "rb") as f:
                dane.add_field("file", f.read(), filename=os.path.basename(plik))
            async with app["http"].post(
                "https://api.elevenlabs.io/v1/speech-to-text", data=dane, headers={"xi-api-key": EL_KEY}
            ) as r:
                j = await r.json(content_type=None)
            cache[plik] = (j.get("text") or "").strip()
            zmiana = True
        except Exception as e:  # noqa: BLE001
            log.warning("Transkrypcja klipu %s: %r", plik, e)
    if zmiana:
        try:
            with open(KLIPY_CACHE, "w") as f:
                json.dump(cache, f, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            pass
    KLIPY_TEKSTY = sorted({_norm(cache.get(p, "")) for p in KLIPY_PLIKI if cache.get(p)})
    log.info("Teksty zachet: %d (np. %s)", len(KLIPY_TEKSTY), "; ".join(KLIPY_TEKSTY[:4]))


def klucz_z_ha() -> str:
    """Klucz z integracji ElevenLabs w HA (ten sam, ktorym dziala glos Krzeslawa) - bez przepisywania przez ludzi."""
    try:
        with open("/homeassistant/.storage/core.config_entries", encoding="utf-8") as f:
            d = json.load(f)
        for e in d["data"]["entries"]:
            if e.get("domain") == "elevenlabs":
                return (e.get("data") or {}).get("api_key", "") or ""
    except Exception as e:  # noqa: BLE001
        log.warning("Klucz z HA: %r", e)
    return ""


async def test_stt(app: web.Application, klucz: str) -> str:
    url = (
        f"wss://api.elevenlabs.io/v1/speech-to-text/realtime?model_id={STT_MODEL}"
        "&audio_format=pcm_16000&language_code=pl&commit_strategy=vad"
    )
    try:
        ws = await app["http"].ws_connect(url, headers={"xi-api-key": klucz})
        m = await asyncio.wait_for(ws.receive(), 5)
        await ws.close()
        return str(m.data)[:160]
    except Exception as e:  # noqa: BLE001
        return repr(e)


async def test_stt_v3(app: web.Application):
    """0.1.43: czy konto przyjmuje model v3 z przewidywaniem konca tury (wynik tylko w logu)."""
    m = stt_model()
    if not m.startswith("scribe_v3"):
        log.info("STT: model %s (v3 wylaczony w konfiguracji)", m)
        return
    url = (f"wss://api.elevenlabs.io/v1/speech-to-text/realtime?model_id={m}&audio_format=pcm_{MIC_RATE}"
           f"&language_code=pl&vad_silence_threshold_secs={STT_SILENCE}&commit_strategy=turn_prediction"
           f"&eager_end_of_turn_threshold={STT_WCZESNY_P}")
    try:
        async with app["http"].ws_connect(url, headers={"xi-api-key": EL_KEY}, timeout=10) as ws:
            msg = await ws.receive(timeout=10)
            log.info("STT %s: %s", m, str(msg.data)[:160])
    except Exception as e:  # noqa: BLE001
        log.warning("STT %s: test nieudany: %r", m, e)


async def autotest(app: web.Application):
    global EL_KEY
    try:
        await app["ha"].komenda({"type": "ping"}, timeout=10)
        log.info("Autotest HA: OK (token %d zn.)", len(HA_TOKEN))
    except Exception as e:  # noqa: BLE001
        log.error("Autotest HA: %r", e)
    kandydaci = [("opcja dodatku", EL_KEY), ("integracja ElevenLabs w HA", klucz_z_ha())]
    for nazwa, k in kandydaci:
        if not k:
            log.info("Klucz (%s): brak", nazwa)
            continue
        wynik = await test_stt(app, k)
        log.info("Klucz (%s, ...%s): STT -> %s", nazwa, k[-4:], wynik)
        if "session_started" in wynik:
            EL_KEY = k
            log.info("Uzywam klucza: %s", nazwa)
            await test_stt_v3(app)
            return
    log.error("Zaden klucz ElevenLabs nie przechodzi STT - rozmowa ciagla nie zadziala")


async def start(app: web.Application):
    app["http"] = aiohttp.ClientSession()
    app["ha"] = HA(app["http"])
    try:
        app["lekki"] = Lekki(app, LEKKI_MODEL)
    except Exception as e:  # noqa: BLE001
        log.error("Lekki Krzeslaw nie wystartowal: %r", e)
    await zaladuj_klipy()
    try:
        app["odcisk"] = await asyncio.to_thread(Odcisk)
        if app["odcisk"].dziala and KLIPY:
            app["odcisk_krz"] = wczytaj_odcisk_krz()
            if app["odcisk_krz"] is not None:
                log.info("Odcisk glosu Krzeslawa: z echa w mikrofonie (%s)", PLIK_KRZ)
            else:
                app["odcisk_krz"] = await asyncio.to_thread(odcisk_krzeslawa, app["odcisk"])
                log.info("Odcisk glosu Krzeslawa z %d zachet: %s", len(KLIPY), "gotowy" if app["odcisk_krz"] is not None else "brak")
    except Exception as e:  # noqa: BLE001
        log.error("Odcisk glosu nie wystartowal: %r", e)

    async def po_starcie():
        await autotest(app)
        await transkrybuj_klipy(app)

    asyncio.create_task(po_starcie())
    if PODGLAD_WL:
        Podglad(app).start()


# --- 0.1.41: podglad na zywo w HA (sensor.krzeslaw_slyszy) - co Krzeslaw slyszy i co z tym robi ---
PODGLAD_WL = bool(O.get("podglad_ha", True))
PODGLAD_ENCJA = "sensor.krzeslaw_slyszy"
_PODGLAD_WZORY = [  # (fragment komunikatu w logu, znacznik w historii)
    ("STT> ", None),
    ("uslyszane: ", "✔ do Krzesława"),
    ("dopowiedzenie do kolejki: ", "✔ dopowiedzenie"),
    ("inny glos", "✖ inny głos"),
    ("echo", "✖ echo"),
    ("odcisk glosu ustawiony", "★ wzorzec głosu"),
    ("wejscie w slowo", "✋ przerwanie"),
    ("pytanie w trakcie mowy", "✋ pytanie w trakcie"),
    ("mowie do ", "🔊 Krzesław"),
    ("porzucam szykowana", "↺ mówisz dalej"),
    ("koniec wypowiedzi: ", "⏱ ocena końca"),
    ("brama: ", "⏱ koniec tury"),
    ("nie do mnie", "· nie do mnie"),
    ("koniec rozmowy na zyczenie", "■ koniec na życzenie"),
    ("wyciety tekst zachety", "· zachęta"),
    ("dzwiek zamkniecia mikrofonu", "■ mikrofon zamknięty"),
    ("STT otwarte", "● mikrofon otwarty"),
]


def _godz_pl() -> str:
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Europe/Warsaw")).strftime("%H:%M:%S")
    except Exception:  # noqa: BLE001
        return time.strftime("%H:%M:%S")


class Podglad(logging.Handler):
    """Lapie komunikaty loggera krzeslaw i co najwyzej 4 razy na sekunde wystawia je w HA jako sensor."""

    def __init__(self, app):
        super().__init__(logging.INFO)
        self.app, self.tekst, self.faza, self.hist = app, "", "cisza", []
        self.rozmowa = None  # 0.1.48: binary_sensor.krzeslaw_rozmowa (kolejka TTS czeka, gdy trwa rozmowa)
        self.zmiana = asyncio.Event()
        self.petla = None

    def start(self):
        self.petla = asyncio.get_running_loop()
        logging.getLogger("krzeslaw").addHandler(self)
        asyncio.create_task(self._wysylaj())

    def emit(self, rec):
        try:
            m = rec.getMessage()
        except Exception:  # noqa: BLE001
            return
        if ": " not in m:
            return
        roz = True if "STT otwarte" in m else False if ("STT zamkniete" in m or "dzwiek zamkniecia" in m) else None
        if roz is not None and roz != self.rozmowa and self.petla is not None:
            self.rozmowa = roz
            self.petla.call_soon_threadsafe(lambda: asyncio.ensure_future(self._rozmowa(roz)))
        for wzor, znak in _PODGLAD_WZORY:
            if wzor in m:
                reszta = m.split(wzor, 1)[1] if wzor.endswith(" ") else m.split(": ", 1)[1]
                if znak is None:
                    self.tekst, self.faza = reszta[-250:], "słyszę"
                else:
                    if "mikrofon" in znak:
                        self.faza = "słucham" if "otwarty" in znak else "cisza"
                    elif znak.startswith("🔊"):
                        self.faza, reszta = "Krzesław mówi", reszta.split(": ", 1)[-1]
                    self.hist = (self.hist + [f"{_godz_pl()} {znak}: {reszta[:160]}"])[-14:]
                if self.petla is not None:
                    self.petla.call_soon_threadsafe(self.zmiana.set)
                return

    async def _rozmowa(self, wl: bool):
        url = "http://supervisor/core/api/states/binary_sensor.krzeslaw_rozmowa"
        h = {"Authorization": f"Bearer {HA_TOKEN}", "content-type": "application/json"}
        dane = {"state": "on" if wl else "off",
                "attributes": {"friendly_name": "Krzesław — rozmowa trwa", "icon": "mdi:account-voice"}}
        try:
            async with self.app["http"].post(url, json=dane, headers=h, timeout=5) as r:
                await r.read()
        except Exception:  # noqa: BLE001
            pass

    async def _wysylaj(self):
        url = f"http://supervisor/core/api/states/{PODGLAD_ENCJA}"
        h = {"Authorization": f"Bearer {HA_TOKEN}", "content-type": "application/json"}
        while True:
            await self.zmiana.wait()
            self.zmiana.clear()
            dane = {"state": (self.tekst or "-")[:250],
                    "attributes": {"friendly_name": "Krzesław słyszy", "icon": "mdi:ear-hearing", "faza": self.faza,
                                   "historia": "\n".join(reversed(self.hist))}}
            try:
                async with self.app["http"].post(url, json=dane, headers=h, timeout=5) as r:
                    await r.read()
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(0.25)


async def stop(app: web.Application):
    await app["http"].close()


async def test_lekki(request: web.Request):
    """0.1.25 debug: GET /lekki?q=... - tura lekkiego Krzeslawa na sucho (akcje tylko symulowane, bez glosu)."""
    q = request.query.get("q", "")
    if not q or "lekki" not in request.app:
        return web.json_response({"blad": "brak q albo lekkiego Krzeslawa"}, status=400)
    zap: list[str] = []

    async def mow(t):
        zap.append(t)

    t0 = time.monotonic()
    zak, hist = None, []
    if request.query.get("zakupy"):  # 0.1.46: rozmowa zakupowa na sucho, stan trzymany miedzy wywolaniami
        if request.query.get("reset") or "lekki_test" not in request.app:
            request.app["lekki_test"] = {"zakupy": {}, "hist": []}
        zak, hist = request.app["lekki_test"]["zakupy"], request.app["lekki_test"]["hist"]
    try:
        odp = await request.app["lekki"].tura(PREFIKS_STT + q, q, hist, mow, sym=True, zakupy=zak)
    except Exception as e:  # noqa: BLE001
        return web.json_response({"blad": repr(e)[:300]}, status=500)
    return web.json_response({"q": q, "zapowiedzi": zap, "odpowiedz": odp, "akcje_symulowane": request.app["lekki"].sym_akcje,
                              "zakupy": {k: v for k, v in (zak or {}).items() if k != "kontekst"},
                              "czas_s": round(time.monotonic() - t0, 2)})


def main():
    if not EL_KEY:
        log.error("Brak elevenlabs_api_key w konfiguracji dodatku")
    app = web.Application()
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    app.router.add_get("/", ws_urzadzenia)
    app.router.add_get("/ws", ws_urzadzenia)
    app.router.add_get("/lekki", test_lekki)
    web.run_app(app, port=PORT, access_log=None)


if __name__ == "__main__":
    main()
