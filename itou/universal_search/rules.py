"""The search's rules as data: word lists, priors, radii, thresholds and quick actions, kept apart from the logic."""

import re


# Why: response time grows with the input (2,000 characters took 1.2 s); these limits cut 4 of 23,715 real searches
MAX_INPUT_CHARS = 120
MAX_INPUT_WORDS = 15

TYPES = ("place", "job", "need", "organization", "job_seeker", "other")
TYPE_PRIOR = {"need": 0.10, "organization": 0.07, "job": 0.06, "place": 0.03, "job_seeker": 0.0, "other": 0.0}
ADVERBS = {"pas", "tres", "trop", "moins", "plus", "si"}
PREPOSITIONS = {"a", "au", "aux", "sur", "en", "dans", "de", "du", "pres", "vers"}
# Why: communes are also named "Son", "Mer", "Eu", "Y"…; a function word alone is never the place someone types
FUNCTION_WORDS = set(
    "le la les l un une des de du d a au aux en et ou son sa ses mon ma mes ton ta tes leur leurs ce cet cette ces "
    "pour par sur sous dans avec sans chez vers y eu mer qui que quoi dont il elle on nous vous ils elles".split()
)
DEPARTMENT = re.compile(r"^(0[1-9]|[1-8]\d|9[0-5]|2a|2b|97[1-6])$")

VERTICALS = ("services", "employers", "job_descriptions", "prescribers", "job_seekers")
LABELS = {
    "services": "Services d’accompagnement",
    "employers": "Employeurs inclusifs",
    "job_descriptions": "Fiches de poste ouvertes",
    "prescribers": "Structures d’accompagnement",
    "job_seekers": "Mes usagers",
}
OUTCOMES = ("results", "ask_city", "around_my_organization", "selector")
BRICKS = {
    "intent_words": "Lexique d’intention (boulot, recrute, qui peut m’accompagner…)",
    "any_word": "Services : un seul mot suffit si la recherche stricte ne trouve rien",
    "fuzzy_types": "Types de structures tolérants aux fautes (mission local, eiti)",
    "fuzzy_place": "Lieu tolérant : début de nom ou faute (amien, boulogne, conflans)",
    "shortcuts": "Raccourcis vers les menus et actions de La plateforme (⌘K), en groupe à part",
    "dedupe": "Services : un même service répété par une structure n’apparaît qu’une fois",
    "located_first": "Services : ceux qu’on peut rejoindre avant ceux à distance (écart à La plateforme)",
}
# Why: La plateforme's ranking is the reference; a brick that departs from it starts off until measured better
BRICKS_OFF = {"located_first"}
DEFAULT_BRICKS = {b: b not in BRICKS_OFF for b in BRICKS}
# Words that say what is searched, not what it is about: they steer the sections and leave the keyword.
INTENT_WORDS = {
    "employment": tuple(
        "boulot boulo job jobs poste postes recrute recrutent recrutement embauche embauchent embaucher cdi cdd cddi "
        "interim offre offres travail travailler taf bosser".split()
    ),
    "support": tuple(
        "accompagner accompagne accompagnement suivre suivi prescripteur prescripteurs habilite habilites adresser "
        "conseiller conseillere".split()
    ),
    "services": (*"aide aides aider gratuit gratuite gratuits besoin".split(), "pas cher"),
}
FILLERS = set(
    "je j me m cherche chercher recherche trouver veux voudrais besoin bonjour svp stp pour un une des de du le la "
    "les l d a au aux en mon ma mes qui quoi comment ou quand quel quelle quels est c ce ca il elle on nous vous pr "
    "pres chez moi faire fait avoir y dans sur avec sans plus ?".split()
)
INTENT_BOOST = {"employment": {"job_descriptions": 0.35, "employers": 0.3}, "support": {"prescribers": 0.5},
                "services": {"services": 0.2}}  # fmt: skip
# Scores: every section competes on this one scale, so the levels are listed from strongest to weakest, with the
# step that sets them. A plan's prior is its score before results are seen; results can raise it (score_searches).
WHOLE_RULE_PRIOR = 1.3  # plan_searches: a team's rule covering the whole input beats any guess
EXACT_NAME_SCORE = 1.3  # score_searches: the whole input is a structure's name, even with a type in it ("… ACI …")
SIAE_PRIOR = 1.15  # plan_searches: "SIAE", "structure d'insertion" name the whole family of inclusive employers
STRUCTURE_TYPE_PRIOR = 0.9  # plan_searches: a structure type typed by name, plus SURE_TYPE_BONUS
NEED_WORD_SCORE = 0.95  # recognize_terms: the keyword names a need ("logement")
WHOLE_PLACE_SCORE = 0.9  # recognize_terms: the input is a place and nothing else (+ up to 0.1 for a big one)
JOB_WORD_SCORE = 0.9  # recognize_terms: the keyword names a trade ("vente")
EVERYDAY_SERVICES = 0.9  # score_searches: services for a word that many organisations serve ("seniors")
PARTIAL_RULE_PRIOR = 0.9  # plan_searches: a team's rule covering part of the input
EXACT_JOB = 0.9  # plan_searches: from this job score, the services search keeps its own score
STRONG_READING = 0.9  # guess_misspelt_place: no place is guessed in an input already understood this well
STRUCTURE_TYPE_CLOSENESS = 0.9  # recognize_terms: closeness from which a structure type is taken as named
COMMON_NAME_CAP = 0.85  # score_searches: a structure whose name is a common word ("femmes", "emploi")
STRUCTURE_CAP_FOR_COMMON_WORD = 0.75  # recognize_terms: the same cap, while reading the type of the input
SERVICES_FOUND_SCORE = 0.55  # recognize_terms: services were found for the keyword, so it may be a need
SUPPORT_INTENT_PRIOR = 0.5  # plan_searches: "qui peut m'accompagner" asks for prescribers
SELECTOR_PRIOR = 0.5  # plan_searches: a place typed alone opens a selector
OTHER_SCORE_LONG = 0.5  # recognize_terms: a long input is more likely a sentence than a name
SERVICES_PRIOR = 0.45  # plan_searches: the services search is always worth a section
EMPLOYMENT_INTENT_PRIOR = 0.4  # plan_searches: "boulot", "recrute" ask for employers
OTHER_SCORE = 0.35  # recognize_terms: an input that names nothing known

# Score adjustments, added to or taken from a score.
SURE_TYPE_BONUS = 0.25  # plan_searches: a structure type typed by name is asked for outright
FAR_PENALTY = 0.25  # score_searches: a named structure beyond NEAR_KM of the user's address
WAITING_FOR_PLACE_PENALTY = 0.15  # rank_sections: a section waiting for a place leads only when clearly ahead
MIX_MARGIN = 0.1  # the page: sections this close to the first are shown mixed together
AFTER_STRUCTURE = 0.06  # score_searches: the services of a named structure right after the structure itself
USAGER_BONUS = 0.05  # score_searches: for a professional, one of their usagers is the likeliest reading
CANDIDATE_JOB_BONUS = 0.05  # recognize_terms: candidates mostly look for jobs
JOBS_EMPLOYERS_OFFSET = -0.02  # plan_searches: job descriptions before the employers that publish them

# Weights and factors, multiplying a score or a similarity.
NAME_BASE, NAME_WEIGHT = 0.6, 0.5  # score_searches: a name's score is NAME_BASE + similarity * NAME_WEIGHT
WORD_MATCH_WEIGHT = 0.85  # recognize_terms: a keyword found inside a longer name is weaker than the whole name
ALIAS_CLOSENESS = 0.95  # recognize_terms: an alias is almost the name itself
NAME_PRIOR_FACTOR = 0.8  # score_searches: a found name keeps at least this share of its prior
WEAK_NAME_FACTOR = 0.7  # score_searches: a name that matches poorly keeps this share of its prior

# Text similarity, from 0 (nothing in common) to 1 (same text).
EXACT_NAME = 0.95  # score_searches: the whole input is the structure's name
NAMED_FAR_STRENGTH = 0.8  # run: far from the point, a structure stays only if the input really names it
STRUCTURE_TYPE_SPELLING = 0.86  # recognize_terms: a few words name a structure type despite typos ("mission local")
STRUCTURE_MATCH = 0.6  # score_searches: the services found come from a structure named like the input
WEAK_NAME = 0.5  # score_searches: under this, a name match is weak
PERSON_MIN_STRENGTH = 0.4  # run: a usager shown for a name
NAMED_MIN_STRENGTH = 0.3  # run: a structure shown for a name

# Shares.
CATEGORY_NAMED_SHARE = 0.2  # recognize_service_category: at most this share of the services from a namesake

# Services mentioning a word, per 10,000 services of the catalogue (`mention_frequency`, computed at each import).
# Set in December 2026 on a catalogue of 89,351 services, where 89.5 per 10,000 meant 800 services.
NEED_WORD_MENTIONS = 89.5  # recognize_terms: the word names a need ("logement"), not an organisation
WORD_BEFORE_TOWN = 33.5  # find_typed_place: a word before a town of fewer than TOWN ("emploi" is not Emploi)
WORD_BEFORE_SMALL_COMMUNE = 5.5  # find_typed_place: a word before a small commune ("couture")
CATEGORY_MENTIONS = 2.2  # recognize_service_category: the word is common enough to be a category
CATEGORY_SERVICES = 20  # recognize_service_category: services found for the keyword

# Services found for the keyword.
SERVICES_FOUND = 5  # recognize_terms: the keyword is at least a possible need

# Job titles (ROME) containing the word.
SURE_JOB_TITLES = 10  # plan_searches: a place can be asked for without hesitation
JOB_WORD_TITLES = 5  # recognize_terms: the word names a trade ("vente")

# Popularity of a commune (its population).
TOWN = 30000  # find_typed_place
SMALL_COMMUNE_IN_PHRASE = 5000  # find_typed_place: a commune inside a longer input may just be a word
GUESSED_PLACE_POPULARITY = 2000  # guess_misspelt_place: a guess lands on a known town, not a hamlet a letter away
SMALL_COMMUNE_ALONE = 1000  # find_typed_place: a commune typed alone may just be a word

# Lengths of the input.
LONG_INPUT_WORDS = 5  # recognize_terms: from this many words, a sentence rather than a name
GUESSED_PLACE_CHARS = 4  # guess_misspelt_place: shorter, too many communes are a letter away
TYPING_WORD_CHARS = 3  # guess_misspelt_place: a last word this short is still being typed ("maisons-l")

# Distances. Same radii as the current searches of La plateforme (CompanySearchForm, PrescriberSearchForm,
# services met in person).
RADIUS_KM = {"employers": 25, "job_descriptions": 25, "prescribers": 5, "services": 50}
# Why: the prescribers of a "qui peut m'accompagner" search are only the authorised ones, so fewer: search wider
AUTHORISED_PRESCRIBERS_RADIUS_KM = 25
# Why: around a point and finding nothing in the usual radius, the radius filter of La plateforme goes up to 100 km
WIDENED_RADIUS_KM = 100
NEAR_KM = 50  # within it, a structure is nearby; beyond it, only a structure really named stays

# Suggestions while typing: their own score, which never competes with the sections' scores.
SUGGESTION_MIN_CHARS = 2
SUGGESTION_MIN_MATCH = 0.45  # how well the input must match the start of a suggestion to show it
NAMED_MATCH = 0.9  # from this match, the input names the suggestion ("mission lo" is "mission locale")
HISTORY_DAMPING = 12  # how often a suggestion was searched counts as log(1 + searches) / HISTORY_DAMPING
POPULARITY_DAMPING = 60  # its popularity counts as log(1 + popularity) / POPULARITY_DAMPING
PLACE_SEARCH_SCORE = 1.3  # "cariste ly": the search in a place being typed comes before anything else
PERSON_BONUS = 0.3  # a professional's own job seeker whose name starts like the input

# Quick actions (⌘K): their own score, from 0 to 1.
SHORTCUT_MIN_CHARS = 3
SHORTCUT_PREFIX_CHARS = 4  # from this length, the start of a word is enough
PLURAL_CHARS = 2  # a word this much longer than a keyword may be its plural
SHORTCUT_PREFIX_SCORE = 0.9
SHORTCUT_WORDS_SCORE = 0.92  # every word typed starts a word of the action
SHORTCUT_LABEL_WEIGHT, SHORTCUT_KEYWORDS_WEIGHT = 0.95, 0.9  # a spelling close to the label, or to the keywords
SHORTCUT_MIN_SCORE = 0.85

# Département counts.
# Why: "croix rouge", "cpam", "mission locale" name a network present everywhere: without a place, ask for one
NETWORK_DEPARTMENTS = 3

# Which search each kind of suggestion opens, and how it is presented.
KINDS = {
    "place": {"group": "places", "vertical": None},
    "organization": {"group": "organizations", "vertical": None},
    "need": {"group": "searches", "vertical": "services"},
    "job": {"group": "searches", "vertical": "job_descriptions"},
    "type": {"group": "searches", "vertical": None},
    "vocabulary": {"group": "searches", "vertical": None},
}

# Prior of each kind by user: candidates look for jobs and needs, professionals for people and organisations.
KIND_PRIOR = {
    "professional": {"job_seeker": 0.25, "organization": 0.12, "need": 0.1, "type": 0.1, "job": 0.05, "place": 0.08},
    "job_seeker": {"job": 0.12, "need": 0.12, "organization": 0.05, "type": 0.05, "place": 0.08},
    "anonymous": {"need": 0.12, "job": 0.08, "organization": 0.08, "type": 0.08, "place": 0.1},
}
GROUP_LIMITS = {"job_seekers": 3, "organizations": 3, "searches": 4, "places": 2}
GROUP_ORDER = ("job_seekers", "organizations", "places", "searches")

# Who a shortcut is for: anyone, any signed-in user (their account), or one kind of user.
PUBLIC, SIGNED_IN = "public", "signed_in"
PROFESSIONAL, JOB_SEEKER, PRESCRIBER, EMPLOYER = "professional", "job_seeker", "prescriber", "employer"
SMALL_WORDS = set("les des une pour mon mes ses son sur dans avec est ou quelqu qui quoi comment".split())

# Why: a hard-coded list on purpose. Labels and paths come from itou/utils/templatetags/nav.py and the user menu of
# les-emplois (December 2026); the keywords are the words people would type to reach them.
SHORTCUTS = [
    ("Accueil / tableau de bord", "/dashboard/", SIGNED_IN, "accueil tableau de bord dashboard"),
    ("Rechercher un emploi inclusif", "/search/employers/results", PUBLIC, "emploi inclusif employeurs siae"),
    ("Rechercher un accompagnement", "/search/prescribers/results", PUBLIC, "accompagnement prescripteurs"),
    ("Rechercher un service d'insertion", "/search/services/results", PUBLIC, "service insertion"),
    ("Annuaire pro", "/directory/", PROFESSIONAL, "annuaire professionnels contacts"),
    ("Mes candidatures", "/apply/job-seeker/list", JOB_SEEKER, "candidatures mes candidatures suivi"),
    ("Usagers accompagnés", "/job-seekers/list", PROFESSIONAL, "usagers accompagnes beneficiaires mes usagers liste"),
    ("Prolongations de PASS IAE", "/approvals/prolongation-requests", PRESCRIBER, "prolongation prolonger pass"),
    (
        "Candidatures envoyées vers des emplois",
        "/apply/prescriptions/list",
        PROFESSIONAL,
        "candidatures envoyees prescriptions",
    ),
    ("Orientations vers des services", "/insertion/orientations", PROFESSIONAL, "orientations orienter services"),
    ("Fiche de présentation de ma structure", "/organization/overview", PROFESSIONAL, "fiche presentation structure"),
    (
        "Modifier les informations de ma structure",
        "/organization/edit",
        PROFESSIONAL,
        "modifier structure informations",
    ),
    ("Collaborateurs", "/organization/members", PROFESSIONAL, "collaborateurs membres equipe collegues"),
    (
        "Inviter un collaborateur",
        "/invitations/invite",
        PROFESSIONAL,
        "inviter collaborateur ajouter collegue invitation",
    ),
    ("Organisations conventionnées", "/prescribers/accredited", PRESCRIBER, "organisations conventionnees"),
    ("Candidatures reçues", "/apply/siae/list", EMPLOYER, "candidatures recues demandes recues"),
    ("PASS IAE", "/approvals/list", EMPLOYER, "pass iae agrement agrements"),
    ("Fiches salarié ASP", "/employee-records/list", EMPLOYER, "fiches salarie asp extranet"),
    ("Fiches de poste de ma structure", "/company/job-descriptions", EMPLOYER, "fiches de poste offres mes postes"),
    ("Créer une fiche de poste", "/company/job-description/new", EMPLOYER, "creer fiche de poste publier offre"),
    ("Annexes financières", "/company/financial-annexes", EMPLOYER, "annexes financieres af conventionnement"),
    ("Bilan d'exécution GEIQ", "/geiq-assessments/", EMPLOYER, "bilan execution geiq"),
    ("Déclarer une embauche", "/apply/hire", EMPLOYER, "declarer embauche embaucher auto prescription"),
    ("Postuler pour un candidat", "/apply/start", PROFESSIONAL, "postuler candidater orienter candidat prescrire"),
    ("Postuler (candidat)", "/search/employers/results", JOB_SEEKER, "postuler candidater envoyer candidature"),
    (
        "Créer le compte d'un candidat",
        "/job-seekers/create",
        PROFESSIONAL,
        "inscrire candidat creer compte nouveau candidat",
    ),
    ("Statistiques", "/stats/", PROFESSIONAL, "statistiques stats tableaux de bord pilotage"),
    ("Mes notifications", "/dashboard/edit-notifications", SIGNED_IN, "notifications alertes"),
    ("Modifier mon profil", "/dashboard/edit-user-info", SIGNED_IN, "profil mes informations changer modifier"),
    ("Modifier mon mot de passe", "/accounts/password/change/", SIGNED_IN, "mot de passe mdp changer modifier"),
    ("Modifier mon adresse e-mail", "/accounts/email/", SIGNED_IN, "adresse email e-mail mail changer modifier"),
    ("Configuration 2FA", "/dashboard/otp", PROFESSIONAL, "2fa double authentification otp securite"),
    ("Accès aux APIs", "/dashboard/api-token", PROFESSIONAL, "api token jeton"),
    ("Mes recherches enregistrées", "/search/saved", PROFESSIONAL, "recherches enregistrees sauvegardees"),
    (
        "Aide et documentation",
        "https://aide.emplois.inclusion.beta.gouv.fr",
        PUBLIC,
        "aide documentation faq tutoriel",
    ),
    (
        "Contacter le support",
        "https://aide.emplois.inclusion.beta.gouv.fr/hc/fr/requests/new",
        PUBLIC,
        "support contacter assistance probleme bug",
    ),
    ("Déconnexion", "/accounts/logout/", SIGNED_IN, "deconnexion deconnecter quitter logout"),
]
