"""
refresh.py — Rafraîchissement des offres : chaque nuit, et au premier remplissage (module M9).

RÔLE :
    Garder la base à jour TOUTE SEULE, sans intervention :
      1. récupérer les offres récentes sur Adzuna, en respectant le QUOTA ;
      2. les enregistrer dans PostgreSQL (UPSERT : jamais de doublon) ;
      3. EXPIRER les offres publiées il y a plus de 30 jours (status 'expired') ;
      4. PURGER les offres expirées depuis plus de 6 mois (supprimées) ;
      5. mettre à jour Elasticsearch SANS tout reconstruire (incrémental) ;
      6. tout noter dans le journal ingestion_runs.

TROIS MODES :
    python refresh.py                 # NUIT (cron, 3 h) : offres des 2 derniers
                                      #   jours, triées par date, arrêt anticipé
    python refresh.py --full          # REMPLISSAGE INITIAL (une fois) : offres
                                      #   des 30 derniers jours, 8 pages par recherche
    python refresh.py --from-file F   # TEST sans Adzuna : rejoue un fichier JobOffer
                                      #   (ex. ../seed/offers_sample.json), 0 appel

    Sur le serveur, dans le conteneur loader :
        docker compose run --rm loader python refresh.py

IDEMPOTENT :
    Le relancer ne crée aucun doublon (UPSERT) et la fenêtre de 2 jours se
    chevauche d'une nuit à l'autre : une nuit ratée est rattrapée la suivante.

QUOTA (budget d'appels) :
    Avant de commencer, on additionne les appels DÉJÀ faits aujourd'hui
    (colonne api_calls du journal). On ne dépasse jamais ADZUNA_DAILY_BUDGET :
    quand il est atteint, on arrête de demander des pages.

RÉGLAGES (variables d'environnement, avec une valeur par défaut) :
    ADZUNA_DAILY_BUDGET  appels autorisés par jour      (défaut 450, plan à 500/jour)
    REFRESH_NIGHT_PAGES  pages max par recherche la nuit (défaut 3)
    REFRESH_FULL_PAGES   pages max par recherche en --full (défaut 8)
"""

import argparse            # lire les options de la ligne de commande (--full...)
import json                # lire le fichier du mode --from-file
import os                  # os.environ : les réglages
from pathlib import Path   # chemins de fichiers

from dotenv import load_dotenv

# load_dotenv AVANT les imports du projet : sources/adzuna.py lit les clés
# Adzuna dans os.environ au moment de chaque appel.
load_dotenv()

import index_offers                     # indexation incrémentale (Elasticsearch)
from fetch_offers import SEARCHES       # les 26 recherches, définies une seule fois
from load_offers import connect, finish_run, offer_to_row, start_run, upsert_offers
from sources import adzuna


# ---------------------------------------------------------------------------
# 1. RÉGLAGES
# ---------------------------------------------------------------------------

DAILY_BUDGET = int(os.environ.get("ADZUNA_DAILY_BUDGET", "450"))
NIGHT_PAGES = int(os.environ.get("REFRESH_NIGHT_PAGES", "3"))
FULL_PAGES = int(os.environ.get("REFRESH_FULL_PAGES", "8"))

# Filtres Adzuna de chaque mode (ajoutés à ceux de chaque recherche).
#   max_days_old : âge maximal des offres demandées.
#   sort_by=date : les plus RÉCENTES d'abord. Indispensable à l'arrêt anticipé :
#     dès qu'une page ne contient que des offres connues, les pages suivantes
#     (plus anciennes) le sont aussi.
#   Le mode --full garde le tri par PERTINENCE (comme fetch_offers.py) : on veut
#   les offres qui correspondent le mieux à chaque recherche.
NIGHT_FILTERS = {"max_days_old": 2, "sort_by": "date"}
FULL_FILTERS = {"max_days_old": 30}

EXPIRE_AFTER_DAYS = 30     # publiée il y a plus de 30 jours -> 'expired'
PURGE_AFTER_DAYS = 180     # expirée et publiée il y a plus de 6 mois -> supprimée


# ---------------------------------------------------------------------------
# 2. LES REQUÊTES SQL
# ---------------------------------------------------------------------------

# Appels Adzuna déjà consommés AUJOURD'HUI (toutes exécutions confondues).
#   COALESCE(x, 0) : 0 au lieu de NULL quand il n'y a encore aucune exécution.
#   date_trunc('day', now()) : aujourd'hui à 00:00 (heure du serveur PostgreSQL, UTC).
CALLS_TODAY_SQL = """
SELECT COALESCE(SUM(api_calls), 0)
FROM ingestion_runs
WHERE started_at >= date_trunc('day', now())
"""

# Parmi ces identifiants Adzuna, lesquels sont DÉJÀ dans la base ? (arrêt anticipé)
KNOWN_IDS_SQL = """
SELECT source_id FROM offers
WHERE source = %(source)s AND source_id = ANY(%(ids)s)
"""

# Expiration. COALESCE(published_at, first_seen_at) : une offre sans date de
# publication expire 30 jours après qu'on l'a découverte (sinon jamais).
# RETURNING id : les offres à retirer d'Elasticsearch.
EXPIRE_SQL = """
UPDATE offers SET status = 'expired'
WHERE status = 'active'
  AND COALESCE(published_at, first_seen_at) < now() - make_interval(days => %(days)s)
RETURNING id
"""

# Purge. Les anciennes recherches ne sont PAS cassées : chaque demande garde
# une COPIE de ses offres (searches.results, JSONB).
PURGE_SQL = """
DELETE FROM offers
WHERE status = 'expired'
  AND COALESCE(published_at, first_seen_at) < now() - make_interval(days => %(days)s)
"""

COUNT_ACTIVE_SQL = "SELECT count(*) FROM offers WHERE status = 'active'"


# ---------------------------------------------------------------------------
# 3. RÉCUPÉRER LES OFFRES
# ---------------------------------------------------------------------------

def collect_from_adzuna(cur, mode: str, budget: int) -> list[dict]:
    """Lance les 26 recherches sur Adzuna et renvoie les offres (dictionnaires JobOffer).

    budget : nombre maximal d'appels pour CETTE exécution.
    """
    pages = NIGHT_PAGES if mode == "night" else FULL_PAGES
    base_filters = NIGHT_FILTERS if mode == "night" else FULL_FILTERS
    calls_at_start = adzuna.api_calls_made()

    def calls_left() -> int:
        """Appels encore autorisés pour cette exécution."""
        return budget - (adzuna.api_calls_made() - calls_at_start)

    def should_continue(page_offers) -> bool:
        """Appelée par adzuna.fetch_offers après chaque page : "je continue ?"."""
        if calls_left() <= 0:
            return False                                  # quota du jour atteint
        if mode == "night":
            ids = [offer.source_id for offer in page_offers]
            cur.execute(KNOWN_IDS_SQL, {"source": "adzuna", "ids": ids})
            known = {row[0] for row in cur.fetchall()}
            if len(known) == len(set(ids)):
                return False                              # arrêt anticipé : rien de neuf
        return True

    offers = []
    for search in SEARCHES:
        if calls_left() <= 0:
            print("Budget d'appels atteint : recherches restantes ignorées.")
            break
        keywords = search["what"]
        filters = {**base_filters, **{k: v for k, v in search.items() if k != "what"}}
        print(f"\n=== {keywords} {filters} ===")
        found = adzuna.fetch_offers(
            keywords, None, max_pages=pages, extra_params=filters,
            use_cache=False,                # toujours les offres du jour, jamais le cache
            should_continue=should_continue,
        )
        offers.extend(offer.to_dict() for offer in found)
    return offers


def collect_from_file(path: Path) -> list[dict]:
    """Mode test : relit un fichier d'offres au format JobOffer (aucun appel)."""
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 4. LE RAFRAÎCHISSEMENT
# ---------------------------------------------------------------------------

def refresh(mode: str, file: Path | None = None) -> None:
    """Exécute un rafraîchissement complet et remplit le journal."""

    with connect() as conn, conn.cursor() as cur:
        # Budget : ce qui reste aujourd'hui sur le quota de l'abonnement.
        cur.execute(CALLS_TODAY_SQL)
        calls_today = cur.fetchone()[0]
        budget = DAILY_BUDGET - calls_today

        # 1) Journal : début (hors transaction, pour garder la trace même en cas d'échec).
        source = "adzuna" if file is None else f"fichier {file.name}"
        run_id = start_run(cur, source, {"mode": mode, "budget": budget,
                                         "calls_today_before": calls_today})
        calls_before = adzuna.api_calls_made()
        received = 0
        print(f"[refresh] mode={mode} | budget du jour : {budget} appels "
              f"(déjà utilisés : {calls_today}) | journal id={run_id}")

        try:
            # 2) Récupération.
            if file is not None:
                offers = collect_from_file(file)
            else:
                if budget <= 0:
                    raise RuntimeError(f"Budget d'appels du jour épuisé ({calls_today}/{DAILY_BUDGET})")
                offers = collect_from_adzuna(cur, mode, budget)

            # Doublons : une même offre peut sortir de plusieurs recherches.
            unique = {(o["source"], o["source_id"]): o for o in offers}
            rows = [offer_to_row(o) for o in unique.values()]
            received = len(rows)
            print(f"\n[refresh] {len(offers)} offres reçues, {received} après suppression des doublons")

            # 3) PostgreSQL, en UNE transaction (tout ou rien) :
            #    upsert + expiration + purge.
            with conn.transaction():
                inserted_ids, updated_ids = upsert_offers(cur, rows)
                cur.execute(EXPIRE_SQL, {"days": EXPIRE_AFTER_DAYS})
                expired_ids = [row[0] for row in cur.fetchall()]
                cur.execute(PURGE_SQL, {"days": PURGE_AFTER_DAYS})
                purged = cur.rowcount               # nombre de lignes supprimées
            print(f"[refresh] PostgreSQL : {len(inserted_ids)} insérées, "
                  f"{len(updated_ids)} mises à jour, {len(expired_ids)} expirées, {purged} purgées")

            # 4) Elasticsearch, incrémental : nouvelles et mises à jour (ré)indexées,
            #    expirées retirées.
            es = index_offers.connect_es()
            index_offers.ensure_index(es)
            indexed = index_offers.index_offers_by_id(es, inserted_ids + updated_ids)
            removed = index_offers.delete_from_index(es, expired_ids)

            # 5) Vérification : l'index contient-il exactement les offres actives ?
            #    Sinon (ex. une nuit précédente a échoué entre PostgreSQL et
            #    Elasticsearch), on reconstruit tout : le système se RÉPARE seul.
            es.indices.refresh(index=index_offers.INDEX_NAME)
            indexed_total = es.count(index=index_offers.INDEX_NAME)["count"]
            cur.execute(COUNT_ACTIVE_SQL)
            active_total = cur.fetchone()[0]
            if indexed_total != active_total:
                print(f"[refresh] Index désynchronisé ({indexed_total} / {active_total}) : reconstruction")
                index_offers.main()
            print(f"[refresh] Elasticsearch : {indexed} (ré)indexées, {removed} retirées, "
                  f"{active_total} offres actives cherchables")

            # 6) Journal : succès.
            calls_used = adzuna.api_calls_made() - calls_before
            finish_run(cur, run_id, status="success", received=received,
                       inserted=len(inserted_ids), updated=len(updated_ids),
                       expired=len(expired_ids), api_calls=calls_used)
            print(f"[refresh] Terminé : {calls_used} appels Adzuna (journal id={run_id})")

        except BaseException as error:
            # Échec : la transaction PostgreSQL a été annulée si l'erreur est
            # survenue dedans. On note quand même les appels consommés, pour
            # que le budget du jour reste juste.
            message = f"{type(error).__name__}: {error}"[:1000]
            try:
                finish_run(cur, run_id, status="failed", received=received,
                           api_calls=adzuna.api_calls_made() - calls_before, error=message)
            except Exception as journal_error:
                print(f"(Journal non mis à jour : {type(journal_error).__name__})")
            print(f"[refresh] ÉCHEC (journal id={run_id}) : {message}")
            raise


if __name__ == "__main__":
    # argparse : lit les options de la commande et affiche une aide (--help).
    parser = argparse.ArgumentParser(description="Rafraîchit les offres TalentGraph.")
    group = parser.add_mutually_exclusive_group()          # au plus UNE de ces options
    group.add_argument("--full", action="store_true",
                       help="remplissage initial : 30 derniers jours, 8 pages par recherche")
    group.add_argument("--from-file", type=Path,
                       help="test sans Adzuna : rejoue un fichier JobOffer")
    args = parser.parse_args()

    if args.from_file:
        refresh("file", file=args.from_file)
    else:
        refresh("full" if args.full else "night")
