"""Regroupement des doublons probables (règle R5).

Une même offre est souvent publiée plusieurs fois :
    - sur plusieurs sites, avec un titre et un nom d'entreprise un peu différents :
        "Data Engineer (H / F)" chez "Servier France"   (LinkedIn)
        "Data Engineer H/F"     chez "Servier"          (HelloWork)
    - sur le même site, republiée quelques jours plus tard avec un nouveau lien ;
    - par un cabinet ou un agrégateur sous son propre nom (« Jobs via eFinancial »,
      « L'Usine Nouvelle »), ou sans entreprise (France Travail : "92 - Nanterre").

Deux offres sont des doublons probables si :
    1. leurs titres nettoyés sont très proches (similarité >= 0,90), et
    2. ils ne diffèrent pas par un mot qui change le poste (stage, senior, lead...), et
    3. soit leur entreprise est la même une fois nettoyée                 (règle A),
       soit l'entreprise diffère ou manque mais leurs descriptions se
       recouvrent largement (>= 0,5 ; >= 0,7 si le titre fait 1-2 mots)   (règle B).

Les doublons forment des GROUPES, limités dans le temps : une offre rejoint un groupe
seulement si elle est publiée à 7 jours ou moins de la PREMIÈRE offre du groupe.
Au-delà, une republication est considérée comme un nouveau poste.

Pourquoi pas la description seule ? Beaucoup d'entreprises réutilisent la même
présentation dans toutes leurs offres : des postes différents ont alors des
descriptions identiques à 90-100 %. Elle sert seulement de confirmation (règle B).

Rien n'est fusionné ni supprimé : chaque offre garde son statut. Le numéro de groupe
(id de la première offre du groupe) est enregistré en base (colonne dup_group) au
moment du scraping ; l'interface affiche un poste par groupe.
"""
import heapq
import re
import unicodedata
from collections import defaultdict
from difflib import SequenceMatcher

import pandas as pd

from jobfinder.models import Col

TITLE_SIMILARITY = 0.90
DESC_SIMILARITY = 0.5
DESC_SIMILARITY_SHORT_TITLE = 0.7   # titres génériques ("Data Scientist") : plus exigeant
SHORT_TITLE_WORDS = 2
GROUP_WINDOW_DAYS = 7               # écart maximum avec la première offre du groupe
SHINGLE_WORDS = 5                   # descriptions comparées par séquences de 5 mots

# Mentions de genre : H/F, F/H, (H/F/NB), x/f/m...
GENDER = r"(?:[hfmx]\s*[/-]\s*[hfmx](?:\s*/\s*[hfmxn]b?)*|/\s*nb)"
# Mots qui distinguent deux postes proches : "Lead Data Scientist" n'est pas "Data Scientist"
DISCRIMINANT_WORDS = {
    "stage", "stagiaire", "intern", "internship", "alternance", "alternant", "apprenti", "apprentissage",
    "freelance", "interim", "cdd", "junior", "senior", "confirme", "experimente", "lead", "principal",
    "staff", "head", "manager", "directeur", "directrice", "chef", "responsable", "adjoint", "adjointe",
    "us", "europe", "emea",
}
# Mots sans valeur pour identifier une entreprise
COMPANY_NOISE = r"\b(sas|sasu|sa|sarl|se|group|groupe|france|the)\b"
# "Entreprises" qui n'en sont pas
UNKNOWN_COMPANIES = {"non specifie", "non external", "confidentiel", "entreprise confidentielle"}


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------
def _ascii_lower(text: str) -> str:
    """Minuscules sans accents : "Ingénieur" -> "ingenieur"."""
    return unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().lower()


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text))


def title_variants(title: str) -> tuple[str, str]:
    """Deux versions nettoyées du titre :
        - complète : sans mentions de genre ni "CDI" ;
        - coupée   : seulement ce qui précède la première mention de genre, car les sites
          ajoutent souvent un suffixe après ("... F/H - Système, réseaux, données" sur
          France Travail, "... H/F - CDI F/H" sur l'APEC).
    """
    text = _ascii_lower(" ".join(str(title).split()))
    text = re.sub(r"^\S+ recrute (?:un |une |des )?", "", text)          # "Finaxys recrute un ..."
    text = re.sub(rf"\(\s*(?:{GENDER}|cdi|cdd)\s*\)", " ", text)          # (H/F), (CDI)
    marker = re.search(rf"(?:^|\s){GENDER}(?=\W|$)", text)
    cut = text[:marker.start()] if marker and marker.start() > 3 else text
    clean = lambda t: _words(re.sub(rf"\b{GENDER}(?=\W|$)|\bcdi\b", " ", t))  # noqa: E731
    return clean(text), clean(cut)


def normalize_title(title: str) -> str:
    return title_variants(title)[1]


def normalize_company(company: str) -> str:
    """"Collective.work\\n -75 - Paris" -> "collective" ; "" si inconnue."""
    text = " ".join(str(company).split())              # retours à la ligne de France Travail
    text = text.split(" | ")[0]                        # "TRIMANE | Expert BI" -> "TRIMANE"
    text = re.sub(r"\s*-\s*\d{2,3}\b.*$", "", text)    # "ENGIE - 92 - Courbevoie", "X -75 - Paris"
    text = re.sub(r"^\d{2,3}\s*-.*$", "", text)        # seulement une localisation : "92 - Nanterre"
    text = re.sub(r"\.(work|com|io|fr|ai|co|net|org|eu)\b", "", text, flags=re.I)
    text = _words(_ascii_lower(text))
    text = " ".join(re.sub(COMPANY_NOISE, " ", text).split())
    return "" if text in UNKNOWN_COMPANIES else text


def _shingles(content: str) -> frozenset[int]:
    """Séquences de 5 mots de la description (empreinte pour comparer deux textes)."""
    words = re.findall(r"[a-z0-9]+", _ascii_lower(str(content).replace("\\n", " ")))
    return frozenset(hash(" ".join(words[i:i + SHINGLE_WORDS])) for i in range(len(words) - SHINGLE_WORDS + 1))


# ---------------------------------------------------------------------------
# Comparaison de deux offres
# ---------------------------------------------------------------------------
class _Offer:
    """Une offre préparée pour la comparaison (normalisations calculées une seule fois)."""
    __slots__ = ("id", "date", "full", "cut", "words", "company", "content", "_shingles", "group")

    def __init__(self, job_id: int, date: pd.Timestamp, title: str, company: str, content):
        self.id = job_id
        self.date = date
        self.full, self.cut = title_variants(title)
        self.words = set(re.findall(r"[a-z]+", _ascii_lower(title)))
        self.company = normalize_company(company)
        self.content = content if isinstance(content, str) else ""
        self._shingles = None
        self.group = None

    @property
    def shingles(self) -> frozenset[int]:
        if self._shingles is None:
            self._shingles = _shingles(self.content)
        return self._shingles


def title_similarity(a: _Offer, b: _Offer) -> float:
    return max(SequenceMatcher(None, a.full, b.full).ratio(), SequenceMatcher(None, a.cut, b.cut).ratio())


def same_company(a: str, b: str) -> bool | None:
    """True / False, ou None si l'une des deux est inconnue. "collective" ⊂ "collective work"."""
    if not a or not b:
        return None
    return a == b or f" {a} " in f" {b} " or f" {b} " in f" {a} "


def description_similarity(a: _Offer, b: _Offer) -> float:
    """Part de la description la plus courte présente dans l'autre (0 à 1)."""
    smallest = min(len(a.shingles), len(b.shingles))
    return len(a.shingles & b.shingles) / smallest if smallest else 0.0


def are_duplicates(a: _Offer, b: _Offer) -> bool:
    if (a.words ^ b.words) & DISCRIMINANT_WORDS:
        return False
    if title_similarity(a, b) < TITLE_SIMILARITY:
        return False
    if same_company(a.company, b.company):
        return True                                                   # règle A
    short = len(a.cut.split()) <= SHORT_TITLE_WORDS or len(b.cut.split()) <= SHORT_TITLE_WORDS
    threshold = DESC_SIMILARITY_SHORT_TITLE if short else DESC_SIMILARITY
    return description_similarity(a, b) >= threshold                 # règle B


# ---------------------------------------------------------------------------
# Regroupement
# ---------------------------------------------------------------------------
def offer_dates(df: pd.DataFrame) -> pd.Series:
    """Date de publication, ou à défaut date de récupération."""
    published = pd.to_datetime(df[Col.PUBLISHED_ON], errors="coerce")
    scraped = pd.to_datetime(df[Col.SCRAPED_AT], errors="coerce").dt.normalize()
    return published.fillna(scraped)


def assign_groups(df: pd.DataFrame) -> dict[int, int]:
    """Groupe de chaque offre encore sans groupe (colonne dup_group vide).

    `df` contient les offres déjà classées (dup_group rempli) et celles à classer.
    Retourne {id: id de la première offre de son groupe} pour les offres à classer ;
    une offre sans doublon forme son propre groupe (dup_group = son id).

    Les offres à classer sont traitées de la plus ancienne à la plus récente. Seules
    les offres proches dans le temps sont comparées, et seulement si leurs titres ont
    des mots en commun : quelques secondes au plus, même pour toute la base.
    """
    window = pd.Timedelta(days=GROUP_WINDOW_DAYS)
    offers = [
        _Offer(int(row.id), row.date, row.title, row.company, row.content)
        for row in df.assign(date=offer_dates(df)).itertuples()
        if pd.notna(row.date)
    ]
    groups = dict(zip(df[Col.ID].astype(int), df[Col.DUP_GROUP]))
    for offer in offers:
        group = groups.get(offer.id)
        offer.group = int(group) if pd.notna(group) else None
    by_id = {offer.id: offer for offer in offers}

    offers.sort(key=lambda o: (o.date, o.id))
    pending = [o for o in offers if o.group is None]
    result: dict[int, int] = {}

    # Index des offres déjà classées, par mot du titre, sur une fenêtre glissante de dates :
    # un doublon est à 7 jours au plus de la 1re offre du groupe, donc à 14 jours au plus.
    index: dict[str, set[int]] = defaultdict(set)
    indexed: list[tuple[pd.Timestamp, int]] = []      # tas (date, id) : les plus anciennes d'abord
    classified = [o for o in offers if o.group is not None]
    next_in = 0
    span = 2 * window

    def words_of(offer: _Offer) -> set[str]:
        return set(offer.cut.split()) | set(offer.full.split())

    def add(offer: _Offer) -> None:
        for word in words_of(offer):
            index[word].add(offer.id)
        heapq.heappush(indexed, (offer.date, offer.id))

    for offer in pending:
        while indexed and indexed[0][0] < offer.date - span:         # devenues trop anciennes
            old = by_id[heapq.heappop(indexed)[1]]
            for word in words_of(old):
                index[word].discard(old.id)
        while next_in < len(classified) and classified[next_in].date <= offer.date + span:
            if classified[next_in].date >= offer.date - span:
                add(classified[next_in])
            next_in += 1

        shared: dict[int, int] = defaultdict(int)
        for word in words_of(offer):
            for other_id in index.get(word, ()):
                shared[other_id] += 1
        needed = max(1, len(offer.cut.split()) // 2)

        best = None
        for other_id, count in shared.items():
            other = by_id[other_id]
            if count < needed or abs(other.date - offer.date) > span:
                continue
            first = by_id.get(other.group)
            if first is None or abs(offer.date - first.date) > window:
                continue
            if are_duplicates(offer, other):
                similarity = title_similarity(offer, other)
                if best is None or similarity > best[0]:
                    best = (similarity, other.group)

        offer.group = best[1] if best else offer.id
        result[offer.id] = offer.group
        add(offer)
    return result
