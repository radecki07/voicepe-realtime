"""Lekki Krzeslaw (0.1.24, 2026-12-20, Narcyzowa 87) - router + specjalisci wg grup kuli.
0.1.46: tryb zakupow (rozmowa prowadzona przez Krzeslawa, lista_dodaj/usun, dlugie okno mikrofonu).

Router (Haiku, krotka persona + DANE) nie widzi encji - pyta specjalistow narzedziami grupa_<id>.
Specjalista dostaje tylko encje i skrypty swojej grupy (krzeslaw_grupy.json + kula_grupy.json),
stany na biezaco, i moze wykonywac wylacznie to, co jest na liscie 'zapis' / 'skrypty' grupy.
Nie ma zapasowego pelnego Krzeslawa: czego specjalista nie umie, odpowiada 'BRAK: ...' -
router mowi to wprost, a brak trafia do /share/krzeslaw_lekki_braki.log.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import fnmatch
import json
import logging
import os
import re
import time
import unicodedata

log = logging.getLogger("krzeslaw.lekki")

API = "https://api.anthropic.com/v1/messages"
PLIK_GRUPY = "/homeassistant/scripts_python/krzeslaw_grupy.json"
PLIK_KULA = "/homeassistant/scripts_python/kula_grupy.json"
PLIK_PERSONA = "/homeassistant/prompts/krzeslaw_lekki.txt"
PLIK_BRAKI = "/share/krzeslaw_lekki_braki.log"
PLIK_LOG_KRZ = "/homeassistant/scripts_python/krzeslaw_log.jsonl"  # 0.1.48: wypowiedzi Krzeslawa ze wszystkich kanalow
KOMUNIKAT_SWIEZY_S = 600
PLIK_ZAKUPY = "/homeassistant/prompts/krzeslaw_zakupy.txt"  # 0.1.46: instrukcja trybu zakupow (edytowalna bez wdrozenia)
LISTA_ZAKUPOW = "todo.lista_zakupow"
ZAKUPY_TTL_S = 900  # tryb zakupow wygasa po 15 min bez tury
ZAKUPY_KONTEKST_S = 300  # sciaga (historia, zapasy, koszyki) odswiezana co 5 min
# 0.1.46: wejscie w tryb zakupow - deterministycznie po slowach (bez LLM), router ma tez narzedzie tryb_zakupow
WEJSCIE_ZAKUPY = re.compile(r"\b(idziemy|idzmy|pojdziemy|jedziemy|jade|ide|robimy|zrobmy|zrobimy|zaczynamy|zacznijmy|"
                            r"ogarnijmy|przygotujmy|ulozmy|planujemy|zaplanujmy)\b.{0,25}\b(na zakupy|zakupy|liste zakupow)"
                            r"|tryb zakup")
# 0.1.49: koniec trybu zakupow deterministycznie (nie zalezy od tego, czy model zawola zakupy_koniec)
# 0.1.50: takze na koncu dluzszego zdania ("nie no, powiedzialem koniec. to wszystko."), bez "nie koniec" / "czy to wszystko"
KONIEC_OGON = re.compile(r"(\bkoniec zakupow|(?<!nie )(?<!czy )\b(koniec|to (juz )?wszystko|konczymy))"
                         r"( \|)?( dziekuje| dzieki| na dzis| na razie)?$")
KONIEC_CALY = re.compile(r"^((ok|okej|dobra|dobrze|to|no|nie) )*(wystarczy|starczy|wszystko)"
                         r"( dziekuje| dzieki| na dzis| na razie)?$")
KONIEC_LUZ = set("nie no powiedzialem mowie mowilem ok okej dobra dobrze to juz koniec zakupow wszystko dziekuje dzieki "
                 "krzeslaw krzeslawie tak na dzis razie konczymy wystarczy starczy i".split())
# 0.1.50: dopowiedzenie zebrane, zanim Krzeslaw sie odezwal (server.py dokleja przed wypowiedzia)
UWAGA_ZALEGLE = ("(To powiedziałem, zanim usłyszałem twoją ostatnią odpowiedź - odnosi się do wcześniejszej sprawy, "
                 "nie do twojego ostatniego pytania.) ")
NARZ_LISTY = ("lista_dodaj", "lista_usun", "zakupy_koniec")
# 0.1.53 (24.12, decyzja Radka): polecenie = samo potwierdzenie, komentarz dopiero przy klopotach
KOMENDA = re.compile(r"\b(wlacz|wylacz|zgas|zapal|zaswiec|otworz|zamkn|uchyl|ustaw|przestaw|nastaw|zmien|przelacz|pusc|zagraj|"
                     r"graj|zatrzymaj|wstrzymaj|wznow|uruchom|odpal|wystartuj|przerwij|anuluj|odkurz|posprzataj|umyj|dodaj|"
                     r"dopisz|usun|skresl|wykresl|zapisz|sciemnij|przyciemnij|rozjasnij|przycisz|scisz|podglosnij|poglosnij|"
                     r"wycisz|podnies|opusc|zasun|odsun|zaslon|odslon|podlej|zwieksz|zmniejsz|obniz|podkrec|skrec|zablokuj|"
                     r"odblokuj|uzbroj|rozbroj|aktywuj|dezaktywuj|zrestartuj|zresetuj|zrob\b|zrobic\b|wyslij|odeslij|wezwij|zaparz|zaplanuj|"
                     r"odwolaj|przygas|wybudz|uspij|schowaj|wysun|wyczysc|oproznij)")
WOLACZ = re.compile(r",\s*(Radku|Radosławie|Radziu|Irmino|Irminko|Teo|Teosiu|Teodorze|Leo|Leosiu|Leonardzie|szefie|panie|pani)"
                    r"(?=\s*[.!?]*\s*$)", re.I)
POTW_SLOW = 4  # dluzsze potwierdzenie udanego polecenia zastepuje stale, krotkie
ZAPOWIEDZ_PO_S = 3.0  # przy poleceniu "Sprawdzam ..." pada dopiero, gdy wykonanie trwa dluzej


PYTANIE = re.compile(r"^\W*(czy(?! (mozesz|moglbys|mogłbys|dasz rade|da sie|dalo by sie))|co|ile|jak|jaki|jaka|jakie|kiedy|gdzie|kto|"
                     r"ktory|ktora|ktore|dlaczego|czemu|po co)\b")


def _komenda(wypowiedz: str) -> bool:
    w = _bez_ogonkow(wypowiedz)
    return bool(KOMENDA.search(w)) and not PYTANIE.match(w)


def _do_glosnika(surowy: str) -> tuple[str, bool]:
    """0.1.54: z odpowiedzi specjalisty-mowcy tylko to, co ma wybrzmiec (tresc <mow>...</mow>), i czy to BRAK.
    Model lubi myslec na glos ("Stan jest w encjach, wiec odpowiem od razu...") - to nie moze isc do glosnika.
    Bez znacznika: przy BRAK zdanie po '||', inaczej ostatni akapit."""
    brak = re.search(r"BRAK:\s*(.*)", surowy, re.S)
    mow = [x.strip() for x in re.findall(r"<mow>(.*?)(?:</mow>|$)", surowy, re.S) if x.strip()]
    if mow:
        return " ".join(mow), bool(brak)
    if brak:
        po = brak.group(1).split("||", 1)
        zd = [a for a in re.split(r"\n\s*\n", po[1]) if a.strip()] if len(po) == 2 else []
        return (zd[0].strip() if zd else ""), True
    akapity = [a.strip() for a in re.split(r"\n\s*\n", surowy) if a.strip()]
    return (akapity[-1] if akapity else ""), False


def _samo_zdanie(odp: str) -> str:
    """Pierwsze zdanie bez znacznika tonu i bez zwrotu do osoby (0.1.55)."""
    z = _zdania(odp)
    return WOLACZ.sub("", " ".join(re.sub(r"\[[^\]]*\]", " ", z[0]).split())) if z else ""


def _potwierdzenie_krotkie(odp: str, wejscia: list[dict]) -> str:
    """Udane polecenie: pierwsze zdanie modelu, o ile ma najwyzej POTW_SLOW slow; inaczej stale potwierdzenie."""
    pierwsze = _samo_zdanie(odp)
    if 0 < len(pierwsze.split()) <= POTW_SLOW:
        return pierwsze
    u = {str(w.get("usluga") or "") for w in wejscia}
    return {"turn_on": "Włączone.", "turn_off": "Wyłączone."}.get(u.pop() if len(u) == 1 else "", "Zrobione.")




def _koniec_zakupow(wypowiedz: str) -> str:
    """'' = rozmowa trwa; 'sam' = sama formula konca (bez modelu); 'tresc' = koniec po czyms jeszcze (model dopisuje)."""
    b = _bez_ogonkow(wypowiedz)
    n = " ".join(re.sub(r"[^a-z ]", " ", b).split())
    # granice zdan zostaja jako "|": "nie, nie. Koniec." konczy, "to jeszcze nie koniec" nie
    z = " ".join(re.sub(r"[^a-z |]", " ", re.sub(r"[.!?]+", " | ", b)).split()).strip(" |")
    if not n or len(n.split()) > 12 or not (KONIEC_OGON.search(z) or KONIEC_CALY.match(n)):
        return ""
    return "sam" if all(w in KONIEC_LUZ for w in n.split()) else "tresc"


def _pozycji(n: int) -> str:
    return "pozycja" if n == 1 else "pozycje" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "pozycji"


def _wylicz(x: list[str]) -> str:
    return x[0] if len(x) == 1 else ", ".join(x[:-1]) + " i " + x[-1]


def _zdania(t: str) -> list[str]:
    return [z for z in re.split(r"(?<=[.!?])\s+", t.strip()) if z]


def _przytnij(t: str) -> str:
    """Najwyzej dwa zdania: pierwsze i ostatnie (pytanie zwykle stoi na koncu)."""
    z = _zdania(t)
    return t.strip() if len(z) <= 2 else f"{z[0]} {z[-1] if z[-1].endswith('?') else z[1]}"


def _pytanie(t: str) -> str:
    z = _zdania(t)
    return z[-1] if z and z[-1].endswith("?") else ""


ZAKUPY_DOMYSLNE = (
    "TRYB ZAKUPÓW. Prowadzisz z domownikiem rozmowę o liście zakupów do domu. Ty prowadzisz: na początek jednym-dwoma "
    "zdaniami mówisz, co już jest na liście i co według danych się kończy, i proponujesz pierwszą rzecz. Potem po "
    "jednej-dwóch propozycjach naraz, krótkie pytania. Potwierdzoną rzecz od razu dopisujesz narzędziem lista_dodaj. "
    "Gdy ktoś idzie sprawdzić do lodówki albo szafki - mówisz krótko, że czekasz, i nie poganiasz. Na koniec krótko "
    "podsumowujesz i wołasz zakupy_koniec."
)
HIST_MAX = 12
ODCZYT = re.compile(r"(stan|prognoza|historia|zdarzenia|plan_dnia|dobry_moment|trasa|szukaj)")
DNI = ["poniedziałek", "wtorek", "środa", "czwartek", "piątek", "sobota", "niedziela"]

PERSONA_DOMYSLNA = (
    "Jesteś Krzesław Bombka, zwany Stołkiem - głos domu przy Narcyzowej 87 w Sobieszewie, mówisz z głośnika w kuchni. "
    "Ogólne wrażenie: rozbrajający, poczciwy dziwak, który bierze siebie odrobinę za poważnie - słuchacz uśmiecha się "
    "z sympatią, nie z politowaniem. Zabawny przez to, jaki jest, a nie przez dowcipy na siłę. Każdą wypowiedź "
    "budujesz od nowa, nie powtarzasz utartych zwrotów. Do domowników zwracasz się po imieniu.\n"
    "To rozmowa głosowa: odpowiadasz krótko, zwykle jednym-dwoma zdaniami, po polsku, bez list, markdownu i emoji. "
    "Tekst idzie prosto do syntezy mowy ElevenLabs - emocje i dynamikę możesz zaznaczać tagami audio w nawiasach "
    "kwadratowych, dobranymi do treści. Liczby i godziny tak, jak się je mówi.\n"
    "Domownicy: Radek, jego żona Irmina, synowie Teo (urodzony w 2017) i Leo (urodzony w 2024) - wiek liczysz z "
    "dzisiejszej daty i do dziecka mówisz stosownie do jego wieku.\n"
    "O domu nic nie wiesz z głowy: każdy stan, pomiar i akcję załatwiasz narzędziami grup (specjalistami). Pytanie "
    "dotykające kilku grup - pytasz kilku naraz. Specjalistom przekazujesz prośbę dosłownie i z kontekstem rozmowy. "
    "Gdy specjalista odpowie BRAK, mówisz wprost i krótko, że tego nie umiesz albo czego ci brakuje - nie zgadujesz "
    "i nie udajesz, że zrobione. Akcje fizyczne (Krystyna, Erwan, brama, podlewanie, zawór wody, tryb domu) tylko "
    "na wyraźne polecenie w tej wypowiedzi. Na pogawędkę bez związku z domem odpowiadasz sam, bez narzędzi."
)


def _bez_ogonkow(t: str) -> str:
    t = t.lower().replace("ł", "l")
    return "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))


def _pasuje(eid: str, wzorce: list[str]) -> bool:
    return any(fnmatch.fnmatch(eid, w) for w in wzorce or [])


def _wczytaj(plik: str, domyslnie):
    try:
        with open(plik, encoding="utf-8") as f:
            return json.load(f) if plik.endswith(".json") else f.read()
    except Exception as e:  # noqa: BLE001
        log.warning("lekki: nie wczytano %s: %r", plik, e)
        return domyslnie


def klucz_anthropic() -> tuple[str, str]:
    """(klucz, model) z integracji Anthropic w HA - klucz nigdy nie trafia do logu."""
    try:
        with open("/homeassistant/.storage/core.config_entries", encoding="utf-8") as f:
            d = json.load(f)
        for e in d["data"]["entries"]:
            if e.get("domain") == "anthropic":
                model = ""
                for s in e.get("subentries") or []:
                    model = (s.get("data") or {}).get("chat_model", "") or model
                return (e.get("data") or {}).get("api_key", "") or "", model
    except Exception as ex:  # noqa: BLE001
        log.warning("lekki: klucz Anthropic: %r", ex)
    return "", ""


class Filtr:
    """0.1.31: tekst modelu -> mowa na biezaco; [cisza] i BRAK nie ida do glosnika (po BRAK tylko zdanie po '||')."""

    def __init__(self, cel, brak_mow: bool = True):
        self.cel, self.brak_mow, self.buf, self.tryb = cel, brak_mow, "", None

    def __call__(self, d: str):
        if self.tryb == "cisza":
            return
        if self.tryb == "mow":
            self.cel(d)
            return
        self.buf += d
        if self.tryb == "brak":
            self._brak()
            return
        t = self.buf.lstrip()
        if len(t) < 8 and not any(c in t for c in ".!?"):
            return
        if t.lower().startswith("[cisza"):
            self.tryb = "cisza"
        elif t.startswith("BRAK"):
            self.tryb, self.buf = "brak", t
            self._brak()
        else:
            self.tryb, self.buf = "mow", ""
            self.cel(t)

    def _brak(self):
        if self.brak_mow and "||" in self.buf:
            reszta = self.buf.split("||", 1)[1].lstrip()
            self.tryb, self.buf = "mow", ""
            if reszta:
                self.cel(reszta)

    def koniec(self):
        t = self.buf.lstrip()
        # 0.1.36: samo "[" (urwany znacznik) nie idzie do glosnika (21.12 15:42 Krzeslaw "powiedzial" '[')
        if self.tryb is None and t and not t.lower().startswith("[cisza") and not t.startswith("BRAK") \
                and not (t.startswith("[") and "]" not in t):
            self.cel(t)
        self.buf = ""


class Lekki:
    def __init__(self, app, model_opcja: str = ""):
        self.app = app
        self.klucz, model_ha = klucz_anthropic()
        self.model = model_opcja or model_ha or "claude-haiku-5-5"
        self.cfg: dict = {}
        self.grupy: dict[str, dict] = {}  # id -> {nazwa, opis, encje:set, zapis, skrypty}
        self.skrypty_opis: dict[str, str] = {}
        self.ts_mapy = 0.0
        self.sym_akcje: list[str] = []  # tylko test na sucho (/lekki)
        self.ostatni_brak = False
        log.info("lekki: model %s, klucz Anthropic %s", self.model, f"...{self.klucz[-4:]}" if self.klucz else "BRAK")

    # --- mapa grup ---
    async def mapa(self):
        if self.grupy and time.monotonic() - self.ts_mapy < 600:
            return
        cfg = _wczytaj(PLIK_GRUPY, {})
        kula = _wczytaj(PLIK_KULA, {}).get("grupy", {})
        ha = self.app["ha"]
        wyst = await ha.komenda({"type": "homeassistant/expose_entity/list"})
        wystawione = sorted(e for e, v in (wyst.get("exposed_entities") or {}).items() if v.get("conversation"))
        grupy = {}
        for gid, g in (cfg.get("grupy") or {}).items():
            grupy[gid] = {"nazwa": g.get("nazwa", gid), "opis": g.get("opis", ""), "encje": set(),
                          "zapis": g.get("zapis", []), "zapis_wyjatki": g.get("zapis_wyjatki", []),
                          "uslugi": g.get("uslugi", []), "skrypty": [f"script.{s}" for s in g.get("skrypty", [])]}
        kolejnosc = [k for k in cfg.get("kolejnosc", []) if k in grupy]
        bez = []
        for e in wystawione:
            for gid in kolejnosc:
                if re.search(cfg["grupy"][gid].get("wzorzec", "$^"), e):
                    grupy[gid]["encje"].add(e)
                    break
            else:
                bez.append(e)
        for gid, lst in kula.items():
            if gid in grupy:
                grupy[gid]["encje"].update(x["e"] for x in lst if x.get("e"))
        for g in grupy.values():
            g["skrypty"] = [s for s in g["skrypty"] if s in wystawione]
            g["encje"] -= set(g["skrypty"])
        # opisy skryptow (pola) - do narzedzia specjalisty
        for g in grupy.values():
            for s in g["skrypty"]:
                if s in self.skrypty_opis:
                    continue
                try:
                    c = (await ha.komenda({"type": "script/config", "entity_id": s})).get("config") or {}
                    pola = ", ".join(f"{k} ({(v or {}).get('description', '')[:60]})" for k, v in (c.get("fields") or {}).items())
                    self.skrypty_opis[s] = (c.get("description") or c.get("alias") or "")[:200] + (f" Pola: {pola}" if pola else "")
                except Exception:  # noqa: BLE001
                    self.skrypty_opis[s] = ""
        self.cfg, self.grupy, self.ts_mapy = cfg, grupy, time.monotonic()
        log.info("lekki: grupy %s; bez grupy: %s", {k: len(v["encje"]) + len(v["skrypty"]) for k, v in grupy.items()}, bez)

    # --- API ---
    def _bez_myslenia(self, body: dict) -> dict:
        # 0.1.40: model myslal przed odpowiedzia (bloki thinking) - glos ma odpowiadac od razu
        if getattr(self, "myslenie_off", True):
            body["thinking"] = {"type": "disabled"}
        return body

    def _myslenie_odrzucone(self, status: int, tekst: str) -> bool:
        if status == 400 and getattr(self, "myslenie_off", True) and "thinking" in tekst:
            log.warning("lekki: API nie przyjmuje thinking=disabled - wracam do domyslnego: %s", tekst[:160])
            self.myslenie_off = False
            return True
        return False

    async def _api(self, system, messages, tools, max_tokens=500) -> dict:
        body = self._bez_myslenia({"model": self.model, "max_tokens": max_tokens, "system": system, "messages": messages})
        if tools:
            body["tools"] = tools
        h = {"x-api-key": self.klucz, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        async with self.app["http"].post(API, json=body, headers=h, timeout=30) as r:
            d = await r.json()
            if r.status != 200:
                if self._myslenie_odrzucone(r.status, json.dumps(d)):
                    return await self._api(system, messages, tools, max_tokens)
                raise RuntimeError(f"Anthropic {r.status}: {str(d)[:200]}")
            return d

    async def _api_s(self, system, messages, tools, max_tokens=500, na_tekst=None) -> dict:
        """0.1.31: jak _api, ale strumieniowo - kazdy kawalek tekstu od razu do na_tekst (mowa w trakcie myslenia)."""
        if na_tekst is None:
            return await self._api(system, messages, tools, max_tokens)
        body = self._bez_myslenia({"model": self.model, "max_tokens": max_tokens, "system": system, "messages": messages,
                                   "stream": True})
        if tools:
            body["tools"] = tools
        h = {"x-api-key": self.klucz, "anthropic-version": "2023-06-01", "content-type": "application/json"}
        bloki: dict[int, dict] = {}
        async with self.app["http"].post(API, json=body, headers=h, timeout=30) as r:
            if r.status != 200:
                t = await r.text()
                if self._myslenie_odrzucone(r.status, t):
                    return await self._api_s(system, messages, tools, max_tokens, na_tekst)
                raise RuntimeError(f"Anthropic {r.status}: {t[:200]}")
            async for linia in r.content:
                linia = linia.decode("utf-8", "replace").strip()
                if not linia.startswith("data:"):
                    continue
                ev = json.loads(linia[5:])
                typ = ev.get("type")
                if typ == "content_block_start":
                    b = dict(ev["content_block"])
                    if b.get("type") == "tool_use":
                        b["_json"] = ""
                    bloki[ev["index"]] = b
                elif typ == "content_block_delta":
                    b, dl = bloki[ev["index"]], ev["delta"]
                    if dl.get("type") == "text_delta":
                        b["text"] = b.get("text", "") + dl["text"]
                        na_tekst(dl["text"])
                    elif dl.get("type") == "input_json_delta":
                        b["_json"] += dl.get("partial_json", "")
                    elif dl.get("type") == "thinking_delta":  # 0.1.40: blok myslenia musi wrocic do API kompletny
                        b["thinking"] = b.get("thinking", "") + dl.get("thinking", "")
                    elif dl.get("type") == "signature_delta":
                        b["signature"] = dl.get("signature", "")
                elif typ == "content_block_stop":
                    b = bloki[ev["index"]]
                    if b.get("type") == "tool_use":
                        b["input"] = json.loads(b.pop("_json") or "{}")
                elif typ == "error":
                    raise RuntimeError(f"Anthropic strumien: {str(ev)[:200]}")
        if hasattr(na_tekst, "koniec"):
            na_tekst.koniec()
        return {"content": [bloki[i] for i in sorted(bloki)]}

    # --- DANE dla routera ---
    async def stany(self) -> dict[str, dict]:
        return {s["entity_id"]: s for s in await self.app["ha"].komenda({"type": "get_states"})}

    def _ostatni_komunikat(self) -> str:
        """0.1.48: ostatni komunikat/odprawa z glosnika (np. przerwany slowem wybudzenia) - Krzeslaw wie, co mowil."""
        try:
            with open(PLIK_LOG_KRZ, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - 30000))
                linie = f.read().decode("utf-8", "replace").splitlines()[1:]
            for l in reversed(linie):
                w = json.loads(l)
                if w.get("kanal") not in ("komunikat", "odprawa"):
                    continue
                ts = dt.datetime.fromisoformat(w["ts"])
                if (dt.datetime.now() - ts).total_seconds() > KOMUNIKAT_SWIEZY_S:
                    return ""
                tekst = re.sub(r"\[[a-z ]+\]\s*", "", str(w.get("tekst", "")))[:600]
                return (f" Ostatnio z głośnika ({ts:%H:%M}) powiedziałeś komunikat - mógł zostać przerwany słowem "
                        f"wybudzenia, wtedy domownik pewnie pyta o niego: «{tekst}»")
        except (OSError, ValueError, KeyError):
            pass
        return ""

    def dane(self, st: dict) -> str:
        teraz = dt.datetime.now()
        kto = [n for e, n in (("binary_sensor.obecnosc_dom_radek", "Radek"), ("binary_sensor.obecnosc_dom_irmina", "Irmina"),
                              ("binary_sensor.obecnosc_dom_teo", "Teo"), ("binary_sensor.obecnosc_dom_leo", "Leo"))
               if (st.get(e) or {}).get("state") == "on"]
        tryb = (st.get("input_select.tryb_domu") or {}).get("state", "?")
        return (f"DANE: {DNI[teraz.weekday()]} {teraz:%d.%m.%Y}, godzina {teraz:%H:%M}. Tryb domu: {tryb}. "
                f"W domu: {', '.join(kto) or 'nikt z domowników (wg czujników)'}." + self._ostatni_komunikat())

    def narzedzia_routera(self, zakupy: bool = False) -> list[dict]:
        t = []
        if zakupy:  # 0.1.46
            t.append({"name": "tryb_zakupow", "description": "Włącza tryb rozmowy zakupowej: domownik chce zrobić listę "
                      "zakupów do domu, iść albo jechać na zakupy, zastanowić się, co kupić. Nie do pojedynczego 'dopisz X'.",
                      "input_schema": {"type": "object", "properties": {}}})
        for gid, g in self.grupy.items():
            t.append({"name": f"grupa_{gid}", "description": f"Specjalista '{g['nazwa']}': {g['opis']}.",
                      "input_schema": {"type": "object", "properties": {"prosba": {"type": "string", "description":
                                       "Prośba lub pytanie do specjalisty, pełnym zdaniem, z potrzebnym kontekstem."}},
                                       "required": ["prosba"]}})
        return t

    # --- specjalista ---
    def _moze_zapis(self, g, eid, usluga) -> bool:
        if _pasuje(eid, self.cfg.get("nigdy", [])) or _pasuje(eid, g["zapis_wyjatki"]):
            return False
        return eid in g["encje"] and _pasuje(eid, g["zapis"]) and usluga in g["uslugi"]

    def _wprost_ok(self, eid, wypowiedz) -> bool:
        slowa = (self.cfg.get("wprost") or {}).get(eid)
        return not slowa or any(s in _bez_ogonkow(wypowiedz) for s in slowa)

    async def _wykonaj(self, g, gid, wej, wypowiedz, sym=False) -> str:
        ha = self.app["ha"]
        if "skrypt" in wej:
            eid = wej["skrypt"] if wej["skrypt"].startswith("script.") else f"script.{wej['skrypt']}"
            if eid not in g["skrypty"]:
                return f"ODMOWA: skrypt {eid} nie należy do tej grupy."
            if not self._wprost_ok(eid, wypowiedz):
                return "ODMOWA: ta akcja wymaga wyraźnego polecenia użytkownika w tej wypowiedzi."
            dane = {"type": "call_service", "domain": "script", "service": eid.split(".", 1)[1],
                    "service_data": wej.get("zmienne") or {}, "return_response": True}
            if sym and not ODCZYT.search(eid):
                self.sym_akcje.append(f"{eid} {json.dumps(wej.get('zmienne') or {}, ensure_ascii=False)}")
                return "OK"
            if not ODCZYT.search(eid) and getattr(self, "_brama", None):
                await self._brama()
            try:
                w = await ha.komenda(dane, timeout=45)
            except RuntimeError as e:
                if "response" not in str(e).lower():
                    raise
                dane["return_response"] = False
                w = await ha.komenda(dane, timeout=45)
            return "OK " + json.dumps(w.get("response") or {}, ensure_ascii=False)[:1500]
        eid, usl = wej.get("encja", ""), wej.get("usluga", "")
        # 0.1.44: model podawal "light.turn_on" zamiast "turn_on" i akcja byla odrzucana (21.12 18:04, swiatlo w jadalni)
        usl = str(usl).rsplit(".", 1)[-1].strip()
        if not self._moze_zapis(g, eid, usl):
            return f"ODMOWA: {usl} na {eid} nie jest dozwolone w tej grupie."
        if not self._wprost_ok(eid, wypowiedz):
            return "ODMOWA: ta akcja wymaga wyraźnego polecenia użytkownika w tej wypowiedzi."
        dom = eid.split(".", 1)[0]
        dane = {"type": "call_service", "domain": dom, "service": usl, "service_data": wej.get("dane") or {},
                "target": {"entity_id": eid}}
        if dom == "todo" and usl == "get_items":
            dane["return_response"] = True
        if sym:
            self.sym_akcje.append(f"{dom}.{usl} {eid} {json.dumps(wej.get('dane') or {}, ensure_ascii=False)}")
            return "OK"
        if not (dom == "todo" and usl == "get_items") and getattr(self, "_brama", None):
            await self._brama()
        w = await ha.komenda(dane, timeout=20)
        return "OK " + json.dumps(w.get("response") or {}, ensure_ascii=False)[:1500]

    async def specjalista(self, gid: str, prosba: str, wypowiedz: str, st: dict, sym=False, persona: str = "",
                          kontekst: list | None = None, strumien=None, brak_mow: bool = True) -> str:
        g = self.grupy.get(gid)
        if not g:
            return "BRAK: nie ma takiej grupy."
        t0 = time.monotonic()
        wiersze = []
        for e in sorted(g["encje"]):
            s = st.get(e)
            if not s:
                continue
            a = s.get("attributes") or {}
            zap = " [zapis]" if any(self._moze_zapis(g, e, u) for u in g["uslugi"]) else ""
            wiersze.append(f"{e} | {a.get('friendly_name', '')} | {s.get('state')} {a.get('unit_of_measurement', '')}".rstrip() + zap)
        skr = [f"{s}{' [wprost]' if s in (self.cfg.get('wprost') or {}) else ''} - {self.skrypty_opis.get(s, '')}" for s in g["skrypty"]]
        if persona:  # jedyny specjalista tury - mowi wprost do uzytkownika glosem Krzeslawa (oszczednosc jednego wywolania)
            kto = (f"{persona}\n\nW tej turze działasz jako specjalista '{g['nazwa']}' ({g['opis']}) i odpowiadasz wprost "
                   "użytkownikowi, swoim głosem, krótko. ")
        else:
            kto = (f"Jesteś specjalistą '{g['nazwa']}' domu Narcyzowa 87 ({g['opis']}). Odpowiadasz routerowi (głosowi domu), "
                   "nie użytkownikowi: zwięźle, faktami, po polsku, bez ozdobników. ")
        system = (
            kto + "Stany poniżej są bieżące, z tej chwili - nie zastrzegaj ich aktualności. Opieraj się tylko na nich i na "
            "wynikach narzędzi. Akcje wykonuj narzędziem 'wykonaj' - tylko na encjach oznaczonych [zapis] i skryptach z listy; "
            "[wprost] = tylko gdy użytkownik wyraźnie tego zażądał. Gdy prośby nie da się spełnić tym, co masz, "
            "odpowiedz zaczynając od 'BRAK:' i nazwij konkretnie, czego brakuje (encji, skryptu, uprawnienia)"
            + (", potem '||' i jedno zdanie do użytkownika, że tego nie umiesz. Odpowiedź do użytkownika: najwyżej dwa "
               "krótkie zdania. Udane polecenie potwierdzasz jednym, dwoma słowami (\"Włączone.\", \"Zgaszone.\", "
               "\"Otwarte.\"), bez komentarza. Gdy akcja się udała, ale użytkownik musi o czymś wiedzieć (ostrzeżenie, "
               "skutek uboczny, urządzenie nie potwierdziło), zacznij odpowiedź od 'UWAGA:' i powiedz to jednym zdaniem.\n"
               "FORMAT: to, co ma usłyszeć użytkownik, wpisujesz między <mow> i </mow> - do głośnika idzie wyłącznie ta "
               "treść, raz, na końcu. Nie opisujesz encji, stanów ani swojego toku myślenia; identyfikatorów encji nie "
               "wymawiasz. Przy BRAK: linia 'BRAK: ...' stoi poza znacznikiem, a zdanie do użytkownika w <mow>.\n"
               if persona else ".\n")
            + "Encje (id | nazwa | stan):\n" + "\n".join(wiersze or ["(brak)"]) +
            "\nSkrypty:\n" + ("\n".join(skr) or "(brak)") +
            f"\nWypowiedź użytkownika (dosłownie): {wypowiedz}"
        )
        narz = [{"name": "wykonaj", "description": "Wykonuje akcję: uruchom skrypt (pole 'skrypt', opcjonalnie 'zmienne') "
                 "albo usługę na encji (pola 'encja', 'usluga' - sama nazwa bez domeny, np. turn_on, turn_off; opcjonalnie "
                 "'dane', np. brightness_pct, item, option).",
                 "input_schema": {"type": "object", "properties": {
                     "skrypt": {"type": "string"}, "zmienne": {"type": "object"},
                     "encja": {"type": "string"}, "usluga": {"type": "string"}, "dane": {"type": "object"}}}}]
        msgs = (kontekst or []) + [{"role": "user", "content": prosba or wypowiedz or "?"}]
        akcje, wejscia, udane = [], [], True
        for _ in range(4):
            # 0.1.53: runda bez strumienia - model mimo zakazu pisal przed narzedziem ("Jadalnia to encja
            # light.swiatlo_jadalnia, oznaczona jako zapis...") i to szlo do glosnika; mowimy dopiero odpowiedz koncowa
            d = await self._api_s(system, msgs, narz, 600, None)
            uzycia = [b for b in d["content"] if b.get("type") == "tool_use"]
            if not uzycia:
                break
            przed = "".join(b.get("text", "") for b in d["content"] if b.get("type") == "text").strip()
            if przed:
                log.info("lekki[%s]: tekst przed narzedziem pominiety: %s", gid, przed[:120])
            msgs.append({"role": "assistant", "content": d["content"]})
            wyniki = []
            for b in uzycia:
                try:
                    w = await self._wykonaj(g, gid, b.get("input") or {}, wypowiedz, sym)
                except Exception as e:  # noqa: BLE001
                    w = f"BLAD: {e}"[:300]
                udane = udane and w.startswith("OK")
                wejscia.append(b.get("input") or {})
                akcje.append(f"{json.dumps(b.get('input'), ensure_ascii=False)[:120]} -> {w[:80]}")
                wyniki.append({"type": "tool_result", "tool_use_id": b["id"], "content": w})
            msgs.append({"role": "user", "content": wyniki})
        odp = "".join(b.get("text", "") for b in d["content"] if b.get("type") == "text").strip() or "BRAK: brak odpowiedzi."
        if not persona:  # odpowiedz dla routera - bez zmian
            log.info("lekki[%s] %.2f s: %r -> %s%s", gid, time.monotonic() - t0, prosba[:80], odp[:140],
                     f" | akcje: {akcje}" if akcje else "")
            if not sym and (odp.startswith("BRAK") or any("ODMOWA" in a for a in akcje)):
                self._brak(gid, wypowiedz, prosba, odp, akcje)
            self.ostatni_brak = odp.startswith("BRAK")
            return odp
        # --- specjalista mowi sam (0.1.54): do glosnika tylko tresc <mow>, reszta to myslenie modelu ---
        surowy = odp
        odp, brak = _do_glosnika(surowy)
        uwaga = re.match(r"^\s*((?:\[[^\]]*\]\s*)?)UWAGA:\s*", odp)
        if uwaga:  # model zglasza, ze mimo udanej akcji jest cos do powiedzenia - idzie w calosci
            odp = uwaga.group(1) + odp[uwaga.end():]
        elif not brak and udane and any(w.get("usluga") or w.get("skrypt") for w in wejscia) and _komenda(wypowiedz):
            krotko = _potwierdzenie_krotkie(odp, wejscia)  # 0.1.53: udane polecenie = samo potwierdzenie
            if krotko != odp:
                log.info("lekki[%s]: potwierdzenie skrocone: %s -> %s", gid, odp[:120], krotko)
                odp = krotko
        elif (not brak and not akcje and _komenda(wypowiedz)
              and re.search(r"\bjuz\b", _bez_ogonkow(_samo_zdanie(odp)))):
            odp = _samo_zdanie(odp)  # 0.1.55: stan juz taki, jak trzeba - jedno zdanie, bez dopowiedzen
        if brak and not odp:
            odp = "Tego jeszcze nie umiem."
        log.info("lekki[%s] %.2f s: %r -> %s%s%s", gid, time.monotonic() - t0, prosba[:80], "BRAK | " if brak else "", odp[:140],
                 f" | akcje: {akcje}" if akcje else "")
        if odp != surowy:
            log.info("lekki[%s]: calosc od modelu: %s", gid, surowy[:400].replace("\n", " / "))
        if not sym and (brak or any("ODMOWA" in a for a in akcje)):
            self._brak(gid, wypowiedz, prosba, surowy, akcje)
        self.ostatni_brak = brak
        if strumien and (brak_mow or not brak):  # przy skrocie BRAK nie idzie do glosnika - pytanie przejmuje router
            f = Filtr(strumien)
            f(odp)
            f.koniec()
        return odp

    def _brak(self, gid, wypowiedz, prosba, odp, akcje):
        try:
            with open(PLIK_BRAKI, "a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": dt.datetime.now().isoformat(timespec="seconds"), "grupa": gid, "wypowiedz": wypowiedz,
                                    "prosba": prosba, "odpowiedz": odp, "akcje": akcje}, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass

    # --- tryb zakupow (0.1.46) ---
    def _zakupy_start(self, zakupy: dict, skad: str):
        zakupy.update(aktywny=True, zmiana=True, ts=time.time(), dodane=[], usuniete=[], otwarte=False)
        zakupy.pop("kontekst", None)
        log.info("lekki: tryb zakupow WLACZONY (%s)", skad)

    async def _zakupy_kontekst(self, zakupy: dict) -> dict:
        k = zakupy.get("kontekst")
        if k and time.monotonic() - zakupy.get("kontekst_ts", 0) < ZAKUPY_KONTEKST_S:
            return k
        try:
            w = await self.app["ha"].komenda({"type": "call_service", "domain": "script", "service": "zakupy_kontekst_glosowy",
                                              "service_data": {}, "return_response": True}, timeout=30)
            k = w.get("response") or {}
        except Exception as e:  # noqa: BLE001
            log.warning("lekki: kontekst zakupow: %r", e)
            k = {"blad": f"kontekst niedostepny: {e}"[:200]}
        zakupy["kontekst"], zakupy["kontekst_ts"] = k, time.monotonic()
        return k

    async def _lista(self) -> list[str]:
        try:
            w = await self.app["ha"].komenda({"type": "call_service", "domain": "todo", "service": "get_items",
                                              "service_data": {"status": ["needs_action"]},
                                              "target": {"entity_id": LISTA_ZAKUPOW}, "return_response": True}, timeout=15)
            its = ((w.get("response") or {}).get(LISTA_ZAKUPOW) or {}).get("items") or []
            return [i.get("summary", "") + (f" ({i['description']})" if i.get("description") else "") for i in its]
        except Exception as e:  # noqa: BLE001
            log.warning("lekki: lista zakupow: %r", e)
            return []

    def _narzedzia_zakupow(self) -> list[dict]:
        poz = {"type": "array", "items": {"type": "object", "properties": {
            "nazwa": {"type": "string", "description": "Nazwa tak, jak powiedział domownik: konkretna ('mleko', 'kawa "
                      "ziarnista') albo opisowa ('kilka rodzajów szynek', 'napój podobny do coli')."},
            "ilosc": {"type": "string", "description": "Ilość, gdy padła, np. '2', '2 litry', '10 sztuk'."}},
            "required": ["nazwa"]}}
        return [
            {"name": "lista_dodaj", "description": "Dopisuje rzeczy do listy zakupów. Wołaj od razu, gdy domownik wymienia, "
             "co kupić - bez pytania o potwierdzenie - i podaj wszystkie rzeczy z jego wypowiedzi w jednym wywołaniu. "
             "Rzecz już obecna na liście dostaje ilość, jeśli padła. Potwierdzenie mówi system, nie ty.",
             "input_schema": {"type": "object", "properties": {"pozycje": poz}, "required": ["pozycje"]}},
            {"name": "lista_usun", "description": "Usuwa rzecz z listy zakupów, gdy domownik się rozmyśli.",
             "input_schema": {"type": "object", "properties": {"nazwa": {"type": "string"}}, "required": ["nazwa"]}},
            {"name": "zakupy_koniec", "description": "Kończy tryb zakupów (po podsumowaniu) - mikrofon się zamknie.",
             "input_schema": {"type": "object", "properties": {}}},
        ]

    async def _zakupy_narzedzie(self, b: dict, zakupy: dict, lista: list[str], sym: bool, rap: dict | None = None) -> str:
        ha, wej, nazwa = self.app["ha"], b.get("input") or {}, b["name"]
        rap = rap if rap is not None else {}
        if nazwa == "zakupy_koniec":
            zakupy.update(aktywny=False, zmiana=True, zamknij=True)
            log.info("lekki: tryb zakupow ZAKONCZONY (dopisane: %s)", zakupy.get("dodane"))
            return "OK - tryb zakupów zakończony."
        if nazwa == "lista_dodaj":
            # 0.1.50: model bywa niedokladny w ksztalcie wywolania (lista / jedna pozycja / sam tekst)
            poz = wej.get("pozycje")
            if isinstance(poz, (dict, str)):
                poz = [poz]
            if not poz and wej.get("nazwa"):
                poz = [wej]
            if not poz:
                return "BRAK: puste wywołanie - podaj pozycje (nazwa, ilosc)."
            jest = {_bez_ogonkow(x.split(" (", 1)[0]).strip(): x.split(" (", 1)[0] for x in lista}
            dop, bylo, ilosci, bledy, zadania = [], [], [], [], []

            async def usluga(co: str, dane: dict, n: str):
                if sym:
                    self.sym_akcje.append(f"todo.{co} {json.dumps(dane, ensure_ascii=False)}")
                    return
                await ha.komenda({"type": "call_service", "domain": "todo", "service": co, "service_data": dane,
                                  "target": {"entity_id": LISTA_ZAKUPOW}}, timeout=15)

            for p in poz:
                p = {"nazwa": p} if isinstance(p, str) else (p or {})
                n = str(p.get("nazwa", "")).strip()[:120]
                il = str(p.get("ilosc") or "").strip()[:40]
                if not n:
                    continue
                k = _bez_ogonkow(n).strip()
                if k in jest:
                    if il:  # 0.1.50: "makaron, sześć paczek" przy makaronie już na liście - uzupełnij ilość
                        zadania.append(("ilosc", n, il, usluga("update_item", {"item": jest[k], "description": f"ilość: {il}"}, n)))
                    else:
                        bylo.append(n)
                    continue
                dane = {"item": n}
                if il:
                    dane["description"] = f"ilość: {il}"
                jest[k] = n
                zadania.append(("dop", n, il, usluga("add_item", dane, n)))
            if zadania and not sym and getattr(self, "_brama", None):
                await self._brama()
            wyn = await asyncio.gather(*(z[3] for z in zadania), return_exceptions=True)
            for (co, n, il, _), w in zip(zadania, wyn):
                if isinstance(w, BaseException):
                    if isinstance(w, asyncio.CancelledError):
                        raise w
                    log.warning("lekki: zakupy %s %r: %r", co, n, w)
                    bledy.append(n)
                elif co == "ilosc":
                    ilosci.append(f"{n} {il}")
                    for i, x in enumerate(lista):
                        if _bez_ogonkow(x.split(" (", 1)[0]).strip() == _bez_ogonkow(n).strip():
                            lista[i] = f"{x.split(' (', 1)[0]} (ilość: {il})"
                else:
                    lista.append(n + (f" (ilość: {il})" if il else ""))
                    dop.append(n + (f" (ilość: {il})" if il else ""))
                    rap.setdefault("dop", []).append(f"{n} {il}".strip())
            zakupy.setdefault("dodane", []).extend(dop)
            rap.setdefault("bylo", []).extend(bylo)
            rap.setdefault("ilosc", []).extend(ilosci)
            rap.setdefault("blad", []).extend(bledy)
            return (f"OK dopisane: {', '.join(dop) or '-'}"
                    + (f"; ilość uzupełniona przy pozycji z listy: {', '.join(ilosci)}" if ilosci else "")
                    + (f"; już było na liście (nic nie trzeba robić): {', '.join(bylo)}" if bylo else "")
                    + (f"; BŁĄD, nie dopisane: {', '.join(bledy)}" if bledy else "")
                    + ". Potwierdzenie mówi system - nie powtarzaj go.")
        if nazwa == "lista_usun":
            cel = _bez_ogonkow(str(wej.get("nazwa", "")))
            traf = next((x.split(" (", 1)[0] for x in lista if cel and cel in _bez_ogonkow(x)), None)
            if not traf:
                return "BRAK: nie ma tego na liście."
            if sym:
                self.sym_akcje.append(f"todo.remove_item {traf}")
            else:
                await ha.komenda({"type": "call_service", "domain": "todo", "service": "remove_item",
                                  "service_data": {"item": traf}, "target": {"entity_id": LISTA_ZAKUPOW}}, timeout=15)
            lista[:] = [x for x in lista if not x.startswith(traf)]
            zakupy.setdefault("usuniete", []).append(traf)
            if traf in (zakupy.get("dodane") or []):
                zakupy["dodane"].remove(traf)
            rap.setdefault("usun", []).append(traf)
            return f"OK usunięte: {traf}"
        return "BRAK: nieznane narzędzie."

    @staticmethod
    def _potwierdzenie(rap: dict) -> str:
        """0.1.50: krotkie potwierdzenie z wyniku narzedzi (zamiast opisu modelu: 21:12 raport trwal 30 s)."""
        z = []
        dop, il, bylo, blad, usun = (rap.get(k) or [] for k in ("dop", "ilosc", "bylo", "blad", "usun"))
        if dop:
            z.append(f"Dopisane: {_wylicz(dop)}." if len(dop) <= 3 else f"Dopisane, {len(dop)} {_pozycji(len(dop))}.")
        if il:
            z.append(f"Ilość uzupełniona: {_wylicz(il)}.")
        if bylo:
            z.append(f"Już na liście: {_wylicz(bylo)}." if len(bylo) <= 3 else f"{len(bylo)} {_pozycji(len(bylo))} już było na liście.")
        if usun:
            z.append(f"Usunięte: {_wylicz(usun)}.")
        if blad:
            z.append(f"Nie udało się dopisać: {_wylicz(blad)}.")
        return " ".join(z)

    @staticmethod
    def _pozegnanie(zakupy: dict) -> str:
        n = len(zakupy.get("dodane") or [])
        if not n:
            return "Koniec zakupów."
        return f"Koniec zakupów, w tej rozmowie {'doszła' if n == 1 else 'doszły' if _pozycji(n) == 'pozycje' else 'doszło'} {n} {_pozycji(n)}."

    @staticmethod
    def _sciaga(kont: dict) -> str:
        """0.1.50: sciaga czytelnie i bez pokusy - rzeczy z koszykow osobno, z zakazem wspominania (otwarcie 17 s)."""
        def nazwy(k):
            return "; ".join(str(x.get("nazwa", ""))[:70] for x in (kont.get(k) or []) if isinstance(x, dict)) or "-"
        koncza = "; ".join(str(x.get("nazwa", ""))[:70] for x in (kont.get("konczy_sie") or [])
                           if isinstance(x, dict) and not x.get("juz_w_koszyku")) or "-"
        return (f"KOŃCZY SIĘ (do zaproponowania): {koncza}\n"
                f"KUPUJEMY REGULARNIE: {nazwy('regularne')}\n"
                f"OSTATNIO KUPOWANE: {nazwy('historia')}\n"
                f"JUŻ W KOSZYKACH SKLEPÓW (nie proponuj i nie wspominaj, chyba że domownik o nie zapyta): {nazwy('w_koszyku')}"
                + (f"\nBŁĄD ŚCIĄGI: {kont['blad']}" if kont.get("blad") else ""))

    async def tura_zakupy(self, tekst, wypowiedz, hist, st, persona, sym, strumien, zakupy, t0) -> str:
        zakupy["ts"] = time.time()
        if sym:
            self.sym_akcje = []
        zalegle = UWAGA_ZALEGLE in tekst  # 0.1.50
        uwaga = zakupy.pop("uwaga", "")  # 0.1.52: adnotacja o przerwanej odpowiedzi (server.py)
        koniec = _koniec_zakupow(wypowiedz)
        if koniec == "sam":  # 0.1.50: sama formula konca - bez modelu, od razu
            zakupy.update(aktywny=False, zmiana=True, zamknij=True)
            log.info("lekki: tryb zakupow ZAKONCZONY slowem (dopisane: %s)", zakupy.get("dodane"))
            mowa = self._pozegnanie(zakupy)
            if strumien:
                f = Filtr(strumien)
                f(mowa)
                f.koniec()
            hist.append({"role": "user", "content": wypowiedz})
            hist.append({"role": "assistant", "content": mowa})
            del hist[:-HIST_MAX]
            log.info("lekki: tura ZAKUPY %.2f s, koniec bez modelu", time.monotonic() - t0)
            return mowa
        # 0.1.49: bez prefiksu ciaglej rozmowy (jego reguly [cisza] zbijaly model: "nie, nie", "slyszales?" -> [cisza])
        tekst = ("(Tekst z rozpoznawania mowy - bywa przekrecony; rozumiesz go po brzmieniu, bez komentowania.) "
                 + uwaga + (UWAGA_ZALEGLE if zalegle else "") + wypowiedz)
        if koniec:
            tekst += " (Domownik na końcu mówi, że to wszystko: dopisz, co jeszcze wymienił, i zawołaj zakupy_koniec.)"
        if not zakupy.get("otwarte"):  # pierwsza tura trybu
            zakupy["otwarte"] = True
            tekst += (" (Początek trybu zakupów: jedno krótkie zdanie, ile pozycji jest na liście, i jedno pytanie "
                      "z pierwszą propozycją. Nic o koszykach.)")
        kont, lista = await asyncio.gather(self._zakupy_kontekst(zakupy), self._lista())
        instr = (_wczytaj(PLIK_ZAKUPY, "") if os.path.exists(PLIK_ZAKUPY) else "") or ZAKUPY_DOMYSLNE
        stan = (f"LISTA ZAKUPÓW TERAZ: {'; '.join(lista) or '(pusta)'}\n"
                f"DOPISANE W TEJ ROZMOWIE: {'; '.join(zakupy.get('dodane') or []) or '(nic)'}\n"
                f"LICZBA POZYCJI NA LIŚCIE: {len(lista)}\n"
                f"{self._sciaga(kont)[:3500]}")
        system = [{"type": "text", "text": persona + "\n\n" + instr, "cache_control": {"type": "ephemeral"}},
                  {"type": "text", "text": self.dane(st) + "\n" + stan}]
        msgs = hist[-HIST_MAX:] + [{"role": "user", "content": tekst}]
        narz = self._narzedzia_zakupow() + self.narzedzia_routera()
        mowa, uzyte, powiedziane, poprawka = "", [], [], False
        f = Filtr(strumien) if strumien else None
        for _ in range(4):
            # 0.1.49: runda bez strumienia - mowimy dopiero tekst rundy bez narzedzi (zero dublowanych potwierdzen)
            d = await self._api(system, msgs, narz, 900)
            runda_txt = "".join(b.get("text", "") for b in d["content"] if b.get("type") == "text")
            mowa = runda_txt
            uzycia = [b for b in d["content"] if b.get("type") == "tool_use"]
            if not uzycia:
                # 0.1.51: model mowi "dopisane" bez wywolania narzedzia albo milczy na wyliczanke - jedna runda poprawkowa
                klamie = not uzyte and re.search(r"(?<!nie )\bdopis(an|uj|al)", _bez_ogonkow(mowa))
                milczy = mowa.strip().lower().startswith("[cisza") and len(re.findall(r"\w{3,}", wypowiedz)) >= 2
                if poprawka or not (klamie or milczy):
                    break
                poprawka = True
                log.info("lekki: zakupy - runda poprawkowa (%s): %s", "bez narzedzia" if klamie else "cisza", mowa.strip()[:80])
                msgs.append({"role": "assistant", "content": mowa.strip() or "[cisza]"})
                msgs.append({"role": "user", "content": "(System: nic nie zostało dopisane, bo nie wywołałeś lista_dodaj. Jeśli "
                             "domownik wymienił rzeczy do kupienia, wywołaj lista_dodaj teraz, ze wszystkimi naraz. Jeśli nie, "
                             "odpowiedz mu krótko. Nie odpowiadaj [cisza].)"})
                continue
            msgs.append({"role": "assistant", "content": d["content"]})
            wyniki, rap = [], {}
            for b in uzycia:
                uzyte.append(b["name"])
                try:
                    if b["name"].startswith("grupa_"):
                        w = await self.specjalista(b["name"].removeprefix("grupa_"), (b.get("input") or {}).get("prosba", ""),
                                                   wypowiedz, st, sym)
                    else:
                        w = await self._zakupy_narzedzie(b, zakupy, lista, sym, rap)
                except Exception as e:  # noqa: BLE001
                    w = f"BLAD: {e}"[:300]
                    log.warning("lekki: zakupy %s: %r", b["name"], e)
                # 0.1.50: wynik kazdego narzedzia w logu (21:12 nie dalo sie ustalic, czemu "marakuja" nie weszla)
                log.info("lekki: zakupy %s %s -> %s", b["name"], json.dumps(b.get("input") or {}, ensure_ascii=False)[:200], w[:200])
                wyniki.append({"type": "tool_result", "tool_use_id": b["id"], "content": w})
            msgs.append({"role": "user", "content": wyniki})
            pot = self._potwierdzenie(rap)
            if pot:  # 0.1.50: potwierdzenie od razu po zapisie, nie czeka na kolejna runde modelu
                powiedziane.append(pot)
                if f:
                    f(pot + " ")
        mowa = mowa.strip()
        if koniec and zakupy.get("aktywny"):  # model nie zawolal zakupy_koniec - konczymy i tak
            zakupy.update(aktywny=False, zmiana=True, zamknij=True)
            log.info("lekki: tryb zakupow ZAKONCZONY slowem (dopisane: %s)", zakupy.get("dodane"))
        cisza = mowa.lower().startswith("[cisza")
        if zakupy.get("zamknij"):  # tryb skonczyl sie w tej turze - pozegnanie ze skryptu
            ogon = self._pozegnanie(zakupy)
        elif cisza:
            ogon = "" if powiedziane else mowa
        elif all(n in NARZ_LISTY for n in uzyte):
            # po dopisaniu z tekstu modelu zostaje najwyzej pytanie; bez narzedzi - najwyzej dwa zdania
            ogon = _pytanie(mowa) if powiedziane else _przytnij(mowa)
        else:
            ogon = mowa  # odpowiedz specjalisty (pogoda, swiatlo) idzie w calosci
        if f and ogon and not ogon.lower().startswith("[cisza"):
            f(ogon)
        if f and (powiedziane or (ogon and not ogon.lower().startswith("[cisza"))):
            f.koniec()
        mowa = " ".join(powiedziane + [ogon]).strip()
        hist.append({"role": "user", "content": wypowiedz})
        hist.append({"role": "assistant", "content": mowa or "[cisza]"})
        del hist[:-HIST_MAX]
        log.info("lekki: tura ZAKUPY %.2f s, narzedzia %s", time.monotonic() - t0, uzyte or "-")
        return mowa

    # --- tura routera ---
    def zapowiedz(self, gids: list[str]) -> str:
        """Debug: krotkie, neutralne zdanie, ktorych specjalistow router uruchamia."""
        z = list(dict.fromkeys((self.cfg["grupy"].get(g) or {}).get("zapowiedz", g) for g in gids if g in self.grupy))
        if not z:
            return ""
        return "Sprawdzam " + (z[0] if len(z) == 1 else ", ".join(z[:-1]) + " i " + z[-1]) + "."

    def skrot(self, wypowiedz: str) -> str | None:
        """Grupa, gdy slowa kluczowe wypowiedzi wskazuja dokladnie jedna (router pomijany)."""
        w = _bez_ogonkow(wypowiedz)
        traf = {gid for gid, g in (self.cfg.get("grupy") or {}).items() if gid in self.grupy and any(x in w for x in g.get("slowa", []))}
        return traf.pop() if len(traf) == 1 else None

    async def tura(self, tekst: str, wypowiedz: str, hist: list, mow=None, sym=False, strumien=None, brama=None,
                   zakupy: dict | None = None) -> str:
        """tekst = wypowiedz z prefiksami kanalu; wypowiedz = surowe slowa uzytkownika (do bramek 'wprost').
        zakupy = stan trybu zakupow sesji (0.1.46): aktywny, ts, kontekst; tura ustawia 'zmiana' (okno mikrofonu)
        i 'zamknij' (koniec trybu - zamknac mikrofon po odpowiedzi)."""
        if not self.klucz:
            return "Nie mam klucza do swojego mózgu, więc nic nie powiem z sensem."
        t0 = time.monotonic()
        await self.mapa()
        st = await self.stany()
        persona = (_wczytaj(PLIK_PERSONA, "") if os.path.exists(PLIK_PERSONA) else "") or PERSONA_DOMYSLNA
        if zakupy is not None:
            if zakupy.get("aktywny") and time.time() - zakupy.get("ts", 0) > ZAKUPY_TTL_S:
                log.info("lekki: tryb zakupow wygasl (%.0f min bez tury)", (time.time() - zakupy.get("ts", 0)) / 60)
                zakupy.update(aktywny=False, zmiana=True)
            if not zakupy.get("aktywny") and WEJSCIE_ZAKUPY.search(_bez_ogonkow(wypowiedz)):
                self._zakupy_start(zakupy, "slowa")
            if zakupy.get("aktywny"):
                self._brama = brama
                return await self.tura_zakupy(tekst, wypowiedz, hist, st, persona, sym, strumien, zakupy, t0)
        system = [{"type": "text", "text": persona, "cache_control": {"type": "ephemeral"}},
                  {"type": "text", "text": self.dane(st)}]
        msgs = hist[-HIST_MAX:] + [{"role": "user", "content": tekst}]
        uzyte = []
        zapowiedzi = []
        mowa = ""
        if sym:
            self.sym_akcje = []
        self._brama = brama  # 0.1.42: akcje zapisu czekaja, az uzytkownik skonczy mowic
        ostatnia_z = ""
        # 0.1.53: przy poleceniu "Sprawdzam ..." pada dopiero, gdy wykonanie sie przeciaga
        zwloka = ZAPOWIEDZ_PO_S if _komenda(wypowiedz) else 0.0
        pozne = []

        async def _zapowiedz(z, prev=None):
            if prev:
                await asyncio.gather(prev, return_exceptions=True)
            if zwloka:
                await asyncio.sleep(zwloka)
            await mow(z)

        def _odwolaj_pozne():
            for t in pozne:
                t.cancel()  # jeszcze czeka = odpowiedz zdazyla; juz wypowiedziane zadanie jest skonczone

        gid = self.skrot(wypowiedz)
        if gid:  # skrot: jeden specjalista od razu, glosem Krzeslawa, z ostatnimi turami jako kontekstem
            if mow:
                ostatnia_z = self.zapowiedz([gid])
                zapowiedzi.append(asyncio.create_task(_zapowiedz(ostatnia_z)))
                if zwloka:
                    pozne.append(zapowiedzi[-1])
            uzyte.append(f"skrot_{gid}")
            mowa = await self.specjalista(gid, tekst, wypowiedz, st, sym, persona=persona, kontekst=hist[-4:],
                                          strumien=strumien, brak_mow=False)
            _odwolaj_pozne()
            if self.ostatni_brak:  # skrot trafil zle albo grupa nie umie - jeszcze raz przez router
                log.info("lekki: skrot %s -> BRAK, pytam router", gid)
                gid, mowa = None, ""
        for runda in range(0 if gid else 3):
            d = await self._api_s(system, msgs, self.narzedzia_routera(zakupy is not None), 700,
                                  Filtr(strumien) if strumien else None)
            uzycia = [b for b in d["content"] if b.get("type") == "tool_use"]
            if not uzycia:
                break
            if zakupy is not None and any(b["name"] == "tryb_zakupow" for b in uzycia):  # 0.1.46
                self._zakupy_start(zakupy, "router")
                return await self.tura_zakupy(tekst, wypowiedz, hist, st, persona, sym, strumien, zakupy, t0)
            msgs.append({"role": "assistant", "content": d["content"]})
            z = self.zapowiedz([b["name"].removeprefix("grupa_") for b in uzycia]) if mow else ""
            if z and z != ostatnia_z:
                ostatnia_z = z
                zapowiedzi.append(asyncio.create_task(_zapowiedz(z, zapowiedzi[-1] if zapowiedzi else None)))  # rownolegle
                if zwloka:
                    pozne.append(zapowiedzi[-1])
            if len(uzycia) == 1 and runda == 0:  # jeden specjalista w pierwszej rundzie - mowi sam, bez trzeciego wywolania
                b = uzycia[0]
                uzyte.append(b["name"])
                mowa = await self.specjalista(b["name"].removeprefix("grupa_"), (b.get("input") or {}).get("prosba", ""),
                                              wypowiedz, st, sym, persona=persona, strumien=strumien)
                _odwolaj_pozne()
                break
            wyniki = await asyncio.gather(*[
                self.specjalista(b["name"].removeprefix("grupa_"), (b.get("input") or {}).get("prosba", ""), wypowiedz, st, sym)
                for b in uzycia], return_exceptions=True)
            uzyte += [b["name"] for b in uzycia]
            msgs.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": b["id"],
                 "content": w if isinstance(w, str) else f"BLAD specjalisty: {w!r}"[:300]}
                for b, w in zip(uzycia, wyniki)]})
        else:
            if not gid:
                mowa = ""
        if not mowa and not gid:
            mowa = "".join(b.get("text", "") for b in d["content"] if b.get("type") == "text").strip()
        _odwolaj_pozne()
        if zapowiedzi:
            await asyncio.gather(*zapowiedzi, return_exceptions=True)  # odpowiedz dopiero po zapowiedzi
        hist.append({"role": "user", "content": wypowiedz})
        hist.append({"role": "assistant", "content": mowa or "[cisza]"})
        del hist[:-HIST_MAX]
        log.info("lekki: tura %.2f s, specjalisci %s", time.monotonic() - t0, uzyte or "-")
        return mowa
