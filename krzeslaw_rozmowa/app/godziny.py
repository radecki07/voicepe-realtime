"""Zamiana godzin zapisanych cyframi (G:MM) na polskie słowa przed syntezą mowy.

Jedno źródło reguły dla wszystkich torów TTS Krzesława (pipeline głosowy przez
tts.krzeslaw i tts_elevenlabs.py). Pomiar 29.09: ElevenLabs czyta „21:30”, „6:05”
niejednoznacznie; zapis słowami jest rozpoznawany z powrotem bezbłędnie.
Przypadek godziny wynika z poprzedzającego przyimka: o/po -> miejscownik,
od/do/około/koło/sprzed -> dopełniacz, na/w -> biernik, przed/za/między/pomiędzy/z -> narzędnik.
Minuty zostają liczebnikiem głównym („o siódmej czterdzieści pięć”), 01–09 jako „zero pięć”.
"""
from __future__ import annotations

import re

# (mianownik, dopełniacz=miejscownik, biernik=narzędnik)
_PORZ = {
    0: ("zerowa", "zerowej", "zerową"), 1: ("pierwsza", "pierwszej", "pierwszą"),
    2: ("druga", "drugiej", "drugą"), 3: ("trzecia", "trzeciej", "trzecią"),
    4: ("czwarta", "czwartej", "czwartą"), 5: ("piąta", "piątej", "piątą"),
    6: ("szósta", "szóstej", "szóstą"), 7: ("siódma", "siódmej", "siódmą"),
    8: ("ósma", "ósmej", "ósmą"), 9: ("dziewiąta", "dziewiątej", "dziewiątą"),
    10: ("dziesiąta", "dziesiątej", "dziesiątą"), 11: ("jedenasta", "jedenastej", "jedenastą"),
    12: ("dwunasta", "dwunastej", "dwunastą"), 13: ("trzynasta", "trzynastej", "trzynastą"),
    14: ("czternasta", "czternastej", "czternastą"), 15: ("piętnasta", "piętnastej", "piętnastą"),
    16: ("szesnasta", "szesnastej", "szesnastą"), 17: ("siedemnasta", "siedemnastej", "siedemnastą"),
    18: ("osiemnasta", "osiemnastej", "osiemnastą"), 19: ("dziewiętnasta", "dziewiętnastej", "dziewiętnastą"),
    20: ("dwudziesta", "dwudziestej", "dwudziestą"),
}
_JEDN = ["zero", "jeden", "dwa", "trzy", "cztery", "pięć", "sześć", "siedem", "osiem", "dziewięć"]
_NASTKI = ["dziesięć", "jedenaście", "dwanaście", "trzynaście", "czternaście", "piętnaście",
           "szesnaście", "siedemnaście", "osiemnaście", "dziewiętnaście"]
_DZIES = {2: "dwadzieścia", 3: "trzydzieści", 4: "czterdzieści", 5: "pięćdziesiąt"}

_PRZ = {}
for _w in ("o", "po"):
    _PRZ[_w] = 1          # miejscownik (forma jak dopełniacz)
for _w in ("od", "do", "około", "koło", "ok", "sprzed", "spod"):
    _PRZ[_w] = 1          # dopełniacz
for _w in ("na", "w", "we"):
    _PRZ[_w] = 2          # biernik
for _w in ("przed", "za", "między", "pomiędzy", "z", "ze", "nad"):
    _PRZ[_w] = 2          # narzędnik (forma jak biernik dla rodzaju żeńskiego)
_SLOWO_GODZ = {"godz", "godz.", "godzinie", "godziny", "godzinę", "godziną", "godzina"}


def _godzina(h: int, przyp: int) -> str:
    if h <= 20:
        return _PORZ[h][przyp]
    return _PORZ[20][przyp] + " " + _PORZ[h - 20][przyp]


def _minuty(m: int) -> str:
    if m == 0:
        return ""
    if m < 10:
        return "zero " + _JEDN[m]
    if m < 20:
        return _NASTKI[m - 10]
    d, j = divmod(m, 10)
    return _DZIES[d] + ("" if j == 0 else " " + _JEDN[j])


def _slownie(h: int, m: int, przyp: int) -> str:
    mi = _minuty(m)
    return _godzina(h, przyp) + (" " + mi if mi else "")


_CZAS = r"(?<![\d:.,])([01]?\d|2[0-4]):([0-5]\d)(?![\d:])"
_ZAKRES = re.compile(_CZAS + r"\s*[-–—]\s*" + _CZAS)
_POJ = re.compile(_CZAS)


def _przypadek(tekst: str, start: int) -> int:
    """Przypadek z 1–2 słów przed godziną (pomija „godzinie/godz.”)."""
    slowa = re.findall(r"[\wąćęłńóśźż.]+", tekst[max(0, start - 40):start].lower())
    for w in reversed(slowa[-3:]):
        if w in _SLOWO_GODZ:
            continue
        if w == "a":  # „między 8:00 a 9:00”
            if "między" in slowa or "pomiędzy" in slowa:
                return 2
            return 0
        return _PRZ.get(w.rstrip("."), 0)
    return 0


def zamien(tekst: str) -> str:
    """Zamienia wszystkie G:MM w tekście na słowa; reszta tekstu bez zmian."""
    if ":" not in tekst:
        return tekst

    def _zakres(mo: re.Match) -> str:
        h1, m1, h2, m2 = (int(x) for x in mo.groups())
        if h1 > 24 or h2 > 24:
            return mo.group(0)
        p = _przypadek(tekst, mo.start())
        if p == 0:
            return "od " + _slownie(h1, m1, 1) + " do " + _slownie(h2, m2, 1)
        return _slownie(h1, m1, p) + " do " + _slownie(h2, m2, 1)

    tekst = _ZAKRES.sub(_zakres, tekst)

    def _poj(mo: re.Match) -> str:
        h, m = int(mo.group(1)), int(mo.group(2))
        if h > 24:
            return mo.group(0)
        przed = re.findall(r"[\wąćęłńóśźż]+", tekst[max(0, mo.start() - 6):mo.start()].lower())
        if h == 0 and przed and przed[-1] == "za":  # „za 0:30” = czas trwania, nie godzina
            return mo.group(0)
        return _slownie(h, m, _przypadek(tekst, mo.start()))

    return _POJ.sub(_poj, tekst)


class StrumienGodzin:
    """Zamiana w strumieniu kawałków tekstu: nie tnie „7:45” między kawałkami.

    Wypuszcza tekst do ostatniej spacji; ogon trzyma do następnego kawałka.
    """

    def __init__(self) -> None:
        self._bufor = ""
        self._kontekst = ""

    def dodaj(self, kawalek: str) -> str:
        self._bufor += kawalek
        i = self._bufor.rfind(" ")
        if i < 0:
            return ""
        gotowe, self._bufor = self._bufor[: i + 1], self._bufor[i + 1:]
        return self._zamien_z_kontekstem(gotowe)

    def koniec(self) -> str:
        gotowe, self._bufor = self._bufor, ""
        return self._zamien_z_kontekstem(gotowe)

    def _zamien_z_kontekstem(self, gotowe: str) -> str:
        # kontekst (ostatnie ~40 znaków już wypuszczonego tekstu) dla wyboru przypadku
        k = self._kontekst
        wynik = zamien(k + gotowe)[len(zamien(k)):] if k else zamien(gotowe)
        self._kontekst = (k + gotowe)[-40:]
        return wynik
