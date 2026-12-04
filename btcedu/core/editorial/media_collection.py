"""A curated collection of freely licensed pictures, matched to stories by name.

A free-text catalogue search with a whole headline finds nothing usable, so the
newsroom keeps its own short list: politicians and other public figures by
portrait, places and recurring topics by one representative picture. Every entry
pins a Commons file; its licence is still read live and judged by
:func:`btcedu.core.editorial.media.assess_candidate`, so a file whose rights
change on Commons drops out instead of being published on stale metadata.
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from urllib.parse import urlencode

from btcedu.core.editorial.media import MediaRequirement
from btcedu.models.media_rights import MediaRole
from btcedu.services.commons_service import (
    MediaCandidate,
    MediaCatalogError,
    WikimediaCommonsProvider,
)

logger = logging.getLogger(__name__)

#: Width of the Commons thumbnail that is downloaded instead of the original.
THUMB_WIDTH = 1280


@dataclass(frozen=True)
class CollectionEntry:
    key: str
    label: str
    kind: str  # "person", "place" or "topic"
    commons_file: str
    #: Lower-case, Turkish and German. A trailing ``*`` allows suffixes
    #: ("okul*" matches "okullarda"); otherwise the name must end there, which
    #: still admits Turkish case endings after an apostrophe ("Merz'in").
    aliases: tuple[str, ...]
    caption_tr: str = ""
    #: When set, at least one of these must also occur somewhere in the story.
    requires: tuple[str, ...] = ()
    #: Only matched in a story's headline or lede (fields weighted 2 or more).
    prominent: bool = False

    @property
    def role(self) -> MediaRole:
        return MediaRole.PORTRAIT if self.kind == "person" else MediaRole.SYMBOLIC

    @property
    def caption(self) -> str:
        return self.caption_tr or self.label


def _p(key, label, file, *aliases, caption=""):
    return CollectionEntry(key, label, "person", file, tuple(aliases), caption)


def _t(key, label, kind, file, aliases, caption, requires=()):
    return CollectionEntry(key, label, kind, file, tuple(aliases), caption, tuple(requires))


_SPAIN = ("ispanya", "spanien", "madrid")
_FRANCE = ("fransa", "frankreich", "paris")

COLLECTION: tuple[CollectionEntry, ...] = (
    # People. Files are the Wikidata portrait (P18) at curation time.
    _p("trump", "Donald Trump",
       "Official Presidential Portrait of President Donald J. Trump (2025).jpg", "trump"),
    _p("merz", "Friedrich Merz",
       "2024-08-21 Friedrich Merz in Erfurt 2024 STP 3041 by Stepro (3x4 cropped).jpg", "merz"),
    _p("steinmeier", "Frank-Walter Steinmeier",
       "Frank-Walter Steinmeier in 2025 (cropped).jpg", "steinmeier"),
    _p("spahn", "Jens Spahn",
       "2025-05-05 Unterzeichnung des Koalitionsvertrages der 21. Wahlperiode des "
       "Bundestages (Martin Rulsch) 170.jpg", "jens spahn", "spahn"),
    _p("musk", "Elon Musk", "Elon Musk (54816836217) (cropped 2) (b).jpg", "elon musk", "musk"),
    _p("amodei", "Dario Amodei",
       "Dario Amodei at TechCrunch Disrupt 2023 02 (cropped).jpg", "amodei"),
    _p("lula", "Luiz Inácio Lula da Silva",
       "Foto oficial de Luiz Inácio Lula da Silva (estreita).jpg", "lula"),
    _p("sanchez", "Pedro Sánchez",
       "Obisk španskega predsednika vlade v Sloveniji (53658605930) (cropped).jpg",
       "pedro sánchez", "sánchez", "sanchez"),
    _p("pistorius", "Boris Pistorius",
       "2025-05-05 Unterzeichnung des Koalitionsvertrages der 21. Wahlperiode des "
       "Bundestages by Sandro Halank–036.jpg", "pistorius"),
    _p("siegmund", "Ulrich Siegmund",
       "(2026) AfD Ulrich Siegmund 160856370 cropped.jpg", "ulrich siegmund", "siegmund"),
    _p("scholz", "Olaf Scholz", "Olaf Scholz 2024.jpg", "olaf scholz", "scholz"),
    _p("klingbeil", "Lars Klingbeil",
       "Wahlkampf Landtagswahl NRW 2022 - SPD - Roncalliplatz Köln 2022-05-13-4265 (cropped).jpg",
       "klingbeil"),
    _p("weidel", "Alice Weidel", "Alice Weidel at CPAC Hungary.jpg", "weidel"),
    _p("chrupalla", "Tino Chrupalla", "Tino Chrupalla, 2020 (cropped).jpg", "chrupalla"),
    _p("soeder", "Markus Söder",
       "2023-10-08 Wahlabend Bayern by Sandro Halank–052.jpg", "söder", "soeder"),
    _p("putin", "Wladimir Putin", "Putin V 2026 08 10.png", "putin"),
    _p("selenskyj", "Wolodymyr Selenskyj",
       "New Year's Eve from President of Ukraine Volodymyr Zelensky (31-12-2025) (cropped).jpg",
       "selenskyj", "zelenski", "zelensky", "selenski"),
    _p("macron", "Emmanuel Macron", "Emmanuel Macron 2025 (cropped).jpg", "macron"),
    _p("erdogan", "Recep Tayyip Erdoğan", "Recep Tayyip Erdogan in Ukraine.jpg",
       "erdoğan", "erdogan"),
    _p("von_der_leyen", "Ursula von der Leyen", "Ursula von der Leyen 2024.jpg",
       "von der leyen"),
    _p("netanjahu", "Benjamin Netanjahu", "Benjamin Netanyahu, February 2023.jpg",
       "netanjahu", "netanyahu"),
    _p("xi", "Xi Jinping", "Xi Jinping on August 18, 2026 (cropped).jpg",
       "xi jinping", "şi cinping"),
    _p("bas", "Bärbel Bas", "BaerbelBas.JPG", "bärbel bas"),
    _p("wadephul", "Johann Wadephul", "Wadephul, Johann-1249.jpg", "wadephul"),
    _p("dobrindt", "Alexander Dobrindt", "Alexander Dobrindt 2011.JPG", "dobrindt"),
    _p("warken", "Nina Warken", "2020-02-13 Deutscher Bundestag IMG 3091 by Stepro.jpg",
       "nina warken", "warken"),
    _p("reiche", "Katherina Reiche",
       "AC SO Karlspreis-Europa-Forum 2026 13. Mai Katherina Reiche III.jpg", "katherina reiche"),
    _p("meloni", "Giorgia Meloni", "Giorgia Meloni Official 2024 (cropped).jpg", "meloni"),
    _p("baerbock", "Annalena Baerbock",
       "2024-05-27 Event, Konferenz, re-publica STP 5327 by Stepro (cropped).jpg", "baerbock"),
    _p("habeck", "Robert Habeck", "Maischberger - 2018-06-20-6596.jpg", "habeck"),
    _p("wagenknecht", "Sahra Wagenknecht",
       "2014-09-11 - Sahra Wagenknecht MdB - 8301.jpg", "wagenknecht"),
    _p("wuest", "Hendrik Wüst", "Eröffnung ICE-Instandhaltungswerk Köln-Nippes-9251 (cropped).jpg",
       "hendrik wüst"),
    _p("chamenei", "Ali Chamenei", "Ali Khamenei Nowruz message official portrait 1397 02.jpg",
       "chamenei", "khamenei", "hamaney"),
    _p("bin_salman", "Mohammed bin Salman",
       "الصورة الرسمية للأمير محمد بن سلمان بن عبدالعزيز آل سعود (مقصوصة).jpg",
       "bin salman", "bin selman"),
    _p("jair_bolsonaro", "Jair Bolsonaro", "Presidente Jair Messias Bolsonaro.jpg",
       "jair bolsonaro"),
    _p("hubig", "Stefanie Hubig", "2016-11-17 - Stefanie Hubig - 0363.jpg", "hubig"),
    # Places and institutions.
    _t("reichstag", "Reichstagsgebäude", "place", "Reichstagsgebäude von Westen.jpg",
       ("bundestag", "reichstag", "federal meclis"), "Reichstag binası, Berlin"),
    _t("landtag_sachsen_anhalt", "Landtag von Sachsen-Anhalt", "place",
       "Landtagsprojekt Sachsen-Anhalt by-RaBoe 2012 009.jpg",
       ("sachsen-anhalt", "saksonya-anhalt", "magdeburg"),
       "Sachsen-Anhalt eyalet meclisi, Magdeburg"),
    _t("white_house", "Weißes Haus", "place", "WhiteHouseSouthFacade.JPG",
       ("beyaz saray", "weißes haus", "weisses haus", "white house"), "Beyaz Saray, Washington"),
    _t("bnd", "Bundesnachrichtendienst", "place",
       "Zentrale des Bundesnachrichtendienst, Berlin.jpg",
       ("bnd", "bundesnachrichtendienst", "istihbarat*", "geheimdienst*"),
       "Federal İstihbarat Servisi (BND) merkezi, Berlin"),
    _t("emden", "Emden", "place", "Wind Lift I, Emder Hafen WhiteBalanced.jpg",
       ("emden",), "Emden limanı"),
    _t("mainz", "Staatskanzlei Mainz", "place",
       "Mainz, Landtag-Staatskanzlei foto2 2009-08-01 18.50.JPG",
       ("rheinland-pfalz", "renanya-pfalz", "mainz"), "Rheinland-Pfalz eyalet hükümeti, Mainz"),
    _t("oper_koeln", "Oper Köln", "place", "Oper Köln, Frontalansicht mit Offenbachplatz-8419.jpg",
       ("opera*", "oper*", "tiyatro*", "schauspiel*"), "Köln Operası", requires=("köln",)),
    _t("freiburg_stadium", "Europa-Park Stadion", "place",
       "Europa Park Stadion in Freiburg von der Georges-Köhler-Allee gesehen 8.jpg",
       ("sc freiburg", "freiburg"), "SC Freiburg'un stadyumu, Freiburg"),
    _t("riksdag", "Riksdagshuset", "place", "Riksdagshuset i Stockholm.jpg",
       ("isveç", "schweden", "stockholm", "riksdag"), "İsveç parlamentosu, Stockholm"),
    _t("sanaa", "Sanaa", "place", "San'a03 flickr.jpg",
       ("yemen", "jemen", "husi*", "huthi*", "sanaa", "sana"), "Yemen'in başkenti Sana"),
    _t("kyiv", "Kiew", "place", "Kyiv (234807751).jpeg",
       ("ukrayna", "ukraine", "kiev", "kiew", "kyiv"), "Kiev, Ukrayna"),
    _t("tehran", "Teheran", "place", "North of tehran.jpg",
       ("iran", "tahran", "teheran"), "Tahran, İran"),
    _t("moscow", "Moskau", "place", "Saint Basil's Cathedral and the Red Square.jpg",
       ("moskova", "moskau", "kremlin"), "Moskova, Kızıl Meydan"),
    _t("brasilia", "Brasília", "place", "Planalto Central (cropped).jpg",
       ("brezilya", "brasilien", "brasília", "brasilia"), "Brasília, Brezilya"),
    _t("spain_parliament", "Congreso de los Diputados", "place", "Palacio de los Diputados.jpg",
       ("parlamento*", "parlament*", "meclis*"), "İspanya parlamentosu, Madrid", requires=_SPAIN),
    _t("madrid", "Madrid", "place", "Madrid (38624991251).jpg", _SPAIN, "Madrid, İspanya"),
    _t("paris", "Paris", "place",
       "La Tour Eiffel vue de la Tour Saint-Jacques, Paris août 2014 (2).jpg",
       _FRANCE, "Paris, Fransa"),
    _t("hannover_berlin", "Schnellfahrstrecke Hannover–Berlin", "place",
       "ICE 1 Hannover-Berlin Gardelegen.jpg", ("hannover-berlin",),
       "Hannover–Berlin hızlı tren hattı"),
    # Recurring topics.
    _t("spain_housing", "Manifestación por la vivienda", "topic",
       "26S-Manifestación por la vivienda--09.jpg",
       ("konut*", "tahliye*", "wohnung*", "zwangsräumung*", "vivienda"),
       "İspanya'da konut protestosu", requires=_SPAIN),
    _t("france_school", "Lycée Turgot", "topic", "Lycée Turgot, Paris (façade).jpg",
       ("okul*", "öğrenci*", "schule*", "schüler*", "lycée*"), "Paris'te bir lise",
       requires=_FRANCE),
    _t("against_far_right", "Demonstration gegen Rechtsextremismus", "topic",
       "Demonstration gegen Rechtsextremismus in Frankfurt am 20. Januar 2024.png",
       ("aşırı sağ", "sağcılığa karşı", "gegen rechts", "rechtsextremismus"),
       "Aşırı sağa karşı gösteri, Frankfurt (2024)"),
    _t("oil", "Öltanker", "topic", "Supertanker AbQaiq.jpg",
       ("petrol*", "erdöl*", "rohöl*", "ölpreis*", "opec"), "Petrol tankeri"),
    _t("fuel", "Tankstelle", "topic",
       "Stuttgart 2008 - RAN Tankstelle Preisangabe - by-RaBoe 001.jpg",
       ("tankrabat*", "yakıt*", "benzin*", "kraftstoff*", "spritpreis*", "tankstelle*"),
       "Akaryakıt istasyonunda fiyat tabelası"),
    _t("card_payment", "Kontaktloses Bezahlen", "topic",
       "Two debit cards overlapping (2025-08-25).jpg",
       ("elektronik ödeme", "kartla ödeme", "kartenzahlung", "bargeldlos*", "kontaktlos*"),
       "Banka kartları"),
    _t("pension", "Deutsche Rentenversicherung", "topic",
       "2005-09-29, Stralsund, Logo Deutsche Rentenversicherung am Gebäude der Deutschen "
       "Rentenversicherung Bund.jpg",
       ("emeklilik*", "rentenreform*", "rentenversicherung*", "rente"),
       "Alman Emeklilik Sigortası binası"),
    _t("organ_donation", "Organspendeausweis", "topic", "Organspendeausweis kugelschreiber.JPG",
       ("organ bağış*", "organspende*"), "Organ bağışı kartı"),
    _t("care", "Pflegedienst", "topic", "Medizinischer Pflegedienst Mannheim-Käfertal.jpg",
       ("bakım sigortası*", "bakıma muhtaç*", "bakım ihtiyacı*", "pflegeversicherung*",
        "pflegebedürftig*", "pflegereform*", "pflegeheim*"),
       "Bakım hizmeti"),
    _t("health", "Krankenhaus", "topic", "Hospital room ubt.jpeg",
       ("sağlık reformu*", "sağlık sigortası*", "hastane*", "gesundheitsreform*",
        "krankenkasse*", "krankenhaus*"),
       "Hastane odası"),
    _t("rent", "Mietshaus", "topic", "Storchmühlenweg-Schobersmühlenweg Erfurt.JPG",
       ("mietpreisbremse", "kiracı*", "kira", "kiralık*", "miete*", "mieter*"),
       "Kiralık konutlar"),
    _t("galeria", "Galeria Kaufhof", "topic", "Galeria Kaufhof Neuss 2023-04-20 07-52-45.jpg",
       ("galleria", "galeria", "kaufhof", "karstadt"), "Galeria mağazası"),
)


def _s(key, label, kind, file, aliases, caption, requires=()):
    return CollectionEntry(
        key, label, kind, file, tuple(aliases), caption, tuple(requires), prominent=True
    )


#: Generic symbolic pictures for the newsroom only (``select_entry(symbolic=True)``):
#: a topic word in the headline or lede, never one deep in the body.
TOPIC_SYMBOLS: tuple[CollectionEntry, ...] = (
    _s("sym_retail", "Black Friday", "topic", "Black Friday 2015 Cerdanyola.jpg",
       ("black friday", "cyber monday", "einzelhandel*", "perakende*"),
       "Mağaza vitrininde indirim afişleri"),
    _s("sym_it_security", "HTTPS", "topic", "Https Browser (66747481).jpeg",
       ("sicherheitslücke*", "güvenlik açığı*", "cyberangriff*", "hackerangriff*",
        "siber saldırı*", "hacker*", "bsi", "php", "datenleck*", "veri sızıntı*"),
       "Tarayıcıda şifreli bağlantı simgesi"),
    _s("sym_union", "IG Metall Warnstreik", "topic",
       "Witten - IG Metall Warnstreik 2012 08 ies.JPG",
       ("ig metall", "warnstreik*", "tarifverhandlung*", "tarifeinigung*", "tarifabschluss*",
        "tarifstreit*", "toplu sözleşme*", "grev*", "sendika*", "gewerkschaft*"),
       "IG Metall uyarı grevi, Witten"),
    _s("sym_car_factory", "Ford", "topic", "Besuch bei Ford in Köln.jpg",
       ("autoindustrie*", "autobauer*", "automobilindustrie*", "autowerk*", "otomotiv*",
        "otomobil sektör*", "otomobil fabrika*", "ford", "volkswagen", "vw", "mercedes",
        "mercedes-benz", "bmw", "tesla"),
       "Otomobil fabrikasında üretim hattı"),
    _s("sym_court", "Voorzittershamer", "topic", "Voorzittershamer.jpg",
       ("prozess", "prozessauftakt", "gericht*", "landgericht*", "urteil*", "angeklagt*",
        "mahkeme*", "dava*", "sanık*", "hapis cezası*", "ömür boyu hapis*", "yargılan*"),
       "Hakim tokmağı"),
    _s("sym_bverfg", "Bundesverfassungsgericht", "place", "Bundesverfassungsgericht.jpg",
       ("bundesverfassungsgericht*", "federal anayasa mahkemesi"),
       "Federal Anayasa Mahkemesi, Karlsruhe"),
    _s("sym_eu_commission", "Berlaymont", "place",
       "Bruxelles - Commission Européenne Berlaymont (23191436909).jpg",
       ("eu-kommission", "europäische kommission", "ab komisyonu", "avrupa komisyonu"),
       "Avrupa Komisyonu binası, Brüksel"),
    _s("sym_eugh", "European Court of Justice", "place",
       "European Court of Justice (ECJ) in Luxembourg with flags 0017 (1674479483).jpg",
       ("eugh", "europäischer gerichtshof", "europäischen gerichtshof", "ab adalet divanı",
        "avrupa birliği adalet divanı"),
       "AB Adalet Divanı, Lüksemburg"),
    _s("sym_eu_parliament", "European Parliament", "place",
       "European Parliament Strasbourg Hemicycle - Diliff.jpg",
       ("europaparlament*", "eu-parlament*", "europäische parlament*", "europäischen parlament*",
        "ab parlamentosu", "avrupa parlamentosu"),
       "Avrupa Parlamentosu genel kurul salonu, Strazburg"),
    _s("sym_bundesrat", "Bundesrat", "place", "Bundesrat Gebäude, Berlin, Leipziger Strasse.jpg",
       ("bundesrat*", "federal konsey*"),
       "Federal Konsey (Bundesrat) binası, Berlin",
       requires=("länder", "bundesländer", "eyalet*", "deutschland", "almanya")),
    _s("sym_stock_exchange", "Frankfurt Stock Exchange", "topic", "Frankfurt Stock Exchange.jpg",
       ("börse*", "aktie*", "aktienkurs*", "dax", "borsa*", "hissesi", "hisseler*",
        "hisse senedi*"),
       "Frankfurt Borsası işlem salonu"),
    _s("sym_winter", "Winter", "topic", "J39 210 Fritz-Siemon-Straße 17–23, Winter 2021.jpg",
       ("glätte", "glatteis", "schneefall*", "schneechaos", "wintereinbruch", "buzlanma*",
        "kar yağış*", "kar ve buz*"),
       "Karla kaplı bir cadde"),
    _s("sym_football", "soccer ball", "topic",
       "Adidas soccer ball on a grass pitch (Unsplash).jpg",
       ("bundesliga*", "fußball*", "futbol*", "nationalmannschaft", "milli takım*", "dfb",
        "champions league", "şampiyonlar ligi", "uluslar ligi", "nations league"),
       "Çimde bir futbol topu"),
    _s("sym_police", "Polizei", "topic", "VW Passat Polizei Norderney.jpg",
       ("polizei*", "polis*", "razzia*", "festnahme*", "festgenommen", "gözaltı*"),
       "Alman polisine ait bir devriye aracı"),
    _s("sym_labour", "Agentur für Arbeit", "topic",
       "Agentur für Arbeit, jobcenter im Landkreis Celle, Logos und Embleme am Gebäude "
       "Georg-Wilhelm-Straße 14 in 29223 Celle.jpg",
       ("arbeitslos*", "arbeitsagentur", "bundesagentur für arbeit", "jobcenter", "bürgergeld",
        "arbeitsmarkt*", "işsiz*", "iş ajansı", "iş piyasası*"),
       "Federal İş Ajansı (Agentur für Arbeit) tabelası"),
    _s("sym_autobahn", "Autobahn", "topic",
       "Dülmen, Autobahn 43, ehemaliger Notlandeplatz -- 2019 -- 2735.jpg",
       ("autobahn*", "otoyol*", "maut*", "geçiş ücreti*"),
       "Almanya'da bir otoyol"),
    _s("sym_power", "power lines", "topic",
       "Romania-Transilvania-High-voltage traction power lines-02ASD.jpg",
       ("strompreis*", "stromsteuer*", "stromnetz*", "elektrik vergisi*", "elektrik fiyat*",
        "ökostrom*", "erneuerbare energie*", "yenilenebilir enerji*", "energiewende",
        "enerji fiyat*"),
       "Yüksek gerilim hattı"),
    _s("sym_money", "Euro", "topic",
       "Euro-Geld auf Scheinen und Banknoten - 1 Euro Fokus mit Stapel.jpg",
       ("bundeshaushalt*", "haushaltsentwurf*", "haushaltsausschuss*", "bütçe*", "schulden*",
        "borç*", "inflation*", "enflasyon*"),
       "Euro banknot ve madeni paralar"),
    _s("sym_bundeswehr", "Bundeswehr", "topic", "TPz Fuchs Fliegerhorst Büchel.jpg",
       ("bundeswehr", "wehrpflicht", "wehrdienst", "zorunlu askerlik", "alman ordusu"),
       "Bundeswehr'e ait zırhlı araç"),
    _s("sym_ai", "data center", "topic", "BalticServers data center.jpg",
       ("künstliche intelligenz", "ki-*", "yapay zek*", "rechenzentr*", "veri merkez*",
        "nvidia", "çip*", "chiphersteller*"),
       "Bir veri merkezinde sunucular"),
)

#: Persons outrank places and topics at the same position: a story about a
#: politician gets the politician, not the building they spoke in.
_KIND_WEIGHT = {"person": 2, "place": 1, "topic": 1}


def normalize(text: str) -> str:
    text = text.replace("İ", "i").replace("’", "'").replace("–", "-").replace("—", "-")
    text = unicodedata.normalize("NFC", text.lower()).replace("\u0307", "")
    return text


def _pattern(alias: str) -> re.Pattern[str]:
    if alias.endswith("*"):
        return re.compile(r"(?<!\w)" + re.escape(alias[:-1]))
    return re.compile(r"(?<!\w)" + re.escape(alias) + r"(?!\w)")


@cache
def _compiled(entry: CollectionEntry) -> tuple[tuple[re.Pattern[str], ...], ...]:
    return (
        tuple(_pattern(normalize(alias)) for alias in entry.aliases),
        tuple(_pattern(normalize(alias)) for alias in entry.requires),
    )


def match_collection(
    fields: Sequence[tuple[str, int]],
    extra: Sequence[CollectionEntry] = (),
) -> CollectionEntry | None:
    """The entry that best depicts a story, from ``(text, weight)`` fields.

    Higher weights mark more prominent text (headline over body). The best
    entry is the one found in the most prominent field, persons first, then
    entries with a context condition, then the earliest mention.
    """
    texts = [(normalize(text or ""), weight) for text, weight in fields]
    everything = " ".join(text for text, _ in texts)
    best: tuple | None = None
    best_entry: CollectionEntry | None = None
    for entry in (*COLLECTION, *extra):
        aliases, requires = _compiled(entry)
        if requires and not any(p.search(everything) for p in requires):
            continue
        for text, weight in texts:
            if entry.prominent and weight < 2:
                continue
            positions = [m.start() for p in aliases if (m := p.search(text))]
            if not positions:
                continue
            rank = (weight * _KIND_WEIGHT[entry.kind], bool(requires), -min(positions))
            if best is None or rank > best:
                best, best_entry = rank, entry
            break
    return best_entry


def persons_named(text: str) -> list[CollectionEntry]:
    """Curated people named in *text*, in order of first mention."""
    normalized = normalize(text or "")
    found = []
    for entry in COLLECTION:
        if entry.kind != "person":
            continue
        aliases, requires = _compiled(entry)
        if requires and not any(p.search(normalized) for p in requires):
            continue
        positions = [m.start() for p in aliases if (m := p.search(normalized))]
        if positions:
            found.append((min(positions), entry))
    return [entry for _, entry in sorted(found, key=lambda row: row[0])]


def requirement_for(entry: CollectionEntry) -> MediaRequirement:
    return MediaRequirement(subject=entry.label, role=entry.role, caption=entry.caption)


# -- automatic growth -------------------------------------------------------

WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"

#: Capitalised at a sentence start or as German nouns, never a first name.
_NOT_A_FIRST_NAME = frozenset(
    """
    der die das dem den des ein eine einer eines im am an auf aus bei mit nach
    von vom zum zur für über unter vor in und oder aber auch nun heute gestern
    bundeskanzler kanzler präsident präsidentin ministerin minister
    ministerpräsident ministerpräsidentin chef chefin herr frau sprecher
    sprecherin bundesminister bundesministerin cumhurbaşkanı başbakan bakan
    başkanı başkan sayın
    """.split()
)
_PARTICLES = frozenset({"von", "van", "de", "da", "der", "den", "di", "du", "le", "la"})
_WORD = re.compile(r"[^\W\d_][\w-]*")
_IMAGE_FILE = (".jpg", ".jpeg", ".png", ".webp")
#: Description words that say nothing about *which* namesake is meant.
_GENERIC_DESCRIPTION = frozenset(
    """
    und der die das des von vom seit bis für mit ehemaliger ehemalige ehem mdb
    mdl mdep geboren person politiker politikerin the and of former politician
    born
    """.split()
)
#: How long a name is trusted before Wikidata is asked again.
_CACHE_TTL = timedelta(days=30)


def candidate_names(text: str) -> list[str]:
    """Adjacent capitalised words that could be a person's full name.

    Deliberately generous: Wikidata and the story context decide.
    """
    words = [(m.group(0).split("'")[0], m.start(), m.end()) for m in _WORD.finditer(text or "")]
    words = [(w.rstrip("-"), s, e) for w, s, e in words]
    names: list[str] = []
    for i, (first, _, end) in enumerate(words):
        if not first[:1].isupper() or first.lower() in _NOT_A_FIRST_NAME or len(first) < 2:
            continue
        parts, last_end = [first], end
        for word, start, word_end in words[i + 1 : i + 4]:
            if text[last_end:start].strip():
                break
            if word.lower() in _PARTICLES and word[:1].islower():
                parts.append(word)
                last_end = word_end
                continue
            if word[:1].isupper() and len(word) >= 2:
                parts.append(word)
                name = " ".join(parts)
                if name not in names:
                    names.append(name)
            break
    return names


def description_terms(description: str) -> tuple[str, ...]:
    """Words of a Wikidata description that can tie a namesake to a story."""
    terms: list[str] = []
    for word in re.findall(r"[\w-]+", normalize(description)):
        for part in {word, *word.split("-")}:
            if (
                len(part) < 3
                or part.isdigit()
                or part in _GENERIC_DESCRIPTION
                or part.startswith("deutsch")
                or re.search(r"isch(e[nrs]?)?$", part)
                or part in terms
            ):
                continue
            terms.append(part)
    return tuple(terms)


def _term_pattern(term: str) -> re.Pattern[str]:
    # Compound tolerant: "Fußballspieler" fits a story about "Fußball".
    return _pattern(f"{term[:6]}*" if len(term) >= 6 else term)


def fits_context(terms: Sequence[str], context: str) -> bool:
    return any(_term_pattern(term).search(context) for term in terms)


class WikidataPortraitLookup:
    """Finds portraits of people the curated collection does not know yet.

    For a name it records every human on Wikidata with exactly that label and a
    portrait (P18), with the words of their description. Which of them a story
    means is decided per story by :func:`select_entry`. Results persist in
    ``cache_path``, so the collection grows with every new name and Wikidata is
    asked about each name at most once a month.
    """

    def __init__(
        self,
        fetcher,
        cache_path: str | Path,
        *,
        api_url: str = WIKIDATA_API_URL,
        max_lookups: int = 6,
        max_place_lookups: int = 4,
        pause_seconds: float = 1.0,
        now=lambda: datetime.now(UTC),
        sleep=time.sleep,
    ) -> None:
        self.fetcher = fetcher
        self.cache_path = Path(cache_path)
        self.api_url = api_url
        self.max_lookups = max_lookups
        self.max_place_lookups = max_place_lookups
        self.pause_seconds = pause_seconds
        self.now = now
        self.sleep = sleep
        self._remaining = max_lookups
        self._places_remaining = max_place_lookups
        try:
            self._cache: dict = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._cache = {}

    def reset_budget(self) -> None:
        self._remaining = self.max_lookups
        self._places_remaining = self.max_place_lookups

    def place(self, name: str) -> dict | None:
        """The town or region Wikidata knows by exactly *name*, with its photo."""
        key = f"place:{normalize(name)}"
        row = self._cache.get(key)
        if row is not None and self.now() - datetime.fromisoformat(row["checked_at"]) < _CACHE_TTL:
            return row["place"]
        if self._places_remaining <= 0:
            return row["place"] if row else None
        self._places_remaining -= 1
        try:
            found = self._resolve_place(name)
        except Exception as exc:  # noqa: BLE001 - a failed lookup means no picture
            logger.warning("Wikidata place lookup for %r failed: %s", name, exc)
            return row["place"] if row else None
        self._cache[key] = {"place": found, "checked_at": self.now().isoformat()}
        self._save()
        return found

    def candidates(self, name: str) -> list[dict]:
        key = normalize(name)
        row = self._cache.get(key)
        if row is not None and self.now() - datetime.fromisoformat(row["checked_at"]) < _CACHE_TTL:
            return row["candidates"]
        if self._remaining <= 0:
            return row["candidates"] if row else []
        self._remaining -= 1
        try:
            found = self._resolve(name)
        except Exception as exc:  # noqa: BLE001 - a failed lookup means no picture
            logger.warning("Wikidata lookup for %r failed: %s", name, exc)
            return row["candidates"] if row else []
        self._cache[key] = {"candidates": found, "checked_at": self.now().isoformat()}
        self._save()
        return found

    def _get(self, params: dict) -> dict:
        self.sleep(self.pause_seconds)
        document = self.fetcher.fetch(f"{self.api_url}?{urlencode(params)}")
        return json.loads(document.text or document.body.decode("utf-8"))

    def _resolve(self, name: str) -> list[dict]:
        wanted = normalize(name)
        found = self._get(
            {
                "action": "wbsearchentities",
                "search": name,
                "language": "de",
                "uselang": "de",
                "type": "item",
                "limit": "10",
                "format": "json",
            }
        ).get("search", [])
        ids = [
            row["id"]
            for row in found
            if wanted
            in {normalize(row.get("label", "")), normalize(row.get("match", {}).get("text", ""))}
        ]
        if not ids:
            return []
        entities = self._get(
            {
                "action": "wbgetentities",
                "ids": "|".join(ids),
                "props": "claims|labels|descriptions",
                "languages": "de|en",
                "format": "json",
            }
        ).get("entities", {})
        people = []
        for qid in ids:
            entity = entities.get(qid) or {}
            claims = entity.get("claims", {})
            is_human = any(
                (claim.get("mainsnak", {}).get("datavalue", {}).get("value") or {}).get("id")
                == "Q5"
                for claim in claims.get("P31", [])
            )
            portraits = claims.get("P18") or []
            if not is_human or not portraits:
                continue
            file_name = portraits[0].get("mainsnak", {}).get("datavalue", {}).get("value", "")
            if not file_name.lower().endswith(_IMAGE_FILE):
                continue
            labels, descriptions = entity.get("labels", {}), entity.get("descriptions", {})
            description = " ".join(
                (descriptions.get(lang) or {}).get("value", "") for lang in ("de", "en")
            )
            people.append(
                {
                    "qid": qid,
                    "label": (labels.get("de") or labels.get("en") or {}).get("value") or name,
                    "file": file_name,
                    "description": description.strip(),
                    "terms": list(description_terms(description)),
                }
            )
        return people

    def _resolve_place(self, name: str) -> dict | None:
        wanted = normalize(name)
        found = self._get(
            {
                "action": "wbsearchentities",
                "search": name,
                "language": "de",
                "uselang": "de",
                "type": "item",
                "limit": "5",
                "format": "json",
            }
        ).get("search", [])
        # Only the most prominent item of that name: a surname that is also a
        # village must not turn a politician's story into a village photo.
        row = None
        for item in found:
            matched = normalize(item.get("match", {}).get("text", ""))
            if wanted in {normalize(item.get("label", "")), matched}:
                row = item
                break
        if row is None:
            return None
        qid = row["id"]

        # Per property: a country's full entity is larger than the fetch limit.
        def values(prop: str) -> list:
            claims = self._get(
                {"action": "wbgetclaims", "entity": qid, "property": prop, "format": "json"}
            ).get("claims", {})
            return [
                claim.get("mainsnak", {}).get("datavalue", {}).get("value")
                for claim in claims.get(prop, [])
            ]

        # Countries (ISO code) are too broad for one symbolic photo.
        if values("P297") or not values("P625"):
            return None
        population = max(
            (abs(float((v or {}).get("amount", 0) or 0)) for v in values("P1082")), default=0
        )
        if population < _MIN_PLACE_POPULATION:
            return None
        file_name = next((v for v in values("P18") if isinstance(v, str)), "")
        if not file_name.lower().endswith(_IMAGE_FILE):
            return None
        return {"qid": qid, "label": row.get("label") or name, "file": file_name}

    def _save(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.cache_path.with_suffix(self.cache_path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(self._cache, ensure_ascii=False, indent=1, sort_keys=True),
            encoding="utf-8",
        )
        temporary.replace(self.cache_path)


#: Smaller places share their names with surnames too often.
_MIN_PLACE_POPULATION = 20_000


def place_names(text: str) -> list[str]:
    """Capitalised words that could name a town or region; Wikidata decides."""
    names: list[str] = []
    for match in _WORD.finditer(text or ""):
        word = match.group(0).split("'")[0].rstrip("-")
        if len(word) < 3 or not word[:1].isupper() or word.lower() in _NOT_A_FIRST_NAME:
            continue
        if word not in names:
            names.append(word)
    return names


def _learned_place_entry(place: dict) -> CollectionEntry:
    return CollectionEntry(
        key=f"wikidata:{place['qid']}",
        label=place["label"],
        kind="place",
        commons_file=place["file"],
        aliases=(normalize(place["label"]),),
        caption_tr=place["label"],
    )


def _learned_entry(person: dict) -> CollectionEntry:
    return CollectionEntry(
        key=f"wikidata:{person['qid']}",
        label=person["label"],
        kind="person",
        commons_file=person["file"],
        aliases=(normalize(person["label"]),),
        caption_tr=person["label"],
    )


def select_entry(
    fields: Sequence[tuple[str, int]],
    lookup: WikidataPortraitLookup | None = None,
    *,
    exclude: Sequence[str] = (),
    symbolic: bool = False,
) -> CollectionEntry | None:
    """Best picture for a story: the collection first, then people it names.

    A person found on Wikidata is used only if exactly one human of that name
    has a portrait *and* a description that fits the story. Two namesakes, or
    one whose description has nothing to do with the story, mean no picture:
    the wrong face is worse than none.

    With *symbolic*, the generic :data:`TOPIC_SYMBOLS` take part, and a story
    nothing else matched gets a photo of a town or region its headline names.
    """
    symbols = TOPIC_SYMBOLS if symbolic else ()
    entry = match_collection(fields, extra=symbols)
    if lookup is None or (entry is not None and entry.kind == "person"):
        return entry
    context = normalize(" ".join(text or "" for text, _ in fields))
    known = {alias for item in COLLECTION if item.kind == "person" for alias in item.aliases}
    # The reporter is named in the story but is not what it is about.
    known |= {normalize(name) for name in exclude if name}
    lookup.reset_budget()
    learned: list[CollectionEntry] = []
    for text, _ in sorted(fields, key=lambda field: -field[1]):
        for name in candidate_names(text):
            if normalize(name) in known or any(e.label == name for e in learned):
                continue
            fitting = [p for p in lookup.candidates(name) if fits_context(p["terms"], context)]
            if len(fitting) == 1:
                learned.append(_learned_entry(fitting[0]))
    result = match_collection(fields, extra=(*symbols, *learned)) if learned else entry
    if result is None and symbolic:
        result = _headline_place(fields, lookup, known)
    return result


def _headline_place(
    fields: Sequence[tuple[str, int]], lookup: WikidataPortraitLookup, known: set[str]
) -> CollectionEntry | None:
    top = max((weight for _, weight in fields), default=0)
    for text, weight in fields:
        if weight != top:
            continue
        for name in place_names(text):
            if normalize(name) in known:
                continue
            place = lookup.place(name)
            if place is not None:
                return _learned_place_entry(place)
    return None


def media_usage(session) -> dict[str, int]:
    """How many approved newsroom pictures use each catalogue file."""
    from sqlalchemy import func

    from btcedu.models.media_rights import MediaSourceOffer, MediaUseDecision, MediaUseStatus

    rows = (
        session.query(MediaSourceOffer.offer_key, func.count(MediaUseDecision.id))
        .join(MediaUseDecision, MediaUseDecision.media_source_offer_id == MediaSourceOffer.id)
        .filter(MediaUseDecision.status == MediaUseStatus.APPROVED.value)
        .group_by(MediaSourceOffer.offer_key)
        .all()
    )
    return {key: count for key, count in rows}


# Not a photograph of the person, or a photograph of something about them.
_NOT_A_PHOTO_OF = re.compile(
    r"signatur|unterschrift|logo|wappen|coat of arms|karikatur|caricature|cartoon|graffiti"
    r"|plakat|poster|banner|meme|grave|grab|mural|statue|wax|sticker|flag",
    re.IGNORECASE,
)
_depicted_cache: dict[str, tuple[MediaCandidate, ...]] = {}


def _person_qid(
    fetcher, entry: CollectionEntry, api_url: str, commons_api_url: str
) -> str | None:
    """The Wikidata item of the person the entry's pinned portrait shows.

    Namesakes are common (a chemist is also called Friedrich Merz), so the
    portrait decides: whom Commons says it depicts, else the namesake whose
    Wikidata image it is, else the only namesake with an image at all.
    """
    if entry.key.startswith("wikidata:"):
        return entry.key.split(":", 1)[1]
    pinned = f"File:{entry.commons_file}"
    media = json.loads(
        _fetch_text(
            fetcher,
            f"{commons_api_url}?"
            + urlencode(
                {
                    "action": "wbgetentities",
                    "sites": "commonswiki",
                    "titles": pinned,
                    "format": "json",
                }
            ),
        )
    ).get("entities", {})
    depicted = {
        (claim.get("mainsnak", {}).get("datavalue", {}).get("value") or {}).get("id")
        for item in media.values()
        for claim in (item.get("statements") or {}).get("P180", [])
    } - {None}
    wanted = normalize(entry.label)
    found = json.loads(
        _fetch_text(
            fetcher,
            f"{api_url}?"
            + urlencode(
                {
                    "action": "wbsearchentities",
                    "search": entry.label,
                    "language": "de",
                    "type": "item",
                    "limit": "10",
                    "format": "json",
                }
            ),
        )
    ).get("search", [])
    ids = [row["id"] for row in found if normalize(row.get("label", "")) == wanted]
    if not ids:
        return None
    entities = json.loads(
        _fetch_text(
            fetcher,
            f"{api_url}?"
            + urlencode(
                {
                    "action": "wbgetentities",
                    "ids": "|".join(ids),
                    "props": "claims",
                    "format": "json",
                }
            ),
        )
    ).get("entities", {})

    def _values(qid: str, prop: str) -> list:
        return [
            claim.get("mainsnak", {}).get("datavalue", {}).get("value")
            for claim in (entities.get(qid) or {}).get("claims", {}).get(prop, [])
        ]

    humans = [qid for qid in ids if any((v or {}).get("id") == "Q5" for v in _values(qid, "P31"))]
    by_depiction = [qid for qid in humans if qid in depicted]
    if len(by_depiction) == 1:
        return by_depiction[0]
    file_key = normalize(entry.commons_file.replace("_", " "))
    by_image = [
        qid
        for qid in humans
        if any(normalize(str(v).replace("_", " ")) == file_key for v in _values(qid, "P18"))
    ]
    if len(by_image) == 1:
        return by_image[0]
    with_image = [qid for qid in humans if _values(qid, "P18")]
    # Two people of the same name and nothing to tell them apart: no picture.
    return with_image[0] if len(with_image) == 1 else None


def _fetch_text(fetcher, url: str) -> str:
    document = fetcher.fetch(url)
    return document.text or document.body.decode("utf-8")


def _occasion(title: str) -> str:
    """Files of one photo series differ only in their numbers."""
    return re.sub(r"[\d\W_]+", " ", title).strip().casefold()


def depicted_photos(
    fetcher,
    entry: CollectionEntry,
    *,
    commons_api_url: str = "https://commons.wikimedia.org/w/api.php",
    wikidata_api_url: str = WIKIDATA_API_URL,
    qid: str | None = None,
) -> tuple[MediaCandidate, ...]:
    """Further photographs of a person, one per occasion, best first.

    Commons files whose structured data says they depict (P180) this person and
    whose title names them. Category membership is not enough: a politician's
    category also holds protest banners and parade crowds.
    """
    if entry.kind != "person":
        return ()
    if entry.key in _depicted_cache:
        return _depicted_cache[entry.key]
    qid = qid or _person_qid(fetcher, entry, wikidata_api_url, commons_api_url)
    if qid is None:
        _depicted_cache[entry.key] = ()
        return ()
    payload = json.loads(
        _fetch_text(
            fetcher,
            f"{commons_api_url}?"
            + urlencode(
                {
                    "action": "query",
                    "format": "json",
                    "formatversion": "2",
                    "generator": "search",
                    "gsrsearch": f"haswbstatement:P180={qid} filetype:bitmap",
                    "gsrnamespace": "6",
                    "gsrlimit": "50",
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime|extmetadata|user",
                    "iiurlwidth": str(THUMB_WIDTH),
                }
            ),
        )
    )
    provider = WikimediaCommonsProvider(fetcher)
    surname = normalize(entry.label.split()[-1])
    # A decade-old photo shows someone noticeably younger than the news is about.
    oldest = datetime.now(UTC) - timedelta(days=3653)
    ranked = []
    seen: set[str] = set()
    for page in payload.get("query", {}).get("pages", []) or []:
        candidate = provider._to_candidate(page)
        if candidate is None or candidate.mime_type not in ("image/jpeg", "image/png"):
            continue
        if (candidate.width or 0) < 1000:
            continue
        title = normalize(candidate.title)
        context = f"{candidate.title} {candidate.metadata.get('Categories', '')}"
        if surname not in title or _NOT_A_PHOTO_OF.search(context):
            continue
        captured = candidate.captured_at
        if captured is not None and captured.tzinfo is None:
            captured = captured.replace(tzinfo=UTC)
        if captured is not None and captured < oldest:
            continue
        occasion = _occasion(candidate.title)
        if occasion in seen:
            continue
        seen.add(occasion)
        info = (page.get("imageinfo") or [{}])[0]
        thumb = info.get("thumburl")
        candidate = MediaCandidate(
            **{
                **candidate.__dict__,
                "file_url": thumb or candidate.file_url,
                "width": info.get("thumbwidth") or candidate.width,
                "height": info.get("thumbheight") or candidate.height,
                "byte_size": None if thumb else candidate.byte_size,
                "depicted_subject": entry.label,
            }
        )
        # Group shots last, then dated before undated, newest first.
        group = len(re.findall(r",| - | and | und | ve ", candidate.title)) >= 2
        newest = -(captured.timestamp() if captured else 0.0)
        ranked.append((group, captured is None, newest, candidate))
    ranked.sort(key=lambda row: row[:3])
    _depicted_cache[entry.key] = tuple(row[3] for row in ranked)
    return _depicted_cache[entry.key]


# A card photo of a meeting or visit suggests an encounter the story never reported.
_WITH_OTHERS = re.compile(
    r"(?<!\w)(and|und|with|mit|meets?|meeting|trifft|treffen|bilateral|visit\w*|besuch\w*"
    r"|encontro|hosts?|talks?|interview\w*|swears|summit|gipfel|participat\w*|attend\w*"
    r"|together)(?!\w)|&",
    re.IGNORECASE,
)


def _shows_alone(entry: CollectionEntry, candidate: MediaCandidate) -> bool:
    title = candidate.title
    if _WITH_OTHERS.search(title) or title.count(",") >= 2:
        return False
    return all(other.key == entry.key for other in persons_named(title))


class CollectionCommonsProvider(WikimediaCommonsProvider):
    """Resolves a collection label to its pinned Commons file, never a free search."""

    name = "wikimedia_commons_collection"

    def __init__(
        self,
        fetcher,
        *,
        extra: Sequence[CollectionEntry] = (),
        library=None,
        usage: dict[str, int] | None = None,
        **kwargs,
    ):
        super().__init__(fetcher, **kwargs)
        self.extra = tuple(extra)
        #: Local media library and per-file use counts: with both, the least
        #: used of the entry's cleared photos is offered instead of the pin.
        self.library = library
        self.usage = dict(usage or {})

    def search(self, query: str, *, limit: int) -> tuple[MediaCandidate, ...]:
        entry = next(
            (item for item in (*COLLECTION, *TOPIC_SYMBOLS, *self.extra) if item.label == query),
            None,
        )
        if entry is None:
            return ()
        if self.library is not None and self.library.known(entry.key):
            pool = [
                candidate
                for candidate, _, role in self.library.photos(entry.key)
                if role == "pinned" or _shows_alone(entry, candidate)
            ]
            if pool:
                # Pinned photo first in the pool, so it wins a tie.
                order = {candidate.offer_key: i for i, candidate in enumerate(pool)}
                return (
                    min(
                        pool,
                        key=lambda c: (self.usage.get(c.offer_key, 0), order[c.offer_key]),
                    ),
                )
        params = {
            "action": "query",
            "format": "json",
            "formatversion": "2",
            "titles": f"File:{entry.commons_file}",
            "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata|user",
            "iiurlwidth": str(THUMB_WIDTH),
        }
        document = self.fetcher.fetch(f"{self.api_url}?{urlencode(params)}")
        try:
            payload = json.loads(document.text or document.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise MediaCatalogError("Commons returned an unreadable response") from exc
        pages = payload.get("query", {}).get("pages", []) or []
        candidates = []
        for page in pages:
            candidate = self._to_candidate(page)
            if candidate is None:
                continue
            info = (page.get("imageinfo") or [{}])[0]
            thumb = info.get("thumburl")
            candidates.append(
                MediaCandidate(
                    **{
                        **candidate.__dict__,
                        "file_url": thumb or candidate.file_url,
                        "width": info.get("thumbwidth") or candidate.width,
                        "height": info.get("thumbheight") or candidate.height,
                        "byte_size": None if thumb else candidate.byte_size,
                        "depicted_subject": entry.label,
                    }
                )
            )
        return tuple(candidates[: max(1, limit)])
