"""Tests des briques communes des scrapers : mots-clés, dates, mise en forme."""
import hashlib
from datetime import date, timedelta

import pytest

from jobfinder.config import AppConfig
from jobfinder.scrapers.base import BaseScraper, RawJob, compute_hash
from jobfinder.scrapers.dates import parse_french_date, parse_relative_date
from jobfinder.scrapers.keywords import build_keyword_terms, build_keyword_urls

TODAY = date(2026, 11, 10)


# ----------------------------------------------------------------- mots-clés
def test_modes_de_mots_cles():
    kw = ["data scientist", " Machine Learning ", "DATA SCIENTIST", ""]
    assert build_keyword_terms(kw, "one_by_one") == ["data scientist", "Machine Learning"]
    assert build_keyword_terms(kw, "or") == ["data scientist OR Machine Learning"]
    assert build_keyword_terms(kw, "or", quote_terms_for_or=True) == ['"data scientist" OR "Machine Learning"']
    assert build_keyword_terms(kw, "all") == ["data scientist Machine Learning"]


def test_encodage_des_urls():
    assert build_keyword_urls("https://x.fr/?k={keyword}", ["data scientist"]) == ["https://x.fr/?k=data+scientist"]
    assert build_keyword_urls("https://x.fr/mot-cles/{keyword}/", ["data scientist"], encode_mode="path") \
        == ["https://x.fr/mot-cles/data%20scientist/"]


def test_modele_sans_keyword_refuse():
    with pytest.raises(ValueError):
        build_keyword_urls("https://x.fr/", ["data"])


# ---------------------------------------------------------------------- dates
@pytest.mark.parametrize("text, expected", [
    ("Publié aujourd'hui", TODAY),
    ("il y a 3 heures", TODAY),
    ("Publié hier", TODAY - timedelta(days=1)),
    ("il y a 5 jours", TODAY - timedelta(days=5)),
    ("il y a 2 semaines", TODAY - timedelta(weeks=2)),
    ("il y a 1 mois", TODAY - timedelta(days=30)),
    ("plus de 30 jours", TODAY - timedelta(days=30)),
    ("texte incompréhensible", None),  # R4 : date inconnue, et non plus « aujourd'hui »
    ("", None),
])
def test_dates_relatives(text, expected):
    assert parse_relative_date(text, today=TODAY) == expected


def test_date_en_francais():
    assert parse_french_date("12 octobre 2026") == date(2026, 10, 12)
    assert parse_french_date("05/11/2026") == date(2026, 11, 5)
    assert parse_french_date("n'importe quoi") is None


# ------------------------------------------------------------ classe de base
class FakeScraper(BaseScraper):
    key = "hw"
    label = "Test"

    def scrape(self, progress):
        return [
            RawJob("DS", "ACME", "https://a", "desc", TODAY),
            RawJob("DS", "ACME", "https://a", "desc", TODAY),  # doublon
            RawJob("ML", "Foo", "https://b", "texte", None),
        ]


def test_run_produit_un_dataframe_propre():
    df = FakeScraper(AppConfig()).run()
    assert list(df["link"]) == ["https://a", "https://b"]
    assert set(df["platform"]) == {"hw"}
    assert df["hash"].iloc[0] == compute_hash("hw", "DS", "ACME", "desc")
    assert "source_id" not in df.columns


def test_hash_identique_a_l_ancienne_formule():
    assert compute_hash("ft", "T", "C", "D") == hashlib.sha256("ftTCD".encode()).hexdigest()


def test_filtre_d_anciennete():
    scraper = FakeScraper(AppConfig(filter_day_scrap=7))
    assert scraper.is_recent(date.today())
    assert not scraper.is_recent(date.today() - timedelta(days=8))
    assert scraper.is_recent(None)  # date inconnue : conservée


def test_une_offre_en_erreur_n_arrete_pas_les_autres():
    scraper = FakeScraper(AppConfig())
    jobs = [RawJob("a", "c", "l1"), RawJob("b", "c", "l2"), RawJob("c", "c", "l3")]
    seen = []

    def read(job):
        if job.link == "l2":
            raise ConnectionError("site muet")
        return "description"

    result = scraper.fetch_details(jobs, lambda i, n: seen.append((i, n)), read)
    assert [j.link for j in result] == ["l1", "l3"]
    assert seen == [(1, 3), (2, 3), (3, 3)]  # la progression avance quand même


class FakeResponse:
    """Réponse HTTP minimale, comme celle que renvoie requests en mode stream."""

    def __init__(self, status=200, text="<html>ok</html>", headers=None, chunks=None):
        self.status_code, self.text, self.headers = status, text, headers or {}
        self._chunks = chunks if chunks is not None else [text.encode()]

    def iter_content(self, chunk_size):
        yield from self._chunks

    def close(self):
        pass

    def raise_for_status(self):
        pass


def fake_get(*responses):
    """Remplace session.get : renvoie les réponses données, dans l'ordre."""
    remaining = iter(responses)
    return lambda url, timeout, stream: next(remaining)


def test_options_de_debogage(tmp_path, monkeypatch):
    """max_details limite les fiches lues ; debug_dir sauvegarde chaque page téléchargée."""
    scraper = FakeScraper(AppConfig())
    scraper.max_details = 2
    jobs = [RawJob(str(i), "c", f"l{i}") for i in range(5)]
    assert len(scraper.fetch_details(jobs, lambda i, n: None, lambda job: "texte")) == 2

    monkeypatch.setattr(scraper.session, "get", fake_get(FakeResponse()))
    scraper.debug_dir = tmp_path
    scraper.fetch("https://site.fr/offres/detail/42")
    saved = list(tmp_path.iterdir())
    assert len(saved) == 1 and saved[0].name == "001_200_offres_detail_42.html"
    assert "https://site.fr/offres/detail/42" in saved[0].read_text(encoding="utf-8")


@pytest.fixture
def no_sleep(monkeypatch):
    """Supprime les attentes réelles et le hasard ; renvoie la liste des attentes demandées."""
    import jobfinder.scrapers.base as base
    sleeps = []
    monkeypatch.setattr(base.time, "sleep", sleeps.append)
    monkeypatch.setattr(base.random, "uniform", lambda a, b: 1.0)
    return sleeps


def test_http_429_attente_longue_et_ralentissement(monkeypatch, no_sleep):
    """Un 429 déclenche une attente longue (Retry-After respecté) et ralentit les requêtes suivantes."""
    from jobfinder.scrapers.base import TemporaryHttpError

    scraper = FakeScraper(AppConfig())
    monkeypatch.setattr(scraper.session, "get", fake_get(
        FakeResponse(429), FakeResponse(429, headers={"Retry-After": "30"}), FakeResponse(200)))

    assert scraper.fetch("https://site.fr/x").status_code == 200
    step = scraper.throttle_step
    # 1er essai sans pause ; 429 -> attente rate_limit_wait ; 2e 429 -> Retry-After (30 s)
    assert no_sleep == [scraper.rate_limit_wait, step, 30.0, 2 * step]
    assert scraper.throttle == 2 * step

    # Au bout de MAX_TRIES échecs, l'erreur remonte
    monkeypatch.setattr(scraper.session, "get", lambda url, timeout, stream: FakeResponse(429))
    with pytest.raises(TemporaryHttpError):
        scraper.fetch("https://site.fr/x")


def test_la_pause_redescend_vite_apres_des_succes(monkeypatch, no_sleep):
    scraper = FakeScraper(AppConfig())
    scraper.throttle = 8.0
    monkeypatch.setattr(scraper.session, "get", lambda url, timeout, stream: FakeResponse())
    for _ in range(scraper.throttle_recovery * 3):
        scraper.fetch("https://site.fr/x")
    assert scraper.throttle == 1.0  # 8 -> 4 -> 2 -> 1
    for _ in range(scraper.throttle_recovery * 2):
        scraper.fetch("https://site.fr/x")
    assert scraper.throttle == 0.0  # 1 -> 0.5 -> 0


def test_telechargement_trop_long_coupe_puis_reessaye(monkeypatch, no_sleep):
    """Une réponse au compte-gouttes est abandonnée après MAX_DOWNLOAD_TIME, puis réessayée."""
    import jobfinder.scrapers.base as base

    clock = iter([0, 10, 70, 1000, 1001])  # le 2e paquet arrive après 70 s
    monkeypatch.setattr(base.time, "monotonic", lambda: next(clock))
    scraper = FakeScraper(AppConfig())
    monkeypatch.setattr(scraper.session, "get", fake_get(
        FakeResponse(chunks=[b"a", b"b", b"c"]), FakeResponse(chunks=[b"ok"])))
    assert scraper.fetch("https://site.fr/x")._content == b"ok"
    assert len(no_sleep) == 1  # une seule attente avant la nouvelle tentative


def test_les_offres_deja_en_base_ne_sont_pas_relues():
    scraper = FakeScraper(AppConfig())
    scraper.known_links = {"https://site.fr/offre/1/", "https://site.fr/offre/2?ref=abc"}
    jobs = [RawJob("a", "c", "https://site.fr/offre/1"), RawJob("b", "c", "https://site.fr/offre/2?ref=xyz"),
            RawJob("c", "c", "https://site.fr/offre/3")]
    read = []
    result = scraper.fetch_details(jobs, lambda i, n: None, lambda job: read.append(job.link) or "texte")
    assert read == ["https://site.fr/offre/3"]
    assert [j.link for j in result] == ["https://site.fr/offre/3"]


def test_cle_linkedin_ignore_les_parametres_de_suivi():
    from jobfinder.scrapers.linkedin import Linkedin
    scraper = Linkedin(AppConfig())
    old = "https://fr.linkedin.com/jobs/view/data-scientist-at-acme-4503183742?position=2&pageNum=8&refId=Z"
    new = "https://fr.linkedin.com/jobs/view/data-scientist-at-acme-4503183742"
    assert scraper.link_key(old) == scraper.link_key(new) == "linkedin:4503183742"
