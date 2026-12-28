"""Socle commun à tous les scrapers.

Chaque site est une classe qui hérite de `BaseScraper` et implémente une seule
méthode, `scrape()`, qui renvoie une liste de `RawJob`. Tout le reste est commun :
    - lecture de la configuration (mots-clés, URL, ancienneté max...) ;
    - requêtes HTTP avec timeout et nouvelles tentatives automatiques ;
    - filtre d'ancienneté ;
    - mise en forme finale en DataFrame (hash, dédoublonnage).

Ajouter un site = écrire une classe de ~80 lignes, puis l'enregistrer dans
scrapers/__init__.py.
"""
import hashlib
import logging
import random
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pandas as pd
import requests
from bs4 import BeautifulSoup

from jobfinder.config import AppConfig
from jobfinder.models import Col

logger = logging.getLogger(__name__)

# Fonction appelée pour signaler l'avancement : progress(nb_traitées, nb_total)
ProgressCallback = Callable[[int, int], None]

# Timeouts en secondes : (connexion, silence max entre deux paquets). Sans timeout, un site
# muet bloquait le scraping indéfiniment.
REQUEST_TIMEOUT = (10, 30)
# Durée totale max d'un téléchargement : le timeout ci-dessus ne coupe pas une réponse qui
# arrive au compte-gouttes (une requête LinkedIn a ainsi bloqué 78 minutes)
MAX_DOWNLOAD_TIME = 60
RETRYABLE_STATUS = {429, 500, 502, 503, 504}  # erreurs temporaires : on réessaie
MAX_TRIES = 5
MAX_WAIT = 120  # secondes : plafond d'une attente avant nouvelle tentative
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"),
    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
}


class TemporaryHttpError(Exception):
    """Réponse HTTP temporaire (trop de requêtes, serveur surchargé...)."""


@dataclass
class RawJob:
    """Une offre telle que récupérée sur un site, avant tout traitement."""
    title: str
    company: str
    link: str
    content: str = ""
    published_on: date | None = None  # None = date inconnue
    source_id: str = ""  # identifiant de l'offre sur le site (utile pour lire son détail)


def compute_hash(platform: str, title: str, company: str, content: str) -> str:
    """Empreinte d'une offre. Formule identique à l'ancienne version (compatibilité de la base)."""
    return hashlib.sha256((platform + title + company + content).encode("utf-8")).hexdigest()


class BaseScraper(ABC):
    """Classe mère des scrapers. Les sous-classes définissent `key`, `label` et `scrape()`."""

    key: str = ""                        # clé courte utilisée dans config.json ("hw", "apec"...)
    label: str = ""                      # nom affiché
    # Façon de chercher les mots-clés (voir keywords.py) : propre à la plateforme, non configurable
    keyword_mode: str = "one_by_one"
    # Réaction aux HTTP 429 (voir fetch) : les sites très stricts (LinkedIn) augmentent ces valeurs
    rate_limit_wait: float = 5.0   # première attente après un 429, doublée à chaque échec
    throttle_step: float = 1.0     # pause ajoutée à chaque requête suivante, par 429 reçu
    max_throttle: float = 10.0
    throttle_recovery: int = 5     # après autant de succès d'affilée, la pause est divisée par 2

    def __init__(self, config: AppConfig):
        self.keywords = config.keywords
        self.search_url = config.url.get(self.key, "")
        self.max_age_days = config.filter_day_scrap
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

        # Options de débogage (voir jobfinder/scrapers/__main__.py), désactivées par défaut
        self.debug_dir: Path | None = None   # si défini : chaque page téléchargée y est sauvegardée
        self.max_details: int | None = None  # si défini : nombre max de fiches détaillées lues
        self._saved_pages = 0

        # Limitation de débit (HTTP 429) : pause ajoutée avant chaque requête, ajustée en continu
        self.throttle = 0.0
        self._successes = 0  # succès consécutifs depuis le dernier 429

        # Liens des offres déjà en base : leur fiche détaillée n'est pas relue (voir fetch_details)
        self.known_links: set[str] = set()

    # ------------------------------------------------------------- à implémenter
    @abstractmethod
    def scrape(self, progress: ProgressCallback) -> list[RawJob]:
        """Récupère les offres du site (avec leur description)."""

    # ----------------------------------------------------------------- HTTP
    def fetch(self, url: str) -> requests.Response:
        """GET avec timeout. Réessaie jusqu'à MAX_TRIES fois sur erreur réseau ou erreur temporaire.

        HTTP 429 (« trop de requêtes ») : on respecte l'en-tête Retry-After s'il existe, sinon
        on attend `rate_limit_wait` secondes, doublées à chaque échec. Chaque 429 ralentit
        aussi les requêtes suivantes (`throttle`) ; la pause est divisée par deux tous les
        `throttle_recovery` succès d'affilée.
        """
        for attempt in range(1, MAX_TRIES + 1):
            if self.throttle:
                time.sleep(self.throttle)
            try:
                response = self._download(url)
            except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError) as exc:
                if attempt == MAX_TRIES:
                    raise
                self._wait_before_retry(url, attempt, f"{type(exc).__name__}", 2.0 ** attempt)
                continue

            logger.debug("GET %s -> HTTP %s (%d caractères)", url, response.status_code, len(response.text))
            self._save_page(url, response)
            status = response.status_code
            if status not in RETRYABLE_STATUS:
                self._on_success()
                response.raise_for_status()  # 404, 403... : erreur définitive
                return response

            if attempt == MAX_TRIES:
                raise TemporaryHttpError(f"HTTP {status} sur {url} ({MAX_TRIES} tentatives)")
            if status == 429:
                self._successes = 0
                self.throttle = min(self.max_throttle, self.throttle + self.throttle_step)
                wait = _retry_after(response) or self.rate_limit_wait * 2 ** (attempt - 1)
            else:
                wait = 2.0 ** attempt
            self._wait_before_retry(url, attempt, f"HTTP {status}", wait)
        raise AssertionError("inatteignable")

    def _download(self, url: str) -> requests.Response:
        """GET dont la durée totale est bornée par MAX_DOWNLOAD_TIME."""
        start = time.monotonic()
        response = self.session.get(url, timeout=REQUEST_TIMEOUT, stream=True)
        chunks = []
        for chunk in response.iter_content(chunk_size=65536):
            chunks.append(chunk)
            if time.monotonic() - start > MAX_DOWNLOAD_TIME:
                response.close()
                raise requests.Timeout(f"téléchargement de plus de {MAX_DOWNLOAD_TIME} s")
        response._content = b"".join(chunks)  # la réponse se lit ensuite normalement (.text, .json())
        return response

    def _on_success(self) -> None:
        if not self.throttle:
            return
        self._successes += 1
        if self._successes >= self.throttle_recovery:
            self._successes = 0
            self.throttle = self.throttle / 2 if self.throttle >= 1 else 0.0
            logger.debug("%s : pause entre requêtes réduite à %.1f s", self.label, self.throttle)

    def _wait_before_retry(self, url: str, attempt: int, reason: str, wait: float) -> None:
        wait = min(wait, MAX_WAIT) * random.uniform(1.0, 1.25)
        logger.info("%s : %s sur %s, nouvelle tentative %d/%d dans %.0f s",
                    self.label, reason, url, attempt + 1, MAX_TRIES, wait)
        time.sleep(wait)

    def fetch_soup(self, url: str) -> BeautifulSoup:
        """Page HTML prête à être explorée avec BeautifulSoup."""
        return BeautifulSoup(self.fetch(url).text, "html.parser")

    def _save_page(self, url: str, response: requests.Response) -> None:
        """Mode débogage : enregistre la page reçue (à ouvrir dans un navigateur ou un éditeur)."""
        if self.debug_dir is None:
            return
        self._saved_pages += 1
        slug = re.sub(r"[^A-Za-z0-9]+", "_", urlsplit(url).path).strip("_")[-60:] or "page"
        path = self.debug_dir / f"{self._saved_pages:03d}_{response.status_code}_{slug}.html"
        path.write_text(f"<!-- {url} -->\n{response.text}", encoding="utf-8")

    # --------------------------------------------------------------- outils
    def is_recent(self, published_on: date | None) -> bool:
        """Vrai si l'offre respecte l'ancienneté max. Une date inconnue est conservée."""
        if published_on is None:
            return True
        return published_on >= date.today() - timedelta(days=self.max_age_days)

    def link_key(self, link: str) -> str:
        """Identifiant stable d'une offre, tiré de son lien.

        Par défaut : le lien sans paramètres (?...) ni ancre (#...). Les sites dont les liens
        varient d'un scraping à l'autre (LinkedIn) redéfinissent cette méthode.
        """
        parts = urlsplit(link)
        return f"{parts.netloc}{parts.path}".rstrip("/").lower()

    def skip_known(self, jobs: list[RawJob]) -> list[RawJob]:
        """Retire les offres déjà en base, pour ne pas relire leur fiche détaillée."""
        if not self.known_links:
            return jobs
        known = {self.link_key(link) for link in self.known_links}
        new = [job for job in jobs if self.link_key(job.link) not in known]
        if len(new) < len(jobs):
            logger.info("%s : %d offre(s) déjà en base ignorée(s), %d nouvelle(s) à lire",
                        self.label, len(jobs) - len(new), len(new))
        return new

    def fetch_details(self, jobs: list[RawJob], progress: ProgressCallback,
                      read_description: Callable[[RawJob], str], pause: float = 0.0) -> list[RawJob]:
        """Boucle commune « page de détail » : remplit la description de chaque offre.

        Les offres déjà en base (known_links) sont écartées avant toute lecture.
        Une offre en erreur est ignorée (et journalisée) sans arrêter les autres.
        """
        jobs = self.skip_known(jobs)
        if self.max_details is not None and len(jobs) > self.max_details:
            logger.info("%s : mode débogage, lecture limitée à %d fiche(s) sur %d",
                        self.label, self.max_details, len(jobs))
            jobs = jobs[:self.max_details]
        complete = []
        for i, job in enumerate(jobs, start=1):
            try:
                job.content = read_description(job)
                if job.content:
                    complete.append(job)
                else:
                    logger.warning("%s : description vide, offre ignorée (%s)", self.label, job.link)
            except Exception as exc:  # une offre cassée ne doit pas arrêter le scraping
                logger.warning("%s : échec sur %s (%s)", self.label, job.link, exc)
            progress(i, len(jobs))
            if pause:
                time.sleep(pause)
        return complete

    # ------------------------------------------------------------ point d'entrée
    def run(self, progress: ProgressCallback | None = None) -> pd.DataFrame:
        """Lance le scraping et renvoie un DataFrame prêt à être inséré en base."""
        progress = progress or (lambda current, total: None)
        start = time.perf_counter()

        jobs = self.scrape(progress)
        df = self.to_dataframe(jobs)

        logger.info("%s : %d offre(s) en %.0f s", self.label, len(df), time.perf_counter() - start)
        return df

    def to_dataframe(self, jobs: list[RawJob]) -> pd.DataFrame:
        """Liste de RawJob -> DataFrame avec plateforme et hash, sans doublon."""
        columns = [Col.TITLE, Col.COMPANY, Col.LINK, Col.CONTENT, Col.PUBLISHED_ON]
        if not jobs:
            return pd.DataFrame(columns=columns + [Col.PLATFORM, Col.HASH])

        df = pd.DataFrame([asdict(job) for job in jobs]).drop(columns="source_id")
        df = df.rename(columns={"published_on": Col.PUBLISHED_ON})
        df[Col.PLATFORM] = self.key
        df[Col.HASH] = [
            compute_hash(self.key, row.title, row.company, row.content)
            for row in df.itertuples()
        ]
        return df.drop_duplicates(subset=Col.LINK).drop_duplicates(subset=Col.HASH).reset_index(drop=True)


def _retry_after(response: requests.Response) -> float | None:
    """Délai demandé par le serveur (en-tête Retry-After, en secondes), s'il est exploitable."""
    try:
        return float(response.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        return None


def unique_by_link(jobs: list[RawJob]) -> list[RawJob]:
    """Retire les offres en double (même lien), en gardant la première."""
    seen, unique = set(), []
    for job in jobs:
        if job.link not in seen:
            seen.add(job.link)
            unique.append(job)
    return unique
