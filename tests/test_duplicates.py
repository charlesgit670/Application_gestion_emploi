"""Tests du regroupement des doublons probables (R5)."""
import pandas as pd

from conftest import make_jobs
from jobfinder.duplicates import assign_groups, normalize_company, normalize_title
from jobfinder.models import Col

DESC = " ".join(f"mot{i}" for i in range(80))          # description commune (agrégateur, cabinet)
OTHER_DESC = " ".join(f"autre{i}" for i in range(80))


def test_normalisation():
    assert normalize_company("\nENGIE\n - 92 - Courbevoie") == "engie"
    assert normalize_company("Collective.work\n\xa0-75 - Paris") == "collective"
    assert normalize_company("\n92 - Nanterre") == ""                    # seulement une localisation
    assert normalize_company("Servier France") == normalize_company("SERVIER")
    assert normalize_title("Data Engineer (H / F)") == normalize_title("Data Engineer H/F") == "data engineer"
    assert normalize_title("Ingénieur ML - Computer Vision H/F - CDI F/H") == "ingenieur ml computer vision"
    assert normalize_title("AI Engineer F/H - Système, réseaux, données (H/F)") == "ai engineer"
    assert normalize_title("Finaxys recrute un Développeur Python / CDI (H/F)") == "developpeur python"


def _df(rows):
    df = pd.DataFrame(rows, columns=[Col.ID, Col.TITLE, Col.COMPANY, Col.CONTENT, Col.PUBLISHED_ON])
    df[Col.SCRAPED_AT] = "2026-12-01 10:00:00"
    df[Col.DUP_GROUP] = None
    return df


def test_regles_de_regroupement():
    groups = assign_groups(_df([
        # Règle A : même entreprise (une fois nettoyée), même plateforme ou non
        (1, "Ingénieur ML - Computer Vision H/F - CDI F/H", "Collective", OTHER_DESC, "2026-12-08"),
        (2, "Ingénieur ML - Computer Vision H/F - CDI", "Collective.work\n -75 - Paris", DESC, "2026-12-09"),
        # Mot discriminant : un autre poste
        (3, "Lead Ingénieur ML - Computer Vision H/F", "Collective", DESC, "2026-12-09"),
        # Règle B : entreprise différente, même titre et même description
        (4, "Data Engineer Databricks", "MBDA", DESC, "2026-12-01"),
        (5, "Data Engineer Databricks H/F", "L'Usine Nouvelle", DESC, "2026-12-02"),
        # Entreprise différente, description différente : pas un doublon
        (6, "Data Engineer Databricks", "ACME", OTHER_DESC, "2026-12-02"),
    ]))
    assert groups[1] == groups[2] == 1
    assert groups[3] == 3
    assert groups[4] == groups[5] == 4
    assert groups[6] == 6


def test_fenetre_de_7_jours_depuis_la_premiere_offre():
    groups = assign_groups(_df([
        (1, "Data Engineer GCP", "SFEIR", DESC, "2026-11-01"),
        (2, "Data Engineer GCP", "SFEIR", DESC, "2026-11-06"),
        (3, "Data Engineer GCP", "SFEIR", DESC, "2026-11-08"),  # 7 j après la 1re : doublon
        (4, "Data Engineer GCP", "SFEIR", DESC, "2026-11-11"),  # 10 j après la 1re : nouveau poste
        (5, "Data Engineer GCP", "SFEIR", DESC, "2026-11-14"),  # 3 j après la 4e
    ]))
    assert groups == {1: 1, 2: 1, 3: 1, 4: 4, 5: 4}


def test_classement_incremental(store):
    store.insert(make_jobs(2, title="Data Engineer GCP", company="SFEIR", published_on="2026-11-01"))
    assert store.group_duplicates() == 2
    assert store.group_duplicates() == 0                        # rien de nouveau à classer
    new = make_jobs(3, title="Data Engineer GCP H/F", company="SFEIR France", published_on="2026-11-03")
    new["hash"] = ["n0", "n1", "n2"]
    new["link"] = ["https://new/0", "https://new/1", "https://new/2"]
    store.insert(new)
    assert store.group_duplicates() == 3
    df = store.load(with_content=False)
    assert df[Col.DUP_GROUP].nunique() == 1
    assert store.group_sizes() == {int(df[Col.ID].min()): 5}
