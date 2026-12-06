"""
sources/adzuna.py — Adaptateur pour l'API Adzuna.

RÔLE :
    Tout ce qui est propre à Adzuna est isolé dans ce fichier :
      1. appeler l'API (URL, clés, paramètres, gestion des erreurs) ;
      2. mettre en CACHE chaque réponse sur le disque ;
      3. TRADUIRE chaque offre Adzuna vers notre format commun JobOffer.
    Le reste du projet ne sait pas qu'Adzuna existe : il ne voit que des JobOffer.
    Pour ajouter une autre source (Jooble, France Travail...), on crée un
    fichier voisin (sources/jooble.py) qui fournit la même fonction fetch_offers().

DOCUMENTATION DE L'API : https://developer.adzuna.com

RAPPEL SUR L'API ADZUNA :
    - Une recherche = une requête GET sur une URL du type :
        https://api.adzuna.com/v1/api/jobs/fr/search/1?app_id=...&app_key=...&what=data&where=Paris
    - 1 page = 1 appel = 50 offres au maximum. Pour 100 offres : 2 pages, donc 2 appels.
    - Abonnement : 50 appels par minute, 500 par jour, 2 000 par semaine,
      5 000 par mois.

POURQUOI UN CACHE ?
    Chaque appel est compté. Pendant le développement, on relance le script
    des dizaines de fois : sans cache, on paierait plusieurs fois les mêmes offres.
    Avec le cache, chaque page n'est téléchargée qu'UNE fois, puis relue sur le disque.
    Le terminal indique "(API)" quand un appel est consommé, "(cache)" sinon.
"""

import json             # lire / écrire du JSON (format des réponses et du cache)
import os               # os.environ : les variables d'environnement (nos clés)
import time             # time.sleep : faire une pause entre deux appels
import unicodedata      # retirer les accents (comparaison des noms de régions)
from collections.abc import Callable  # type "fonction" (paramètre should_continue, M9)
from pathlib import Path  # manipuler des chemins de fichiers, quel que soit l'OS

import requests         # bibliothèque de référence pour les requêtes HTTP

from models import JobOffer  # notre format commun (voir models.py)
from contracts import detect_contract  # déduit le contrat et sa source (voir contracts.py)


# ---------------------------------------------------------------------------
# CONSTANTES (en MAJUSCULES par convention : valeurs qui ne changent pas)
# ---------------------------------------------------------------------------

# Modèle d'URL : {country} et {page} sont remplacés plus bas avec .format().
# Exemple : BASE_URL.format(country="fr", page=1)
#        -> "https://api.adzuna.com/v1/api/jobs/fr/search/1"
BASE_URL = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"

# Si Adzuna ne répond pas en 30 secondes, on abandonne la requête.
# Sans timeout, le programme pourrait rester bloqué indéfiniment.
TIMEOUT = 30

# Nombre d'offres demandées par page. Adzuna plafonne à 50 :
# demander plus ne renvoie pas plus. Pour avoir plus d'offres,
# on augmente le NOMBRE DE PAGES, pas leur taille.
RESULTS_PER_PAGE = 50

# Pause (en secondes) entre deux appels, pour respecter la limite de débit
# de l'API et ne pas être bloqué (erreur HTTP 429 "Too Many Requests").
PAUSE_BETWEEN_CALLS = 3

# Nouvelles tentatives en cas d'erreur PASSAGÈRE (réseau coupé, 429 "trop de
# requêtes", 5xx "erreur côté Adzuna") : on attend de plus en plus longtemps
# entre deux essais ("backoff"), pour laisser au problème le temps de passer.
# 3 attentes = 4 essais au total avant d'abandonner.
RETRY_WAITS = [5, 15, 30]  # secondes

# Codes HTTP qui valent la peine d'être réessayés. Les autres (400 paramètre
# invalide, 410 authentification refusée...) échoueraient à nouveau : inutile.
RETRYABLE_STATUS = {429, 500, 502, 503, 504}

# Dossier du cache : <racine du projet>/seed/raw/adzuna/
#   Path(__file__)          -> le chemin de CE fichier (worker/sources/adzuna.py)
#   .resolve()              -> le transforme en chemin absolu
#   .parent                 -> worker/sources/
#   .parent.parent          -> worker/
#   .parent.parent.parent   -> la racine du projet
#   / "seed" / "raw" / ...  -> l'opérateur / assemble des morceaux de chemin
# Ce dossier est dans .gitignore : les réponses brutes ne vont pas sur GitHub.
CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "seed" / "raw" / "adzuna"

# COMPTEUR D'APPELS (M9) : nombre de requêtes réellement envoyées à Adzuna
# depuis le lancement du programme. Le rafraîchissement quotidien (refresh.py)
# s'en sert pour respecter le QUOTA de l'abonnement et pour remplir la colonne
# api_calls du journal (ingestion_runs).
# On compte chaque requête qui a ATTEINT Adzuna, y compris un essai refusé
# (ex. 429) : par prudence, on suppose qu'Adzuna le décompte aussi.
# Une page relue depuis le cache ne compte pas (aucune requête envoyée).
_api_calls = 0


def api_calls_made() -> int:
    """Nombre d'appels envoyés à Adzuna depuis le lancement du programme."""
    return _api_calls


# ---------------------------------------------------------------------------
# 0. REQUÊTE HTTP SÉCURISÉE
# ---------------------------------------------------------------------------

def _safe_get(url: str, params: dict) -> requests.Response:
    """Envoie une requête GET sans jamais laisser la clé apparaître dans une erreur.

    POURQUOI ?
        Les clés Adzuna passent dans l'URL (?app_id=...&app_key=...).
        Si la CONNEXION échoue (pas d'Internet, VPN, DNS...), la bibliothèque
        requests lève une exception dont le message contient l'URL COMPLÈTE,
        donc la clé en clair. Elle finirait affichée dans le terminal, dans
        des logs ou dans un copier-coller.

    COMMENT ?
        On intercepte toutes les erreurs réseau (requests.RequestException)
        et on lève à la place une erreur avec un message propre, SANS l'URL.
        "from None" supprime la chaîne d'exceptions d'origine, qui contient
        elle aussi l'URL.
    """
    try:
        return requests.get(
            url,
            params=params,
            headers={"Accept": "application/json"},
            timeout=TIMEOUT,
        )
    except requests.RequestException as error:
        # type(error).__name__ : le nom du type d'erreur (ConnectionError, Timeout...),
        # utile pour le diagnostic et sans aucune donnée sensible.
        raise RuntimeError(
            f"Échec de la connexion à Adzuna ({type(error).__name__}). "
            "Vérifie ta connexion Internet, ton VPN ou ton DNS "
            "(test : nslookup api.adzuna.com)."
        ) from None


def _get_with_retry(url: str, params: dict) -> requests.Response:
    """Comme _safe_get, mais réessaie en cas d'erreur passagère.

    Renvoie la réponse dès qu'elle n'est plus une erreur passagère
    (succès, ou erreur définitive comme 400 / 410 que fetch_page traitera).
    Si TOUS les essais échouent, la dernière erreur est remontée.

    Une nouvelle tentative ne coûte rien de plus que l'appel raté :
    un appel qui échoue avant d'atteindre Adzuna n'est pas décompté,
    et un 429 indique justement qu'Adzuna nous a refusé.
    """
    # enumerate(...) donne (numéro, valeur) : 0, 1, 2... puis None à la fin.
    # [*RETRY_WAITS, None] : la liste des attentes suivie de None,
    # qui signifie "plus d'attente possible : c'était le dernier essai".
    # "global" : on modifie la variable _api_calls du MODULE (définie en haut du
    # fichier), et non une nouvelle variable locale à cette fonction.
    global _api_calls
    for attempt, wait in enumerate([*RETRY_WAITS, None], start=1):
        try:
            response = _safe_get(url, params)
            _api_calls += 1  # la requête a atteint Adzuna : un appel consommé (M9)
            if response.status_code not in RETRYABLE_STATUS:
                return response  # succès ou erreur définitive
            problem = f"HTTP {response.status_code}"
        except RuntimeError as error:  # erreur réseau (levée par _safe_get, sans la clé)
            if wait is None:
                raise  # dernier essai : on remonte l'erreur
            problem = str(error)
        if wait is None:
            return response  # dernier essai : fetch_page affichera l'erreur HTTP
        print(f"  Essai {attempt} échoué ({problem}), nouvel essai dans {wait} s...")
        time.sleep(wait)


# ---------------------------------------------------------------------------
# 1. RÉCUPÉRER UNE PAGE (avec cache)
# ---------------------------------------------------------------------------

def fetch_page(
    keywords: str,
    location: str | None,
    page: int,
    country: str = "fr",
    extra_params: dict | None = None,
    use_cache: bool = True,
) -> list[dict]:
    """Récupère UNE page de résultats bruts (format Adzuna), depuis le cache si possible.

    Paramètres :
        keywords : mots-clés recherchés, ex. "data engineer"
        location : lieu, ex. "Paris" ; None = tout le pays ("where" n'est pas envoyé)
        page     : numéro de page (Adzuna commence à 1)
        country  : code pays dans l'URL ("fr" par défaut)
        extra_params : filtres Adzuna supplémentaires (facultatif), ex.
            {"title_only": "alternance"} : le mot doit être dans le TITRE ;
            {"category": "it-jobs"}      : uniquement la catégorie informatique ;
            {"max_days_old": 30}         : offres de moins de 30 jours.
        use_cache : True (défaut) = relire la page si elle est déjà en cache,
            et l'y enregistrer après un appel. False (M9, rafraîchissement
            quotidien) = TOUJOURS appeler l'API, sans lire ni écrire le cache :
            la page 1 de "data engineer" change chaque jour, la relire depuis
            le cache renverrait les offres de la veille.

    Renvoie :
        une liste de dictionnaires, chacun étant une offre au format Adzuna.
    """
    # Crée le dossier du cache s'il n'existe pas.
    #   parents=True  : crée aussi les dossiers parents manquants (seed/, seed/raw/)
    #   exist_ok=True : pas d'erreur si le dossier existe déjà
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # Nom de fichier unique pour CETTE recherche et CETTE page.
    # f"..." est une f-string : les {variables} sont remplacées par leur valeur.
    # .lower() met en minuscules ; .replace(" ", "-") remplace les espaces.
    # Exemple : ("data engineer", "Paris", 2) -> "fr_data-engineer_paris_p2.json"
    # Attention : RESULTS_PER_PAGE ne fait pas partie du nom. Changer cette
    # constante ne déclenche donc PAS de nouveau téléchargement des pages en cache.
    # location vaut None pour une recherche nationale : on écrit alors "france"
    # dans le nom du fichier. requests n'envoie pas les paramètres qui valent
    # None : "where" disparaît donc de l'URL, et Adzuna cherche dans tout le pays.
    safe_name = f"{country}_{keywords}_{location or 'france'}_p{page}"
    # Les filtres font partie de la recherche : ils doivent donc faire partie
    # du nom du fichier, sinon deux recherches différentes partageraient le
    # même cache. sorted() : toujours le même ordre, donc toujours le même nom.
    # ex. {"title_only": "alternance"} -> "..._p1__title_only-alternance"
    if extra_params:
        suffix = "__".join(f"{k}-{v}" for k, v in sorted(extra_params.items()))
        safe_name += f"__{suffix}"
    safe_name = safe_name.lower().replace(" ", "-")
    cache_file = CACHE_DIR / f"{safe_name}.json"

    # --- Cas 1 : la page est déjà en cache -> on la relit, AUCUN appel consommé ---
    #     (seulement si use_cache est vrai : pas en rafraîchissement quotidien)
    if use_cache and cache_file.exists():
        print(f"(cache) {cache_file.name}")
        # read_text lit le fichier ; json.loads transforme le texte JSON
        # en objets Python (listes, dictionnaires).
        return json.loads(cache_file.read_text(encoding="utf-8"))

    # --- Cas 2 : la page n'est pas en cache -> on appelle l'API ---
    # _get_with_retry (voir plus haut) envoie une requête HTTP GET, réessaie en
    # cas d'erreur passagère, et ne laisse jamais la clé apparaître dans un message.
    #   params  : requests les ajoute à l'URL sous la forme ?clé=valeur&...
    #             en encodant correctement espaces et caractères spéciaux.
    #   headers : en-têtes HTTP ; "Accept" indique qu'on veut du JSON.
    #   timeout : délai maximal d'attente (voir TIMEOUT).
    # Les clés sont lues dans os.environ, rempli depuis .env par load_dotenv()
    # (dans fetch_offers.py). Elles ne sont JAMAIS écrites dans le code.
    response = _get_with_retry(
        BASE_URL.format(country=country, page=page),
        params={
            "app_id": os.environ["ADZUNA_APP_ID"],    # identifiant de l'application
            "app_key": os.environ["ADZUNA_APP_KEY"],  # clé secrète
            "what": keywords,                         # mots-clés
            "where": location,                        # lieu (None -> non envoyé)
            "results_per_page": RESULTS_PER_PAGE,     # taille de la page
            # ** "déballe" le dictionnaire : ses paires clé/valeur sont ajoutées
            # aux paramètres. "or {}" : rien à ajouter si extra_params vaut None.
            **(extra_params or {}),
        },
    )

    # Gestion des erreurs HTTP.
    # response.ok vaut True pour les codes 2xx (succès), False sinon.
    # Codes fréquents : 400 = paramètre refusé, 410 = authentification refusée
    #                   (clé invalide, d'après la doc Adzuna), 429 = trop de
    #                   requêtes, 5xx = problème côté Adzuna.
    if not response.ok:
        # On affiche le code et le début de la réponse (qui explique l'erreur),
        # mais JAMAIS l'URL : elle contient la clé secrète en clair.
        print(f"Erreur {response.status_code} : {response.text[:300]}")
        # On arrête le programme au lieu de continuer avec des données invalides.
        # On n'utilise PAS response.raise_for_status() : son message d'erreur
        # contient l'URL complète, donc la clé ("... for url: https://...app_key=...").
        raise RuntimeError(f"Adzuna a répondu {response.status_code}")

    # --- On sauvegarde la réponse brute dans le cache, puis on la renvoie ---
    # response.json() transforme la réponse en dictionnaire Python.
    # .get("results", []) : la liste des offres, ou une liste vide si la clé manque.
    results = response.json().get("results", [])
    # json.dumps fait l'inverse de json.loads (objets Python -> texte JSON).
    #   ensure_ascii=False : garde les accents lisibles (é au lieu de é)
    #   indent=2           : met en forme le fichier pour qu'il soit lisible
    if use_cache:
        cache_file.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"(API) {cache_file.name} : {len(results)} offres, appel consommé")
    # Pause APRÈS un vrai appel seulement, pour respecter la limite de débit.
    # Une page relue depuis le cache (cas 1) ne fait pas de pause : une relance
    # entièrement depuis le cache est donc quasi instantanée.
    time.sleep(PAUSE_BETWEEN_CALLS)
    return results


# ---------------------------------------------------------------------------
# 2. TRADUIRE UNE OFFRE ADZUNA VERS NOTRE FORMAT
# ---------------------------------------------------------------------------

# Noms de régions : Adzuna n'écrit pas toujours la même région de la même façon.
# Variantes mesurées sur nos 7 298 offres :
#   "Ile-de-France" (sans accent), "Hauts-De-France", "Grand-Est",
#   "Pays de la Loire" / "Pays-de-la-Loire" / "Paysde-la-Loire",
#   "Centre" / "Centre-Val-de-Loire" / "Centre-Val-De-Loire"...
# Le filtre région du formulaire exige UNE seule écriture par région.
# Méthode : on compare une "clé" simplifiée (sans accents, sans majuscules,
# sans tirets ni espaces) à celle des noms officiels :
#   "Paysde-la-Loire" -> "paysdelaloire" <- "Pays de la Loire" (nom officiel)
# Ainsi, toute variante de ce type est reconnue, même une nouvelle.

# Les 18 régions françaises (13 de métropole + 5 d'outre-mer), noms officiels.
OFFICIAL_REGIONS = [
    "Auvergne-Rhône-Alpes", "Bourgogne-Franche-Comté", "Bretagne",
    "Centre-Val de Loire", "Corse", "Grand Est", "Hauts-de-France",
    "Île-de-France", "Normandie", "Nouvelle-Aquitaine", "Occitanie",
    "Pays de la Loire", "Provence-Alpes-Côte d'Azur",
    "Guadeloupe", "Martinique", "Guyane", "La Réunion", "Mayotte",
]

# Noms qui ne se ramènent pas à un nom officiel par simple simplification.
REGION_ALIASES = {
    "Centre": "Centre-Val de Loire",  # ancien nom de la région (119 offres)
    "DOM-TOM": "Outre-mer",           # outre-mer sans territoire précisé (voir plus bas)
}


def _region_key(name: str) -> str:
    """Clé simplifiée d'un nom : sans accents, en minuscules, lettres seulement.

    "Île-de-France" -> "iledefrance" ; "Paysde-la-Loire" -> "paysdelaloire".
    unicodedata.normalize("NFKD", ...) sépare chaque lettre de son accent
    ("é" -> "e" + accent) ; on ne garde ensuite que les lettres et chiffres
    (c.isalnum()), ce qui supprime accents, tirets, espaces et apostrophes.
    """
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(c for c in decomposed if c.isalnum() and c.isascii()).lower()


# Dictionnaire clé -> nom officiel, construit une seule fois au chargement du module.
#   {**a, **b} fusionne deux dictionnaires.
_REGION_BY_KEY = {
    **{_region_key(name): name for name in OFFICIAL_REGIONS},
    **{_region_key(alias): name for alias, name in REGION_ALIASES.items()},
}


def normalize_region(region: str) -> str:
    """Nom officiel de la région ; inchangé si elle n'est pas reconnue.

    ex. "Paysde-la-Loire" -> "Pays de la Loire" ; "Centre" -> "Centre-Val de Loire" ;
        "Nouvelle-Calédonie" -> "Nouvelle-Calédonie" (pas une région : gardée telle quelle).
    """
    return _REGION_BY_KEY.get(_region_key(region), region)


# Outre-mer : Adzuna insère un niveau "DOM-TOM" (ancien terme) entre le pays
# et la vraie région : ["France", "DOM-TOM", "La Réunion", "Saint-Denis"].
# Mesuré sur nos offres : La Réunion 21, Martinique 4, Guadeloupe 3,
# Nouvelle-Calédonie 2, Guyane 1, Mayotte 1.
OVERSEAS_LABEL = "DOM-TOM"


def _split_area(area: list[str]) -> tuple[str | None, str | None, str | None]:
    """Découpe la localisation Adzuna en (région, département, ville), noms harmonisés.

    Adzuna décrit le lieu par une liste du plus large au plus précis :
        ["France", "Bretagne", "Finistère", "Brest"]
        indice 0 = pays, 1 = région, 2 = département, puis ville / commune.

    Exemples (vérifiés sur nos 7 298 offres) :
        ["France", "Bretagne", "Finistère", "Brest"]        -> ("Bretagne", "Finistère", "Brest")
        ["France", "Ile-de-France", "Paris"]                -> ("Île-de-France", "Paris", "Paris")
        ["France", "Ile-de-France", "Paris",
         "1er Arrondissement"]                              -> ("Île-de-France", "Paris", "Paris")
        ["France", "Occitanie", "Haute-Garonne"]            -> ("Occitanie", "Haute-Garonne", None)
        ["France", "Provence-Alpes-Côte d'Azur", "Var",
         "Draguignan", "Le Luc"]                            -> ("Provence-Alpes-Côte d'Azur", "Var", "Le Luc")
        ["France", "Centre", "Loiret", "Orléans"]           -> ("Centre-Val de Loire", "Loiret", "Orléans")
        ["France", "DOM-TOM", "La Réunion", "Saint-Denis"]  -> ("La Réunion", "La Réunion", "Saint-Denis")
        ["France", "DOM-TOM", "Martinique"]                 -> ("Martinique", "Martinique", None)
        ["France", "Ile-de-France"]                         -> ("Île-de-France", None, None)
        ["France"]                                          -> (None, None, None)   # offre nationale

    Règles :
      1. Outre-mer : on retire le niveau "DOM-TOM" ; le territoire ("La Réunion")
         devient la région ET le département (comme Paris, ville ET département).
      2. Région harmonisée (normalize_region : variantes -> nom officiel).
      3. Ville = DERNIER élément (le plus précis), à partir de 4 éléments.
         Avec 3 éléments, l'offre n'est localisée qu'au DÉPARTEMENT (ex. 206 offres
         "Haute-Garonne" sans ville) : pas de ville.
         Exception : Paris, à la fois département et ville. Ville = "Paris", y
         compris pour les arrondissements (sinon ville = "1er Arrondissement").
    """
    # 1. Outre-mer : ["France", "DOM-TOM", "La Réunion", "Saint-Denis"]
    #             -> ["France", "La Réunion", "La Réunion", "Saint-Denis"]
    #    [*area[2:]] : tous les éléments à partir de l'indice 2 ("déballés").
    if len(area) >= 3 and area[1] == OVERSEAS_LABEL:
        area = [area[0], area[2], *area[2:]]

    # Une condition sur la longueur évite une IndexError si la liste est courte.
    region = area[1] if len(area) >= 2 else None
    # 2. Nom officiel de la région (voir normalize_region).
    if region is not None:
        region = normalize_region(region)

    department = area[2] if len(area) >= 3 else None

    # 3. Ville.
    if department == "Paris":
        city = "Paris"           # Paris : département ET ville ; les arrondissements
                                 # ("1er Arrondissement"...) sont ramenés à "Paris"
    elif len(area) >= 4:
        city = area[-1]          # area[-1] = dernier élément (le plus précis)
    else:
        city = None              # localisée au département seulement
    return region, department, city


def to_job_offer(raw: dict, search_keywords: str | None = None) -> JobOffer:
    """Convertit UNE offre au format Adzuna vers notre format commun JobOffer.

    C'est le cœur de l'adaptateur : la seule fonction qui connaît les noms
    de champs d'Adzuna.

    Exemple d'offre brute Adzuna (simplifiée) :
        {
          "id": "5937384042",
          "title": "Data Engineer, Data Core",
          "company": {"display_name": "Vibe.co"},
          "location": {"display_name": "Paris, Ile-de-France"},
          "category": {"label": "Emplois Autres/Général"},
          "description": "Join Vibe's Data Platform team...",
          "salary_min": 88000, "salary_max": 120000,
          "created": "2026-10-22T06:01:47Z",
          "redirect_url": "https://www.adzuna.fr/details/5937384042?..."
        }

    search_keywords : mots-clés de la recherche qui a ramené l'offre ;
    utilisés comme indice pour le contrat si le texte ne dit rien.

    Robustesse : les données d'une API externe sont souvent INCOMPLÈTES.
      - raw.get("cle") renvoie None si la clé est absente, au lieu de planter
        comme raw["cle"] le ferait (KeyError).
      - raw.get("title", "") renvoie "" (et non None) si le titre manque.
      - Pour les sous-objets (company, location, category) :
            (raw.get("company") or {}).get("display_name")
        * raw.get("company") -> le sous-objet, ou None s'il manque
        * or {}              -> si c'est None, on prend un dictionnaire vide
        * .get("display_name") -> le nom, ou None
        Sans ce "or {}", None.get(...) ferait planter tout le programme
        à cause d'UNE seule offre incomplète.
    """
    # Localisation découpée (voir _split_area). "or {}" / "or []" : au cas où
    # le sous-objet ou la liste manquerait.
    location = raw.get("location") or {}
    region, department, city = _split_area(location.get("area") or [])

    # Contrat déduit (texte, puis champ brut d'Adzuna en dernier recours).
    # Un tuple se "déballe" en deux variables : types, source = (a, b).
    contract_types, contract_source = detect_contract(
        title=raw.get("title", ""),
        description=raw.get("description", ""),
        search_keywords=search_keywords,
        contract_raw=raw.get("contract_type"),
    )
    return JobOffer(
        source="adzuna",
        source_id=str(raw.get("id")),   # str() : on stocke l'identifiant en texte
        title=raw.get("title", ""),
        company=(raw.get("company") or {}).get("display_name"),
        location=location.get("display_name"),
        region=region,
        department=department,
        city=city,
        latitude=raw.get("latitude"),
        longitude=raw.get("longitude"),
        # Contrat déduit plus haut ; on garde aussi la valeur brute d'Adzuna.
        contract_types=contract_types,
        contract_source=contract_source,        # d'où vient le contrat (niveau de confiance)
        contract_raw=raw.get("contract_type"),
        contract_time=raw.get("contract_time"),  # "full_time", "part_time" ou None
        category=(raw.get("category") or {}).get("label"),
        description=raw.get("description", ""),
        salary_min=raw.get("salary_min"),
        salary_max=raw.get("salary_max"),
        created_at=raw.get("created"),          # Adzuna l'appelle "created"
        search_keywords=search_keywords,       # la recherche d'origine
        url=raw.get("redirect_url", ""),        # Adzuna l'appelle "redirect_url"
        raw=raw,                                # l'offre brute complète (-> JSONB)
    )


# ---------------------------------------------------------------------------
# 3. FONCTION PUBLIQUE : récupérer plusieurs pages et renvoyer des JobOffer
# ---------------------------------------------------------------------------

def fetch_offers(
    keywords: str,
    location: str | None,
    max_pages: int = 1,
    extra_params: dict | None = None,
    use_cache: bool = True,
    should_continue: Callable[[list[JobOffer]], bool] | None = None,
) -> list[JobOffer]:
    """Récupère jusqu'à max_pages pages et renvoie la liste des JobOffer.

    C'est la seule fonction que le reste du projet appelle.
    Toute future source devra fournir une fonction avec cette même signature.

    Nombre d'offres  = 50 x nombre de pages (au maximum)
    Nombre d'appels  = nombre de pages qui ne sont pas déjà en cache
    Arrêt anticipé   : dès qu'une page est vide ou incomplète (< 50 offres),
                       ou dès que should_continue répond False (M9).

    Paramètres ajoutés au M9 (facultatifs : fetch_offers.py ne change pas) :
        use_cache : transmis à fetch_page (False = toujours appeler l'API).
        should_continue : une FONCTION, appelée après chaque page avec les
            offres de cette page. Si elle renvoie False, on ne demande pas la
            page suivante. refresh.py s'en sert pour :
              - l'arrêt anticipé : "toutes les offres de cette page sont déjà
                en base" -> les pages suivantes (plus anciennes) aussi ;
              - le quota : "le budget d'appels du jour est épuisé".
            Ce fichier ne connaît ni la base ni le budget : c'est l'appelant
            qui décide, grâce à cette fonction qu'il nous passe.
    """
    # Annotation : offers est une liste de JobOffer, vide au départ.
    offers: list[JobOffer] = []

    # Étiquette de la recherche, stockée dans chaque offre (search_keywords).
    # Pour une recherche ciblée, on ajoute le contrat visé entre crochets :
    #   "data" + {"title_only": "alternance"} -> "data [alternance]"
    # Sinon, on ne saurait pas que l'offre vient d'une recherche d'alternances.
    title_only = (extra_params or {}).get("title_only")
    # (Pas de crochets si title_only répète les mots-clés : "cloud", pas "cloud [cloud]".)
    if title_only and title_only != keywords:
        search_label = f"{keywords} [{title_only}]"
    else:
        search_label = keywords

    # range(1, max_pages + 1) produit 1, 2, ..., max_pages
    # (le +1 car range s'arrête AVANT la borne de fin ; Adzuna commence à la page 1).
    for page in range(1, max_pages + 1):
        raw_results = fetch_page(
            keywords, location, page, extra_params=extra_params, use_cache=use_cache
        )
        print(f"Page {page} : {len(raw_results)} offres")

        # Une page vide signifie qu'il n'y a plus de résultats : inutile
        # de demander les pages suivantes (on économise des appels).
        if not raw_results:
            break

        # On convertit chaque offre brute en JobOffer et on les ajoute à la liste.
        #   [to_job_offer(r) for r in raw_results] -> une COMPRÉHENSION DE LISTE :
        #   applique to_job_offer à chaque offre (M9 : on garde la liste de la
        #   page dans page_offers, pour la passer à should_continue).
        #   .extend(...) ajoute tous ces éléments à la fin de la liste.
        page_offers = [to_job_offer(r, search_keywords=search_label) for r in raw_results]
        offers.extend(page_offers)

        # M9 : l'appelant veut-il la page suivante ? (arrêt anticipé, quota)
        if should_continue is not None and not should_continue(page_offers):
            break

        # Une page INCOMPLÈTE (moins de RESULTS_PER_PAGE offres) est forcément
        # la dernière : Adzuna remplit chaque page au maximum avant de passer
        # à la suivante. Demander la page suivante consommerait un appel pour
        # recevoir une page vide. On s'arrête donc ici.
        # Ex. une recherche avec 130 offres : pages 1 et 2 pleines (50),
        #     page 3 = 30 offres -> pas de page 4.
        if len(raw_results) < RESULTS_PER_PAGE:
            break

        # (La pause entre deux appels est faite dans fetch_page, uniquement
        #  après un vrai appel API : rien à faire ici.)

    return offers


# ---------------------------------------------------------------------------
# 4. LISTE DES CATÉGORIES ADZUNA (avec cache)
# ---------------------------------------------------------------------------

def fetch_categories(country: str = "fr") -> list[dict]:
    """Renvoie les catégories d'offres d'Adzuna pour un pays.

    Chaque catégorie a un "tag" (code à passer au filtre category=...)
    et un "label" lisible, ex. {"tag": "it-jobs", "label": "Emplois Informatique"}.
    Mise en cache comme les recherches : 1 seul appel, la première fois.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f"categories_{country}.json"
    if cache_file.exists():
        print(f"(cache) {cache_file.name}")
        return json.loads(cache_file.read_text(encoding="utf-8"))

    response = _get_with_retry(
        f"https://api.adzuna.com/v1/api/jobs/{country}/categories",
        params={
            "app_id": os.environ["ADZUNA_APP_ID"],
            "app_key": os.environ["ADZUNA_APP_KEY"],
        },
    )
    if not response.ok:
        print(f"Erreur {response.status_code} : {response.text[:300]}")
        # Pas de raise_for_status() : son message contiendrait la clé (voir fetch_page).
        raise RuntimeError(f"Adzuna a répondu {response.status_code}")

    categories = response.json().get("results", [])
    cache_file.write_text(json.dumps(categories, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"(API) {cache_file.name} : {len(categories)} catégories, appel consommé")
    return categories
